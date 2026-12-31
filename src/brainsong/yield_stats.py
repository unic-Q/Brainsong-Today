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


def summarize(path, picks, delivered, allowed):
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
    seen = set()
    for q in queries.values():
        hits = {resolve(i) for i in q.pop('hits')}
        ids = hits & groups['pool']
        q['unique'] = len(ids)
        novel = ids - seen
        seen.update(ids)
        q['fresh'] = len(novel)
        for k in ('approved','verified','selected','sent'):
            q[k] = len(ids & groups[k])
            q['first_'+k] = len(novel & groups[k])
    return list(queries.values()), dict(unknown.most_common(25))


def save(db, day, rows):
    with db:
        for q in rows:
            if q['bucket']=='直连' or q.get('cached') or q['status']!='ok':
                continue
            db.execute("""INSERT INTO search_yield_daily VALUES(?,?,?,1,?,?,?,?)
                ON CONFLICT(day,site,term) DO UPDATE SET calls=calls+1,
                fresh=fresh+excluded.fresh,approved=approved+excluded.approved,
                verified=verified+excluded.verified,sent=sent+excluded.sent""",
                (day,q['site'],q['term'],q['fresh'],q['first_approved'],q['first_verified'],q['first_sent']))


def report(router, path, picks, delivered, formal):
    rows, domains = summarize(path,picks,delivered,router.allow)
    if formal:
        save(router.db,router.daily,rows)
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
    return dict(requests=rows, sources=dict(totals), discovery_domains=domains)


def export(data,path):
    import csv
    for name, keys, headers in [
        ('requests', 'site bucket term status cached exploration raw unique fresh approved verified selected sent',
         '信源 方向 查询词 状态 命中缓存 探索 返回数 入池去重 首次入池 评分通过 核验通过 入选 送达'),
        ('sources','site requests searches exploration fresh first_approved first_verified first_selected first_sent calls verified sent boost',
         '信源 请求次数 搜索次数 探索次数 首次入池 首次评分通过 首次核验通过 首次入选 首次送达 近30天搜索 近30天核验通过 近30天送达 分配加分')]:
        rows = data['requests'] if name=='requests' else [
            dict(v,site=k,**v.get('previous_30d',{})) for k,v in sorted(data['sources'].items())]
        with path.with_suffix('.'+name+'.csv').open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.writer(f)
            writer.writerow(headers.split())
            for row in rows:
                cells=[row.get(k,0) for k in keys.split()]
                writer.writerow(["'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v for v in cells])
