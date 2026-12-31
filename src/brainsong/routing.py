"""Budgeted search and source admission shared across Actions retries."""
from collections import Counter, defaultdict
from datetime import timedelta
import json
import re
import time
from urllib.parse import urlsplit

from . import discovery, doubao, yield_stats
from .collect import from_search
from .model import digest
from .search_log import log, web_search
from .wechat_leads import identify_account, title_candidate

WX = 'mp.weixin.qq.com'
MAX = dict(核心=6, 国内竞品=10, 海外竞品=10, 资本=6, 学术=3, 政策=3, 重点=7, 机动=2,
           开放发现=16, 竞品补搜=8, 公众号追溯=4)
DAILY_LIMIT = sum(MAX.values())


def host(url):
    try:
        p = urlsplit(url)
        if p.scheme in ('http', 'https') and not p.username and not p.password and p.port in (None, 443, 80):
            return p.hostname or ''
    except ValueError:
        pass
    return ''


def load_plan(plan, sources):
    if plan['engine'] not in ('search_std', 'search_pro', 'doubao_custom'):
        raise ValueError('未知搜索引擎')
    limits = plan['limits']
    if set(limits) != set(MAX) or any(type(v) is not int or not 0 <= v <= MAX[k] for k, v in limits.items()):
        raise ValueError('搜索预算超限')
    sites = {s['id']: s for s in sources if s.get('enabled', True)}
    for s in sites.values():
        if not host(s['url']) or s.get('region') not in ('国内','海外') or s.get('tier') not in (1,2,3):
            raise ValueError('信源缺少有效域名、区域或层级')
    for key, cap in [('site_cap', 6), ('competitor_site_cap', 3)]:
        if type(plan.get(key)) is not int or not 1 <= plan[key] <= cap:
            raise ValueError('单一信源搜索上限无效')
    def check_terms(region, terms):
        if region not in ('国内', '海外') or not isinstance(terms, list) or not terms:
            raise ValueError('检索区域或词表无效')
        for term in terms:
            if (not isinstance(term, str) or not 1 <= len(term.strip()) <= 70
                    or re.search(r'site:|://', term, re.I)
                    or bool(re.search('[一-龥]', term)) != (region == '国内')):
                raise ValueError('检索词与区域不符')
    if set(plan['open_queries']) != {'国内','海外'}:
        raise ValueError('开放发现需要国内与海外词表')
    for region, terms in plan['open_queries'].items():
        check_terms(region, terms)
        if len(terms) > (7 if region == '国内' else 8) or len(set(terms)) != len(terms):
            raise ValueError('开放发现关键词重复或超限')
    for region,terms in plan.get('explore_queries',{}).items():
        check_terms(region,terms)
        if len(set(terms)) != len(terms) or set(terms) & set(plan['open_queries'][region]):
            raise ValueError('探索词重复')
    check_terms('国内', [plan['open_reserve']])
    for account, name in plan.get('netease_accounts', {}).items():
        if not re.fullmatch(r'T[0-9]+', str(account)) or not isinstance(name, str) or not name.strip():
            raise ValueError('网易号需同时配置账号和名称')
    for label, region, pool, terms in plan['routes']:
        if label not in limits or label in ('开放发现','竞品补搜','公众号追溯') or not pool or any(sites[i]['region'] != region for i in pool):
            raise ValueError('搜索来源与区域不符')
        if any(not q.strip() or len(q)>70 or bool(re.search('[一-龥]', q)) != (region=='国内') for q in terms):
            raise ValueError('检索词与区域不符')
    for region in ('国内','海外'):
        if not plan['fallback'][region] or any(sites[i]['region'] != region for i in plan['fallback'][region]):
            raise ValueError('备用来源与区域不符')
    return sites


class Router:
    def __init__(self, provider, cfg, sources, today, db):
        self.plan = cfg['routing']
        self.cfg, self.today, self.db, self.provider = cfg, today, db, provider
        self.sites = load_plan(self.plan, sources)
        self.hosts = {k: host(s['url']) for k,s in self.sites.items()}
        self.allow = set(self.hosts.values()) | {h for s in self.sites.values() for h in s.get('extra_hosts', [])}
        self.options = cfg.get('wechat_title_leads', {})
        self.provider.engine = self.plan['engine']
        self.provider.router = self
        if self.provider.engine == 'doubao_custom' and not getattr(provider, 'search_key', ''):
            self.provider.search_overdue = True
            log('search_skipped', reason='missing_doubao_key')
            if provider.progress:
                provider.progress('未配置 DOUBAO_SEARCH_API_KEY，仅使用直连信源')
        self.daily = today.isoformat()
        self.open_request = None
        self.verified_urls = set()
        self.site_usage = Counter()
        self.competitor_usage = Counter()
        self.pending, self.failed, self.week, self.month = [], set(), [], []
        self.unique, self.wx, self.done = set(), {}, set()
        self.origins = defaultdict(set)
        self.calls = Counter()
        self.reads = {}
        self.empty_streak = 0
        self.stats = []
        self.explored = set()
        self.trial_buckets = set()
        self.yields = yield_stats.history(db,today)
        self.site_history = {}
        for (site,_), counts in self.yields.items():
            prior = self.site_history.get(site,(0,)*5)
            self.site_history[site] = tuple(a+b for a,b in zip(prior,counts))
        # Keep historical signals stable across same-day retries.
        self.explore_slots = round(sum(v for k,v in self.plan['limits'].items()
                                       if k != '公众号追溯') * cfg.get('exploration_ratio',.10))
        self.open_slots = min(self.plan['limits']['开放发现'], (self.explore_slots+1)//2)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS search_spend(day TEXT, bucket TEXT, region TEXT, n INTEGER,
                PRIMARY KEY(day,bucket,region));
            CREATE TABLE IF NOT EXISTS search_quality(k TEXT PRIMARY KEY, day TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS search_cache(k TEXT PRIMARY KEY, expires REAL, data TEXT);
        """)
        with self.db:
            self.db.execute('DELETE FROM search_cache WHERE expires<=?', (time.time(),))
            for table in ('search_quality','search_spend'):
                self.db.execute('DELETE FROM '+table+' WHERE day<?', ((today-timedelta(days=30)).isoformat(),))
        if self.has_backup():
            quota = self.history('doubao:primary_quota')
            if quota.get('month') == self.daily[:7] or quota.get('date') == self.daily:
                provider.search_slot = 'fallback'
                log('search_key_resume', key_slot='fallback', code=quota['code'])

    def has_backup(self):
        backup = getattr(self.provider, 'fallback_search_key', '')
        return (self.provider.engine == doubao.ENGINE and bool(backup)
                and bool(self.provider.search_key) and backup != self.provider.search_key)

    def search_reserved(self, bucket, region, site, term, domain, recency, *, discovery=False):
        """The caller reserved attempt one. Each retry needs its own ledger entry."""
        while True:
            try:
                return web_search(self.provider, term, domain, recency, topic=bucket,
                                  registered=True, region=region, source=site, discovery=discovery)
            except doubao.QuotaExhausted as exc:
                code = str(exc)
                if self.provider.search_slot != 'primary' or not self.has_backup():
                    log('search_quota_stop', key_slot=self.provider.search_slot, code=code)
                    raise
                # Free quota resets monthly. Package code 10412 may only be a daily cap.
                self.record('doubao:primary_quota', code=code, date=self.daily,
                            month=self.daily[:7] if code == '10406' else '')
                self.provider.search_slot = 'fallback'
                self.provider.search_overdue = False
                log('search_key_switch', key_slot='fallback', code=code, topic=bucket)
                if not self.reserve(bucket, region):
                    log('deferred', source=site, query=term, reason='daily_budget')
                    raise

    def registered_host(self, url):
        domain = host(url)
        return domain if domain in self.allow else ''

    def permits(self, url):
        if url in getattr(self, 'verified_urls', ()):
            return True
        return host(url) in self.allow

    def spent(self):
        return dict(self.db.execute('SELECT bucket,sum(n) FROM search_spend WHERE day=? GROUP BY bucket',(self.daily,)))

    def reserve(self, bucket, region):
        # Reserve BEFORE transmission, including failed requests. No retry outside this ledger.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            used = self.spent()
            total = sum(used.values())
            if total >= DAILY_LIMIT or used.get(bucket,0) >= self.plan['limits'][bucket]:
                return False
            if region == '微信':
                wx = self.db.execute("SELECT coalesce(sum(n),0) FROM search_spend WHERE day=? AND region='微信'",(self.daily,)).fetchone()[0]
                if (wx+1)*100 > 15*(total+1):
                    return False
            self.db.execute('INSERT INTO search_spend VALUES (?,?,?,1) ON CONFLICT(day,bucket,region) DO UPDATE SET n=n+1',
                            (self.daily,bucket,region))
        self.calls[bucket]+=1
        return True

    def history(self,key):
        row = self.db.execute('SELECT data FROM search_quality WHERE k=?',(key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def record(self, key, **changes):
        prev = self.history(key)
        prev.update(changes)
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO search_quality VALUES (?,?,?)',
                            (key,self.daily,json.dumps(prev,ensure_ascii=False)))

    def rank(self, site, term):
        h = self.history('site:'+site)
        t = self.history('term:'+site+':'+term)
        return (5*(t.get('wx',0)>=3 or t.get('empty',0)>=3)
                + 3*(h.get('bad',0)>.7) + 2*(site in self.failed)
                + (h.get('empty',0)>=3) - yield_stats.strength(self.site_history.get(site,(0,)*5))
                - yield_stats.strength(self.yields.get((site,term),(0,)*5)))

    def direct(self, spec, items, error=''):
        sid=spec['id']
        if error:
            self.failed.add(sid)
            log('source_failed',source=sid,error=error,region=spec['region'])
        clean=[]
        for item in items:
            if host(item.url)==WX:
                self.queue_wx(item)
            elif self.permits(item.url):
                clean.append(item)
                self.unique.add(item.identity)
                self.origins[item.identity].add('site:'+sid)
            else:
                log('discard',reason='outside_registry',link=item.url,source=sid)
        k='site:'+sid
        h=self.history(k)
        self.record(k, listed=len(items), direct_error=error, failures=h.get('failures',0)+1 if error else 0)
        self.stats.append(dict(source=sid,tier=spec['tier'],region=spec['region'],listed=len(items),
                               admitted=len(clean),error=error))
        return clean

    def queue_wx(self,item):
        name=identify_account(item,self.options.get('accounts',{}))
        if not name or not self.options.get('enabled'):
            log('discard',reason='wechat_untrusted',link=item.url)
            return
        tier=next((t for t,names in self.options['tiers'].items() if name in names),None)
        if not tier:
            return
        if item.date_evidence=='listing' and item.source==name and tier=='S' and item.published:
            # A first-party dated card may supply the title, never article claims.
            from .model import Article
            item=Article(item.title,item.url,item.published,name,date_evidence='search')
        self.pending.append((tier,name,item))

    def lookup(self,bucket,region,site,term,recency='oneWeek',protected=False):
        domain = WX if region=='微信' else self.hosts[site]
        term=term.strip()[:70]
        if not term or 'site:' in term.lower() or '://' in term or self.provider.search_overdue:
            return []
        if region!='微信' and (self.sites[site]['region']!=region or bool(re.search('[一-龥]',term)) != (region=='国内')):
            return []
        key=digest(json.dumps([self.plan['engine'],domain,term,recency,10,'medium']))
        if key in self.done:
            return []
        tk='term:'+site+':'+term
        h=self.history(tk)
        sk='site:'+site
        st=self.history(sk)
        cached=self.db.execute('SELECT data FROM search_cache WHERE k=? AND expires>?',(key,time.time())).fetchone()
        if cached:
            raw=json.loads(cached[0])
            log('search_cache',source=site,query=term,domain=domain,results=len(raw))
            self.provider.savings['search_hits']+=1
        else:
            if not protected and max(h.get('empty',0),h.get('wx',0))>=3 and self.today.toordinal()%3:
                log('deferred',source=site,query=term,reason='quality_cooldown')
                return []
            if not self.reserve(bucket,region):
                log('deferred',source=site,query=term,reason='daily_budget')
                return []
            self.done.add(key)
            try:
                raw=self.search_reserved(bucket,region,site,term,domain,recency)
            except doubao.QuotaExhausted:
                # Account and budget failures do not indicate an unhealthy site.
                return []
            except Exception as exc:
                self.failed.add(site)
                self.record(tk,error=type(exc).__name__)
                self.stats.append(dict(source=site,region=region,bucket=bucket,query=term,error=type(exc).__name__))
                log('search_failure',source=site,query=term,error=type(exc).__name__)
                return []
        self.done.add(key)
        rows=[x for x in raw if isinstance(x,dict) and host(str(x.get('link','')))==domain and x.get('title')]
        for x in raw:
            if x not in rows and isinstance(x,dict):
                log('discard',reason='wrong_target_domain',link=x.get('link'),source=site)
        category=bucket if bucket in ('政策','学术','资本') else '行业'
        items=from_search(rows,category,domain)
        before=len(self.unique)
        accepted=[]
        for item in items:
            if domain==WX:
                self.queue_wx(item)
                continue
            self.origins[item.identity].update((tk,sk))
            if item.identity not in self.unique:
                self.unique.add(item.identity)
                accepted.append(item.url)
        wx_count=sum(isinstance(x,dict) and host(str(x.get('link','')))==WX for x in raw)
        dup=len(items)>0 and domain!=WX and (len(self.unique)-before)/len(items)<.3
        if not cached:
            self.empty_streak = 0 if raw else self.empty_streak + 1
            if self.empty_streak == 10:
                log('search_alert', reason='ten_empty_responses', engine=self.plan['engine'])
            repeated=h.get('duplicate',0)+1 if dup else 0
            self.record(tk,query=term,source=site,returned=len(raw),valid=len(items),new=len(accepted),
                        empty=h.get('empty',0)+1 if not items else 0,duplicate=repeated,
                        wx=h.get('wx',0)+1 if region!='微信' and raw and wx_count/len(raw)>.8 else 0,error='')
            self.record(sk,empty=st.get('empty',0)+1 if not items else 0)
            ttl=2 if protected else 12 if repeated>=2 else 8 if not items else 4
            with self.db:
                self.db.execute('INSERT OR REPLACE INTO search_cache VALUES (?,?,?)',
                                (key,time.time()+ttl*3600,json.dumps(rows,ensure_ascii=False)))
        self.stats.append(dict(source=site,region=region,bucket=bucket,query=term,domain=domain,cached=bool(cached),
                               raw=len(raw),valid=len(items),wechat=wx_count,new=len(accepted)))
        return [] if domain==WX else rows

    def target(self,bucket,region,pool,term,index=0,protected=False):
        pool=pool[index%len(pool):]+pool[:index%len(pool)]
        competitor = bucket in ('国内竞品','海外竞品')
        options = [site for site in pool
                   if (bucket in ('竞品补搜','公众号追溯') or self.site_usage[self.hosts[site]] < self.plan['site_cap'])
                   and (not competitor or self.competitor_usage[self.hosts[site]] < self.plan['competitor_site_cap'])]
        if not options:
            log('deferred', query=term, reason='site_cap', topic=bucket)
            return []
        def priority(site):
            domain = self.hosts[site]
            return self.rank(site, term) + self.site_usage[domain] + (self.competitor_usage[domain] if competitor else 0)
        trial = (bucket in ('核心','资本','学术') and index == (0 if bucket=='学术' else self.today.toordinal()%3)
                 and len(self.trial_buckets) < self.explore_slots-self.open_slots
                 and bucket not in self.trial_buckets)
        if trial:
            site = min(options,key=lambda s:(max(self.history('term:'+s+':'+term).get(k,0)
                                                for k in ('empty','wx'))>=3 or s in self.failed,
                       self.yields.get((s,term),(0,))[0],
                       self.site_history.get(s,(0,))[0],self.site_usage[self.hosts[s]]))
        else:
            site = min(options, key=priority)
        window='oneMonth' if bucket=='竞品补搜' else 'oneWeek'
        old = len(self.done)
        rows = self.lookup(bucket,region,site,term,window,protected)
        if len(self.done) > old:
            if trial:
                self.explored.add((site,term))
                self.trial_buckets.add(bucket)
            self.site_usage[self.hosts[site]] += 1
            if competitor:
                self.competitor_usage[self.hosts[site]] += 1
        return rows

    def monthly_competitors(self):
        # Alternate domestic and overseas brands, rotating the start each day.
        groups = [r for r in self.plan['routes'] if r[0] in ('国内竞品','海外竞品')]
        for i in range(self.plan['limits']['竞品补搜']):
            if not groups or self.provider.search_overdue:
                break
            _,region,pool,terms = groups[i % len(groups)]
            pos = (self.today.toordinal() * 4 + i // len(groups)) % len(terms)
            rows = self.target('竞品补搜', region, pool, terms[pos], pos, protected=True)
            yield from from_search(rows, '行业')


    def extra(self,query,domain,topic,recency):
        region='国内' if re.search('[一-龥]',query) else '海外'
        if domain:
            sites=[k for k,v in self.hosts.items() if v==domain and self.sites[k]['region']==region]
        else:
            sites=self.plan['fallback'][region]
        if not sites:
            log('deferred',reason='unregistered_domain',domain=domain,topic=topic)
            return []
        return self.target('机动',region,sites,query)

    def discover(self, rules, exclusions):
        found=[]
        def add(rows,bucket):
            cat=bucket if bucket in ('政策','学术','资本') else '行业'
            found.extend(from_search(rows,cat))
        for sid in sorted(self.failed):
            if sid not in self.sites or self.sites[sid]['tier']>2:
                continue
            spec=self.sites[sid]
            region=spec['region']
            name=spec.get('company') or spec['name']
            if region=='海外':
                name={'BrainFlow版本更新':'BrainFlow'}.get(name,name)
                name=re.sub('[一-龥]+','',name)
            term=name+(' 脑机接口' if region=='国内' else ' EEG')
            log('fallback',source=sid,region=region,query=term)
            add(self.target('机动',region,self.plan['fallback'][region],term,protected=True),'机动')
        for bucket,region,pool,terms in self.plan['routes']:
            for i,term in enumerate(terms):
                if self.provider.search_overdue:
                    break
                protected=bucket in ('核心','重点','国内竞品','海外竞品')
                add(self.target(bucket,region,pool,term,i,protected),bucket)
        found.extend(discovery.discover(self))
        # No unscoped WeChat queries. Search a rotating registered account, then
        # require the account ID in the returned URL before using a title.
        if self.options.get('enabled'):
            names=list(self.options['accounts'].values())
            if names:
                for i in range(2):
                    name=names[(self.today.toordinal()*2+i)%len(names)]
                    self.lookup('机动','微信','wechat',name+' 脑机接口 脑电')
        # Unused fallback slots can still monitor wearable themes when WeChat is disabled.
        for region, term in [('国内','耳周脑电 传感器'), ('海外','dry EEG electrodes')]:
            if self.spent().get('机动',0) < self.plan['limits']['机动']:
                add(self.target('机动',region,self.plan['fallback'][region],term),'机动')
        for tier,name,item in sorted(self.pending,key=lambda t:t[0]):
            if item.identity in self.wx or (len(self.wx)+1)*85 > 15*len(self.unique):
                continue
            lead=title_candidate(item,self.cfg,rules,exclusions,self.today)
            if lead:
                self.wx[item.identity]=item
                log('wechat_accepted',tier=tier,account=name,title=item.title)
        for item in list(self.wx.values())[:4]:
            # Try the publisher's own website before another known outlet.
            pool=self.plan['fallback']['国内']
            source={'36氪':'rouling-pitchhub','投资界':'pedaily','量子位':'qbitai'}.get(item.source)
            if source in self.sites:
                pool=[source]+pool
            add(self.target('公众号追溯','国内',pool,item.title),'行业')
        return found

    def feedback(self,audits,picks):
        failed={a.identity for audit in audits.values() for a in audit.unreadable}
        good={a.identity for a in picks if a.content_verified}
        counts=defaultdict(Counter)
        for identity,keys in self.origins.items():
            for k in keys:
                counts[k]['total']+=1
                counts[k]['checked']+=identity in self.reads or identity in failed or identity in good
                counts[k]['bad']+=identity in failed or self.reads.get(identity) is False
                counts[k]['good']+=identity in good
        for k,c in counts.items():
            h=self.history(k)
            bad = c['bad']/c['checked'] if c['checked'] else h.get('bad',0)
            self.record(k,bad=bad,wins=h.get('wins',0)+1 if c['good'] else 0,
                        checked=c['checked'], selected=c['good'],unreadable=c['bad'])
        return dict(engine=self.plan['engine'],calls=dict(self.calls),daily=self.spent(),
                    unique=len(self.unique),wechat=len(self.wx),observations=self.stats)
