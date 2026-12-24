"""Offline regression for open discovery, provenance and the four budget pools."""
from collections import Counter
from datetime import date
import json
from pathlib import Path
import sqlite3

import httpx
import pytest

from brainsong import discovery
from brainsong.acquisition import business_context
from brainsong.editor import prepare
from brainsong.pipeline import load
from brainsong.provider import OfficialGLM
from brainsong.recovery import CATEGORIES, supplement_sources
from brainsong.routing import Router
from brainsong.search_log import session
from tools.search_evaluation import evaluate


DAY = date(2026, 12, 22)
ROOT = Path(__file__).resolve().parents[1]
TITLE = '思维解码完成数千万元天使轮融资，脑电大模型已落地多家医院'
URL = 'https://www.163.com/dy/article/LEP1A05A05119GLN.html'
PAGE = f"""<meta property="article:published_time" content="2026-12-22T16:12:26+08:00">
<h1 class="post_title">{TITLE}</h1>
<div class="post_info"><a href="https://www.163.com/dy/media/T1464069146195.html">神经新境</a></div>
<div class="post_body">{'测试文章，思维解码宣布融资，用于 EEG-X 脑电模型研发。' * 6}</div>
<footer>无关推荐</footer>"""


def setup_router(monkeypatch, results=lambda q: [], db=None):
    cfg, policy, sources = load(ROOT)
    calls = []
    monkeypatch.setenv('DOUBAO_SEARCH_API_KEY', 'test-only')
    def respond(request):
        data = json.loads(request.content)
        calls.append(data)
        rows = [] if 'Sites' in data['Filter'] else results(data['Query'])
        return httpx.Response(200, json={'Result': {'WebResults': rows}})
    provider = OfficialGLM('mock', client=httpx.Client(transport=httpx.MockTransport(respond)))
    router = Router(provider, cfg, sources, DAY, db or sqlite3.connect(':memory:'))
    return router, policy, calls


def test_ringfenced_budget_diversity_and_retry(monkeypatch):
    router, policy, calls = setup_router(monkeypatch)
    router.record('site:qbitai', wins=100)
    router.failed.update(['meta-repos', 'deepmind-repos', 'brainflow'])
    router.discover(policy['rules'], policy['exclude'])
    assert len(calls) == 57
    assert len([c for c in calls if 'Sites' not in c['Filter']]) == 12
    assert max(Counter(c['Filter']['Sites'] for c in calls if 'Sites' in c['Filter']).values()) <= 6
    for channel in ['国内竞品', '海外竞品']:
        sites = Counter(s['domain'] for s in router.stats if s.get('bucket') == channel)
        assert sum(sites.values()) == 10 and max(sites.values()) <= 3
    assert not router.extra('脑电设备', '', '同题补搜', 'oneWeek')
    jobs = supplement_sources(CATEGORIES, [], router.cfg, [], router.provider, None, DAY, policy['rules'])
    for label, fetch in jobs:
        if label.startswith('分栏补搜'):
            fetch()
    assert len(calls) == 61 and router.spent()['分栏补搜'] == 4
    for n in range(6):
        router.lookup('公众号追溯', '国内', 'ithome', f'脑电模型{n}')
    assert len(calls) == sum(router.spent().values()) == 65
    retry, policy, more = setup_router(monkeypatch, db=router.db)
    retry.discover(policy['rules'], policy['exclude'])
    assert not more and sum(retry.spent().values()) == 65


def test_open_lead_to_verified_funding_and_cache(monkeypatch, tmp_path):
    def results(q):
        if q in ('脑电 融资', '脑电大模型'):
            return [{'Title': TITLE, 'Url': 'https://m.sohu.com/a/0001'},
                    {'Title': '企业信息', 'Url': 'https://www.qcc.com/company'}]
        if q == '思维解码 融资':
            return [{'Title': TITLE, 'Url': URL.replace('https://www.', 'http://m.'),
                     'Summary': '不得采用的无依据内容'}]
        return []
    reads = []
    def read(reader, url):
        assert reader.permits(url) and not reader.permits('https://www.163.com/elsewhere')
        reads.append(url)
        return PAGE
    monkeypatch.setattr(discovery.Reader, 'get', read)
    router, policy, calls = setup_router(monkeypatch, results)
    assert not router.permits(URL)
    with session(tmp_path, DAY) as path:
        article, = router.discover(policy['rules'], policy['exclude'])
    assert reads == [URL] and router.permits(URL) and not router.permits(URL+'?x=1')
    assert article.source == '神经新境' and article.published == str(DAY)
    assert 'EEG-X' in article.body and '无关推荐' not in article.body and '无依据' not in article.summary
    assert prepare(article, policy['rules'], policy['exclude'])
    assert article.category == '资本' and business_context(article, router.cfg)
    assert not article.content_verified
    followups = [x for x in calls if x['Query'] == '思维解码 融资']
    assert len(followups) == 1 and followups[0]['TimeRange'] == 'OneWeek'
    assert 'Sites' not in followups[0]['Filter']
    metrics = evaluate(path)['requests']
    assert sum(m['admitted'] for m in metrics if not m['domain']) == 1
    retry, _, more = setup_router(monkeypatch, results, router.db)
    retry.plan['netease_accounts'] = {}
    assert not retry.discover(policy['rules'], policy['exclude'])
    assert not more and not retry.permits(URL)


@pytest.mark.parametrize('fragment,replacement', [
    ('神经新境', '转载号'), ('T1464069146195', 'T000000001'),
    ('2026-12-22', '2025-12-22'), ('article:published_time', 'date:unknown'),
    ('post_body', 'other'), ('www.163.com', 'www.163.com.example.org'),
])
def test_portal_requires_account_date_and_body(monkeypatch, fragment, replacement):
    monkeypatch.setattr(discovery.Reader, 'get', lambda self, url: PAGE.replace(fragment, replacement))
    assert discovery.read_portal(URL, {'T1464069146195': '神经新境'}, DAY) is None


def test_untrusted_urls_and_direct_bypass(monkeypatch):
    router, _, calls = setup_router(monkeypatch)
    for url in [URL.replace('www.163.com', 'www.163.com.evil.test'), URL + '/foo',
                URL.replace('www.', 'user@www.'), 'file:///etc/hosts', URL.replace('/dy/', '/ad/')]:
        assert not discovery.portal_url(url)
    for query in ('脑电 融资', '任意关键词'):
        with pytest.raises(ValueError):
            router.provider.search(query, recency='oneWeek', discovery=True)
    assert not calls


def test_open_registered_hosts_are_region_specific(monkeypatch):
    def results(q):
        if q == '脑电大模型':
            return [{'Title': '脑电大模型', 'Url': f'https://{domain}/a'}
                    for domain in ['www.qbitai.com', 'techcrunch.com', 'www.qbitai.com.evil.org']]
        return []
    router, policy, _ = setup_router(monkeypatch, results)
    article, = router.discover(policy['rules'], policy['exclude'])
    assert article.url == 'https://www.qbitai.com/a'
