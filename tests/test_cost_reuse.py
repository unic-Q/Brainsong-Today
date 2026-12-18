from datetime import date
import json
from pathlib import Path

import httpx

from brainsong.editor import relevance_filter
from brainsong.model import Article
from brainsong.pipeline import load
from brainsong.provider import OfficialGLM, compact_payload
from brainsong.state import State
from brainsong.verification import inspect_event

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 14)


def test_wire_format_preserves_all_rules_and_evidence():
    _, policy, _ = load(ROOT)
    rules = [{k: r[k] for k in ('id', 'weight', 'purpose')} for r in policy['rules']]
    payload = {'priority_rules': rules, 'articles': [{'evidence': '样本   不删减'}]}
    encoded = compact_payload(payload)
    restored = json.loads(encoded)
    table = restored['priority_rules']
    restored['priority_rules'] = [dict(zip(table['columns'], row)) for row in table['rows']]
    assert restored == payload
    assert len(encoded) < len(json.dumps(payload, ensure_ascii=False))


def test_search_reuse_keeps_windows_domains_and_failures_separate():
    def respond(request):
        query = json.loads(request.content)['search_query']
        rows = [] if query == 'empty' else [{'title': '原始标题', 'link': 'https://example.org/story'}]
        return httpx.Response(200, json={'search_result': rows})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = OfficialGLM('fake', client=client)
        provider.search('x')[0]['title'] = 'changed'
        assert provider.search('x')[0]['title'] == '原始标题'
        provider.search('x', recency='oneDay')
        provider.search('x', domain='example.org')
        provider.search('empty')
        provider.search('empty')
        assert provider.calls['search'] == 5 and provider.savings['search_hits'] == 1


def test_preview_cache_isolation_reuse_and_invalidation(tmp_path):
    class AI:
        model = 'first'
        calls = 0
        savings = {}

        def chat(self, task, payload, **kwargs):
            self.calls += 1
            if 'body' in payload:
                return {'relevant': True, 'single_event': True}
            return {'items': [dict(id='A01', relevance=90, accept=True, category='行业', tags=['脑电'])]}

    cfg, policy, _ = load(ROOT)
    ai = AI()
    formal = State(':memory:')
    for index in range(5):
        preview = formal.snapshot()
        cache = State(tmp_path / 'reviews.sqlite3')
        preview.preview_reviews = cache
        if index == 3:
            ai.model = 'second'
        item = Article('脑电耳机发布', 'https://example.org/a', str(DAY), '媒体',
                       body='原文' if index < 2 else '修订原文')
        if index == 4:
            cfg['profile'] += '新偏好'
        relevance_filter([item], ai, cfg, policy['rules'], preview, DAY)
        inspect_event(item, ai, preview, DAY)
        preview.put('daily-delivery:test', 'sent')
        assert cache.get('daily-delivery:test') is None
        assert formal.get('ai:' + item.identity) is None
        assert ai.calls == [2, 2, 4, 6, 7][index]
        preview.close()
        cache.close()
    formal.close()
