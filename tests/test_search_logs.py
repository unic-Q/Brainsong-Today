from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from brainsong import pipeline
from brainsong.acquisition import business_context, estimated_relevance
from brainsong.collect import collect_source, from_search
from brainsong.editor import prepare
from brainsong.model import Article
from brainsong.provider import OfficialGLM, SearchBillingError
from brainsong.search_log import session, web_search
from brainsong.wechat_leads import title_candidate

DAY = date(2026, 12, 17)
CFG, POLICY, SOURCES = pipeline.load(Path(__file__).resolve().parents[1])
KEY = 'private-key-must-not-appear'


def records(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines()]


@pytest.mark.parametrize('title,category', [
    # 企业主体（Meta 等大厂）发布脑模型属于行业动态，不得占用学术限额。
    ('Meta 发布通用大脑模型 Universal Brain Model', '行业'),
    ('Meta FAIR releases Universal Brain Model, one encoder for five kinds of brain recording', '行业'),
    ('Meta发布Universal Brain Model模型', '行业'),
    # 研究团队/论文主体保持学术。
    ('NeuroAI 研究团队发布神经基础模型', '学术'),
    ('多模态脑信号模型开源', '学术'),
    ('A Brain Foundation Model for neural decoding', '学术'),
])
def test_model_detection_without_eeg(title, category):
    item = Article(title, 'https://example.org/paper', str(DAY), '研究机构')
    assert prepare(item, POLICY['rules'], POLICY['exclude'])
    assert any(r['id'] == 'r02-脑电大模型' for r in item.matches)
    assert item.category == category and business_context(item, CFG)
    assert estimated_relevance(item, CFG) >= 90


def test_brain_search_scope_and_limits():
    planned = list(pipeline.planned_queries(POLICY['rules'], CFG, DAY))
    assert all(len(q) <= 70 for _, q in planned)
    core = ' '.join(q for topic, q in planned if topic == '核心')
    for word in ('EEG foundation model', 'Universal Brain Model', 'Brain Foundation Model',
                 '通用大脑模型', '神经基础模型', 'Meta FAIR', 'NeuroAI'):
        assert word in core
    daily = next(s['query'] for s in SOURCES if s['kind'] == 'arxiv')
    for query in (daily, CFG['section_refill']['academic_query']):
        assert 'universal brain model' in query and 'EEG' in query
    for title in ('Meta FAIR发布通用语言模型', 'UBM', 'NeuroAI conference'):
        assert not business_context(Article(title, 'https://example.org/x', str(DAY), '媒体'), CFG)
    assert business_context(Article('Meta FAIR 的 UBM 解码脑信号', 'https://example.org/x', str(DAY), '媒体'), CFG)


def test_trusted_wechat_brain_title():
    biz, name = next(iter(CFG['wechat_title_leads']['accounts'].items()))
    row = dict(title='Meta 发布通用大脑模型', media=name, publish_date=str(DAY),
               link=f'https://mp.weixin.qq.com/s?__biz={biz}&mid=234&idx=1&sn=' + 'a' * 32)
    lead = title_candidate(from_search([row])[0], CFG, POLICY['rules'], POLICY['exclude'], DAY)
    # 企业发布脑模型属于行业事件（2026-12-17 Meta 漏检修复后不再归学术）。
    assert lead and lead.category == '行业' and lead.relevance >= 85


def test_cache_results_and_failure_survive_same_day_rerun(tmp_path):
    def answer(request):
        return httpx.Response(200, json={'search_result': [
            dict(title='Universal Brain Model', link='https://example.org/p?token=hide-me',
                 publish_date='2026-12-09', content='Z' * 2600 + KEY, headers='do-not-store'),
            dict(title='Dictionary', link='https://dictionary.com/x'),
        ]})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        provider = OfficialGLM(KEY, client=client)
        with session(tmp_path, DAY, KEY) as first:
            batches, errors = pipeline.search_direction(provider, '核心', ['model', 'model'],
                                                       dict(CFG, strict_event_freshness=False), DAY)
            assert not errors and all(not b[-1] for b in batches)
            web_search(provider, 'model', recency=CFG['search_recency'], topic='补搜')
            assert provider.calls['search'] == 1
            assert records(first)[-1]['event'] == 'query_end'
        with pytest.raises(ValueError), session(tmp_path, DAY, KEY) as second:
            raise ValueError('sensitive error')
    assert first != second and records(second)[-1]['status'] == 'failed'
    text = first.read_text(encoding='utf-8') + second.read_text(encoding='utf-8')
    for value in (KEY, 'hide-me', 'do-not-store', 'sensitive error'):
        assert value not in text
    rows = records(first)
    assert [r['cache'] for r in rows if r['event'] == 'query_end'] == ['miss', 'direction', 'provider']
    assert {'dictionary', 'outside_window'} <= {r.get('reason') for r in rows}
    results = [r for r in rows if r['event'] == 'result']
    assert len(results) == 6 and 'Z' * 2600 in results[0]['content']
    assert {r['query_id'] for r in results} == {r['query_id'] for r in rows if r['event'] == 'query_start'}


def test_billing_failure_and_subsequent_skip(tmp_path):
    def answer(request):
        return httpx.Response(429, json={'error': {'code': '1113', 'message': 'sensitive response'}})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client, session(tmp_path, DAY, KEY) as path:
        provider = OfficialGLM(KEY, client=client)
        with pytest.raises(httpx.HTTPStatusError):
            web_search(provider, 'first', topic='核心')
        with pytest.raises(SearchBillingError):
            web_search(provider, 'second', topic='行业')
    ends = [r for r in records(path) if r['event'] == 'query_end']
    assert ends[0]['http'] == 429 and ends[0]['code'] == '1113'
    assert ends[1]['skipped'] and ends[1]['code'] == '1113'
    assert provider.calls['search'] == 1 and 'sensitive response' not in path.read_text(encoding='utf-8')


def test_arxiv_fallback_and_feed_before_date_filter(tmp_path):
    def timeout(url):
        raise TimeoutError('sensitive exception')

    raw = ('<rss><channel><item><title>Universal Brain Model</title><link>https://example.org/p</link>'
           '<pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>')
    reader = SimpleNamespace(arxiv_api=timeout, get=lambda url: raw, observations=[])
    with session(tmp_path, DAY) as path:
        for kind in ('arxiv', 'feed'):
            spec = dict(id=kind, name=kind, url='https://example.org', kind=kind)
            assert not collect_source(spec, reader, DAY, [], lookback_days=3)
    rows = records(path)
    assert {'outside_window', 'unverified_arxiv'} <= {r.get('reason') for r in rows}
    assert any(r.get('error') == 'TimeoutError' for r in rows)
    assert 'sensitive exception' not in path.read_text(encoding='utf-8')


def test_pipeline_search_to_decision(tmp_path, monkeypatch):
    cfg = dict(CFG, competitors={}, section_refill={'enabled': False})
    monkeypatch.setattr(pipeline, 'load', lambda root: (dict(cfg, routing=None), POLICY, []))
    monkeypatch.setattr(pipeline, 'api_key', lambda: KEY)
    monkeypatch.setattr(pipeline, 'queries', lambda *args: [])
    monkeypatch.setattr(OfficialGLM, 'search', lambda *args, **kwargs: [
        dict(title='Meta 发布通用大脑模型', media='研究机构', link='https://example.org/model',
             publish_date=str(DAY)),
        dict(title='体育新闻', link='https://example.org/sports', publish_date=str(DAY))])
    monkeypatch.setattr(pipeline.Reader, 'get', lambda *args: '')
    monkeypatch.setattr(OfficialGLM, 'post', lambda *args: pytest.fail('unexpected API call'))
    result = pipeline.run(tmp_path, DAY, no_ai=True)
    rows = records(result['search_log'])
    assert any('Universal Brain Model' in r.get('query', '') for r in rows)
    assert any(r.get('title') == 'Meta 发布通用大脑模型' and r.get('reason') == 'eligible' for r in rows)
    assert any(r.get('title') == '体育新闻' and r.get('reason') == 'no_context' for r in rows)
    assert rows[-1]['status'] == 'ok' and not result['sent']
