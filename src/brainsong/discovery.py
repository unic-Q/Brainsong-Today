"""Open search finds leads. Only vetted sources can supply candidate articles."""
from datetime import date
import re
import time
import json
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .collect import Reader, date_text, from_search
from .model import Article, digest
from .search_log import candidate, log, result_id


# Extract only a short company name from a funding headline. Never execute a
# search instruction, URL, or arbitrary text supplied in a result.
FUNDING = re.compile(
    r'^(?:快讯[：:]\s*)?[「“【]?([一-龥A-Za-z0-9]{2,16}?)[」”】]?(?:宣布)?'
    r'(?:完成|获(?:得)?)\S{0,18}?(?:融资|天使轮|种子轮|[A-F]轮)')
SIGNAL = re.compile(r'脑电|脑机接口|神经解码|脑信号|EEG|BCI', re.I)


def funding_query(title):
    match = FUNDING.search(title.strip())
    if match and SIGNAL.search(title):
        return match[1] + ' 融资'
    return ''


def portal_url(link):
    try:
        parts = urlsplit(link)
    except ValueError:
        return ''
    if (parts.scheme not in ('http', 'https') or parts.netloc not in ('www.163.com', 'm.163.com')
            or not re.fullmatch(r'/dy/article/[A-Z0-9]{12,24}\.html', parts.path)):
        return ''
    return 'https://www.163.com' + parts.path


def read_portal(url, accounts, today):
    """Read one exact article plus robots.txt. No site-wide access or redirect."""
    reader = Reader()
    reader.permits = {url, 'https://www.163.com/robots.txt'}.__contains__
    try:
        soup = BeautifulSoup(reader.get(url), 'html.parser')
    finally:
        reader.client.close()
    source = soup.select_one('.post_info a[href*="/dy/media/"]')
    title = soup.select_one('h1.post_title')
    body = soup.select_one('.post_body')
    stamp = soup.select_one('meta[property="article:published_time"]')
    if not all((source, title, body, stamp)):
        return None
    key = re.fullmatch(r'https://www\.163\.com/dy/media/(T[0-9]+)\.html', source['href'])
    name = source.get_text(strip=True)
    if not key or accounts.get(key[1]) != name:
        return None
    day = date_text(stamp.get('content', ''))
    if not day or not 0 <= (today - date.fromisoformat(day)).days < 7:
        return None
    for node in body.select('script,style,nav,footer,aside'):
        node.decompose()
    text = body.get_text('\n', strip=True)[:20000]
    headline = title.get_text(' ', strip=True)
    if len(text) < 100 or not headline or not SIGNAL.search(headline + text[:600]):
        return None
    return Article(headline, url, day, name, text[:600], text,
                   date_evidence='article_meta', source_kind='media', origin=name)


def search_rows(router, region, term):
    """Separate cache from targeted queries. Recheck cached URLs against current rules."""
    key = digest(json.dumps([router.plan['engine'], 'open-v1', region, term, 'oneWeek', 10]))
    cached = router.db.execute('SELECT data FROM search_cache WHERE k=? AND expires>?',
                               (key, time.time())).fetchone()
    if cached:
        router.provider.savings['search_hits'] += 1
        rows = json.loads(cached[0])
        log('search_cache', source='open', query=term, region=region, results=len(rows))
        return rows, True
    if not router.reserve('开放发现', region):
        log('deferred', source='open', query=term, reason='daily_budget')
        return [], False
    router.open_request = (term, 'oneWeek')
    try:
        rows = router.search_reserved('开放发现', region, 'open', term, '', 'oneWeek', discovery=True)
    finally:
        router.open_request = None
    with router.db:
        router.db.execute('INSERT OR REPLACE INTO search_cache VALUES (?,?,?)',
                          (key, time.time() + 7200, json.dumps(rows, ensure_ascii=False)))
    return rows, False


def discover(router):
    plan = router.plan
    queries = plan['open_queries']
    accounts = plan.get('netease_accounts', {})
    topics = [(r, term) for r, terms in queries.items() for term in terms]
    # Four discovery slots replace broad queries, never add to the daily cap.
    for region, terms in plan.get('explore_queries', {}).items():
        positions = [i for i,(r,_) in enumerate(topics) if r == region]
        count = min(len(positions),len(terms), (router.open_slots + int(region=='国内'))//2)
        for offset in range(count):
            term = terms[(router.today.toordinal()*count + offset) % len(terms)]
            topics[positions[-1-offset]] = (region,term)
            router.explored.add(('open',term))
    # Even a high-volume portal can consume only a few HTTP reads per run.
    checked = {}
    leads = []
    found = {}
    known = {region: {domain for s in router.sites.values() if s['region'] == region
                      for domain in (urlsplit(s['url']).hostname, *s.get('extra_hosts', []))}
             for region in queries}
    for region, term in topics + [('国内', '')]:
        if router.provider.search_overdue:
            break
        if not term:
            term = next((q for q in leads if not any(q.split()[0] in a.title for a in found.values())),
                        plan['open_reserve'])
        try:
            rows, cached = search_rows(router, region, term)
        except Exception as exc:
            log('search_failure', source='open', query=term, error=type(exc).__name__)
            continue
        before = len(router.unique)
        valid = 0
        for row in rows:
            if not isinstance(row, dict) or not row.get('title'):
                continue
            url = str(row.get('link', ''))
            title = str(row['title'])
            portal = portal_url(url) if region == '国内' and accounts else ''
            if portal and SIGNAL.search(title):
                if portal not in checked and len(checked) < 4:
                    try:
                        checked[portal] = read_portal(portal, accounts, router.today)
                    except Exception as exc:
                        checked[portal] = None
                        log('portal_error', link=portal, error=type(exc).__name__)
                item = checked.get(portal)
                if not item:
                    log('discard', reason='portal_unverified_or_limit', link=url)
                    continue
                router.verified_urls.add(portal)
                candidate(item, 'parsed')
            elif router.registered_host(url) in known[region]:
                items = from_search([row])
                if not items:
                    continue
                item = items[0]
            else:
                lead = funding_query(title) if region == '国内' else ''
                if lead and lead not in leads and lead not in queries[region]:
                    leads.append(lead)
                log('discard', reason='open_source_not_admitted', link=url, followup=lead)
                continue
            valid += 1
            router.unique.add(item.identity)
            router.origins[item.identity].update(('open:' + term, 'open_host:' + urlsplit(item.url).hostname))
            found.setdefault(item.identity, item)
            log('open_admitted', query=term, id=item.identity, original_id=result_id(url),
                domain=urlsplit(item.url).hostname)
        new = len(router.unique) - before
        router.stats.append(dict(source='open', bucket='开放发现', region=region, query=term,
                                 raw=len(rows), valid=valid, new=new, cached=cached, domain=''))
        if not cached:
            router.record('open:' + term, returned=len(rows), valid=valid, new=new)
    return list(found.values())
