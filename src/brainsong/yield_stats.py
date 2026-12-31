"""Per-request attribution and bounded rolling search performance."""
from collections import Counter, defaultdict
from datetime import timedelta
from urllib.parse import urlsplit
import json

from .search_log import result_id


def history(db, today):
    db.execute("""CREATE TABLE IF NOT EXISTS search_yield_daily(
        day TEXT, site TEXT, term TEXT, calls INTEGER, fresh INTEGER, approved INTEGER,
        verified INTEGER, sent INTEGER, PRIMARY KEY(day,site,term))""")
    start = str(today - timedelta(days=30))
    with db:
        db.execute('DELETE FROM search_yield_daily WHERE day<?', (start,))
    return {(s,t): (n,f,a,v,d) for s,t,n,f,a,v,d in db.execute(
        """SELECT site,term,sum(calls),sum(fresh),sum(approved),sum(verified),sum(sent)
           FROM search_yield_daily WHERE day>=? AND day<? GROUP BY site,term""", (start,str(today)))}


def strength(values):
    n, fresh, approved, verified, sent = values
    return min(3, (.05*fresh + .35*approved + verified + 2*sent)/(n+5)*4)


def summarize(path, picks, delivered, allowed, seen=None):
    queries, stages, aliases = {}, defaultdict(set), {}
    unknown = Counter()
    for a in picks:
        for s in a.sources:
            aliases[result_id(s.get('url',''))] = a.identity
        stages['selected'].add(a.identity)
        if delivered:
            stages['sent'].add(a.identity)
    with path.open(encoding='utf8') as stream:
        for line in stream:
            row = json.loads(line)
            kind, key = row['event'], row.get('query_id')
            identity = row.get('id')
            if kind == 'query_start':
                queries[key] = dict(id=key, site=row.get('source',''), term=row.get('query',''),
                                    bucket=row.get('topic','直连'), hits=set(), raw=0, status='pending')
            q = queries.get(key)
            if kind == 'candidate' and identity:
                stages[row['reason']].add(identity)
                if q and row['reason'] in ('parsed','listing'):
                    q['hits'].add(identity)
            elif kind == 'open_admitted':
                aliases[row['original_id']] = identity
            elif kind == 'result' and q and identity:
                q['hits'].add(identity)
                if q['site']=='open':
                    try:
                        domain = urlsplit(row.get('link','')).hostname
                    except ValueError:
                        continue
                    if domain and domain not in allowed:
                        unknown[domain] += 1
            elif kind == 'query_end' and q:
                q.update(raw=row.get('results',0),status=row.get('status'),
                         cached=row.get('cache') in ('direction','provider'),ms=row.get('elapsed_ms'))
    def resolve(i):
        return aliases.get(aliases.get(i,i), aliases.get(i,i))
    groups = {k:{resolve(i) for i in stages[k]} for k in ('pool','approved','verified','selected','sent')}
    seen = set() if seen is None else seen
    for q in queries.values():
        hits = {resolve(i) for i in q.pop('hits')}
        ids = hits & groups['pool']
        q['unique'] = len(ids)
        for k in ('pool','approved','verified','selected','sent'):
            stage_ids = ids & groups[k]
            credits = {k+':'+i for i in stage_ids}
            q['fresh' if k=='pool' else 'first_'+k] = len(credits-seen)
            seen.update(credits)
            if k != 'pool':
                q[k] = len(stage_ids)
    return list(queries.values()), dict(unknown.most_common(25))


def save(db, day, rows):
    with db:
        _save(db, day, rows)


def _save(db, day, rows):
    for q in rows:
        if q['bucket']=='直连' or q.get('cached') or q['status']!='ok':
            continue
        db.execute("""INSERT INTO search_yield_daily VALUES(?,?,?,1,?,?,?,?)
            ON CONFLICT(day,site,term) DO UPDATE SET calls=calls+1,
            fresh=fresh+excluded.fresh,approved=approved+excluded.approved,
            verified=verified+excluded.verified,sent=sent+excluded.sent""",
            (day,q['site'],q['term'],q['fresh'],q['first_approved'],q['first_verified'],q['first_sent']))
def report(router, path, picks, delivered, formal):
    seen = set()
    db = router.db
    if formal:
        db.execute('CREATE TABLE IF NOT EXISTS request_history(day TEXT,id TEXT,payload TEXT,PRIMARY KEY(day,id))')
        db.execute('CREATE TABLE IF NOT EXISTS daily_credits(day TEXT,identity TEXT,PRIMARY KEY(day,identity))')
        seen.update(r[0] for r in db.execute('SELECT identity FROM daily_credits WHERE day=?',(router.daily,)))
    rows, domains = summarize(path,picks,delivered,router.allow,seen)
    totals = defaultdict(Counter)
    for q in rows:
        q['exploration'] = (q['site'],q['term']) in router.explored
        t = totals[q['site']]
        t['requests'] += 1
        t['searches'] += int(q['bucket']!='直连' and not q.get('cached'))
        for k in ('fresh','first_approved','first_verified','first_selected','first_sent','exploration'):
            t[k] += q[k]
    for site in set(router.sites) | set(router.site_history):
        values = router.site_history.get(site,(0,)*5)
        totals[site]['previous_30d'] = dict(zip(('calls','fresh','approved','verified','sent'),values))
        totals[site]['boost'] = round(strength(values),3)
    if formal:
        with db:
            db.execute('DELETE FROM request_history WHERE day<?',(str(router.today-timedelta(days=29)),))
            db.execute('DELETE FROM daily_credits WHERE day<?',(router.daily,))
            db.executemany('INSERT OR IGNORE INTO daily_credits VALUES (?,?)',((router.daily,i) for i in seen))
            for q in rows:
                added = db.execute('INSERT OR IGNORE INTO request_history VALUES (?,?,?)',
                                   (router.daily,q['id'],json.dumps(q,ensure_ascii=False))).rowcount
                if added:
                    _save(db,router.daily,[q])
    return dict(requests=rows, sources=dict(totals), discovery_domains=domains)


def export(router,folder):
    import csv
    start = str(router.today-timedelta(days=29))
    totals = {site:Counter() for site in router.sites}
    rows = []
    for day,payload in router.db.execute(
            'SELECT day,payload FROM request_history WHERE day BETWEEN ? AND ? ORDER BY day,rowid',
            (start,router.daily)):
        q = json.loads(payload)
        rows.append(dict(q,day=day))
        t = totals.setdefault(q['site'],Counter())
        t['requests'] += 1
        t['searches'] += int(q['bucket']!='直连' and not q.get('cached'))
        t['failed'] += int(q['status']=='failed')
        for k in ('fresh','first_approved','first_verified','first_selected','first_sent','exploration'):
            t[k] += q[k]
    sources = [dict(v,site=k,start=start,end=router.daily,
                    boost=round(strength(router.site_history.get(k,(0,)*5)),3))
               for k,v in sorted(totals.items())]
    folder.mkdir(exist_ok=True,parents=True)
    for name, records, keys, headers in [
        ('搜索效果明细',rows,'day id site bucket term status cached exploration raw unique fresh approved verified selected sent',
         '日期 请求编号 信源 方向 查询词 状态 命中缓存 探索 返回数 入池去重 当日首次入池 评分通过 核验通过 入选 送达'),
        ('信源效果统计',sources,'start end site requests searches failed exploration fresh first_approved first_verified first_selected first_sent boost',
         '起始日期 截止日期 信源 请求次数 搜索次数 失败次数 探索次数 首次入池 首次评分通过 首次核验通过 首次入选 首次送达 今日分配加分')]:
        with (folder/(name+'.csv')).open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.writer(f)
            writer.writerow(headers.split())
            for row in records:
                cells=[row.get(k,0) for k in keys.split()]
                writer.writerow(["'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v for v in cells])
