import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from brainsong import pipeline
from brainsong.collect import repository_entries, Reader
from brainsong.editor import render
from brainsong.major import ReleaseWatch, include_release
from brainsong.model import Article
from brainsong.provider import OfficialGLM
from brainsong.recovery import SelectionAudit
from brainsong.state import State

DAY = date(2026, 12, 17)
ROOT = Path(__file__).resolve().parents[1]
CFG, POLICY, SOURCES = pipeline.load(ROOT)
TITLE = 'Meta 发布通用大脑模型 Universal Brain Model'
BODY = '2026年12月9日，Meta 发布通用大脑模型 Universal Brain Model，统一处理五种脑信号，包括脑电信号。'


def model(url='https://example.org/model', day='2026-12-11'):
    return Article(TITLE, url, day, '科技媒体', BODY, date_evidence='search', relevance=93)


def test_cross_brand_before_eligibility_and_reprint_grouping():
    watch = ReleaseWatch(CFG, DAY)
    items = [model(), model('https://second.example/model'), model('https://old.example/a', '2026-12-03')]
    items.append(Article('AI早报：Meta 发布通用大脑模型', 'https://example.org/news', '2026-12-11', '报道', BODY))
    assert not pipeline.fresh_collection(items, CFG, DAY)
    assert not pipeline.competitor_matches(items, '竞品·全域智能', CFG, None)
    watch.observe(items, '竞品·全域智能')
    state = State(':memory:')
    result = watch.candidates(SelectionAudit(), state, [])
    assert len(result) == 1 and len(result[0].sources) == 2 and not result[0].competitor_event
    assert watch.stats['海外']['hits'] == 2
    state.mark(result, DAY, 'sent')
    assert not watch.candidates(SelectionAudit(), state, [])
    state.close()


def test_release_gate_requires_dated_verified_relevant_event():
    item = model()
    watch = ReleaseWatch(CFG, DAY)
    assert not watch.qualifies(item)
    item.content_verified = True
    assert not watch.qualifies(item)
    item.event_date = '2026-12-09'
    assert watch.qualifies(item)
    item.relevance = 84
    assert not watch.qualifies(item)
    item.relevance = 95
    item.source_summary = '通用办公软件正式发布'
    assert not watch.qualifies(item)
    for title in ['Meta 推出视频模型', 'Meta 将发布通用脑模型', '员工的 Token 预算调整']:
        assert not watch.classify(Article(title, 'https://example.org/', str(DAY), '媒体', BODY))
    local = Article('强脑科技发布脑电头环', 'https://www.brainco.cn/1', str(DAY), '企业')
    assert watch.classify(local) == ('BrainCo', '国内', True)


@pytest.mark.parametrize('kind,owner,record', [
    ('github_org', 'facebookresearch', {'full_name': 'facebookresearch/universal-brain',
                                     'created_at': '2026-12-09T01:00:00Z', 'description': 'EEG foundation model'}),
    ('hf_models', 'facebook', {'id': 'facebook/universal-brain-base', 'createdAt': '2026-12-09T01:00:00Z',
                               'tags': ['eeg', 'meg']})])
def test_owner_and_creation_date_guard(kind, owner, record):
    spec = dict(id='repo', name='Meta', kind=kind, owner=owner)
    key = 'full_name' if kind == 'github_org' else 'id'
    bad = dict(record, **{key: 'someone/brain'})
    old = dict(record, created_at='2025-01-01', createdAt='2025-01-01', lastModified=str(DAY))
    calls = []
    reader = SimpleNamespace(get=lambda url: calls.append(url) or BODY * 4, observations=[])
    raw = json.dumps([bad, old, dict(record, fork=True), record])
    result = repository_entries(raw, spec, DAY, 14, reader)
    assert len(result) == len(calls) == 1
    item = result[0]
    assert item.published == '2026-12-09' and item.date_evidence == 'repository_created'
    assert not item.content_verified and item.body
    assert ReleaseWatch(CFG, DAY).classify(item) == ('Meta', '海外', True)
    reader.get = lambda url: 'error'
    assert not repository_entries(raw, spec, DAY, 14, reader)


def test_full_digest_can_replace_one_weaker_item_and_keeps_quota(monkeypatch):
    state = State(':memory:')
    cfg = dict(CFG, windows=dict.fromkeys(CFG['windows'], 14), max_items=2, max_category_items=1)
    picks = [Article('普通行业新闻', 'https://example.org/one', str(DAY), '媒体', relevance=60),
             Article('另一条政策', 'https://example.org/two', str(DAY), '媒体', category='政策', relevance=50)]
    extra = model()
    extra.event_date, extra.content_verified = '2026-12-09', True
    chosen = include_release(picks, [extra], cfg, state, None, DAY, 3)
    assert len(chosen) == 2 and picks[1] in chosen and extra in chosen
    assert '2026-12-09' in render(chosen, DAY, lookback_days=3)[1]
    assert '重点补报' in render(chosen, DAY, lookback_days=3)[1]
    extra.relevance = 40
    assert include_release(picks, [extra], cfg, state, None, DAY, 3) == picks
    extra.relevance = 99
    monkeypatch.setattr('brainsong.major.previously_covered', lambda *a: True)
    assert include_release(picks, [extra], cfg, state, None, DAY, 3) == picks
    state.close()


def test_targeted_alternate_and_budget():
    watch = ReleaseWatch(CFG, DAY)
    daily = SelectionAudit()
    daily.unreadable = [Article('knowledge', 'https://toknow.ai/', str(DAY), '聚合',
                                'Universal Brain Model: Meta’s AI Model That Reads Five Kinds of Brain Recordings',
                                relevance=90)] * 8
    calls = []
    provider = SimpleNamespace(search=lambda query, **kw: calls.append((query, kw)) or [])
    watch.search(provider, None, None, daily, [], lambda *a: {})
    assert len(calls) == len(watch.plan['queries']) + 1
    assert calls[-1] == ('Meta Universal Brain Model', {'domain': 'aidemos.atmeta.com', 'recency': 'oneMonth'})
    provider.search_overdue = True
    watch.search(provider, None, None, daily, [], lambda *a: {})
    assert len(calls) == len(watch.plan['queries']) + 1


def test_end_to_end_major_release_from_unrelated_brand(tmp_path, monkeypatch):
    cfg = dict(CFG, section_refill={'enabled': False}, competitors={'全域智能': ['全域智能']},
               max_items=1, brain_model_queries=[], overseas_giant_queries=[])
    monkeypatch.setattr(pipeline, 'load', lambda root: (dict(cfg, routing=None), POLICY, []))
    monkeypatch.setattr(pipeline, 'api_key', lambda: 'mock')
    monkeypatch.setattr(pipeline, 'queries', lambda *a: [])
    monkeypatch.setattr(pipeline, 'competitor_queries', lambda *a: ['Omni-EEG'])
    monkeypatch.setattr(pipeline, 'detect_product_launches', lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, 'enrich_product_pages', lambda *a, **kw: None)
    monkeypatch.setattr(Reader, 'get', lambda *args: '<article>' + BODY * 3 + '</article>')

    def search(self, query, **kwargs):
        if query == 'Omni-EEG' and kwargs['recency'] == 'oneWeek':
            return [dict(title=TITLE, link=model().url, publish_date='2026-12-11', content=BODY)]
        return []

    def chat(self, task, payload, **kwargs):
        if 'articles' in payload:
            return {'items': [dict(id=a['id'], accept=True, relevance=93, tags=['脑电'],
                                   category='行业', source_kind='media') for a in payload['articles']]}
        if 'body' in payload:
            return dict(relevant=True, single_event=True, event_date='2026-12-09',
                        date_quote='2026年12月9日', focus_quote=BODY, subject='Meta', category='行业')
        if 'evidence' in payload:
            return {'summary': BODY}
        pytest.fail('unexpected call')

    monkeypatch.setattr(OfficialGLM, 'search', search)
    monkeypatch.setattr(OfficialGLM, 'chat', chat)
    result = pipeline.run(tmp_path, DAY)
    path = Path(result['report'])
    assert '重点补报' in path.read_text(encoding='utf-8')
    row = json.loads(path.with_name('brief.json').read_text(encoding='utf-8'))['items'][0]
    assert row['event_date'] == '2026-12-09' and not row['competitor_event']
    funnel = json.loads(path.with_name('selection.json').read_text(encoding='utf-8'))
    assert funnel['major_backfill'] == 1 and funnel['major_regions']['海外']['verified'] == 1


def test_report_age_and_official_ownership():
    watch = ReleaseWatch(CFG, DAY)
    item = model('https://aidemos.atmeta.com/universal-brain/')
    other = model('https://aidemos.atmeta.com.example.org/fake')
    watch.observe([item, other], 'web')
    item.content_verified = True
    item.event_date = '2026-12-09'
    assert watch.qualifies(item)
    assert '50.0%' in watch.report([item])
    assert watch.stats['海外']['mean_report_age_days'] == 8
    item.event_date = '2026-12-03'
    assert not watch.qualifies(item)


def test_official_repository_date_and_approval_no_product_date_inference():
    from brainsong.acquisition import business_context
    from brainsong.verification import verify_finalist
    raw = json.dumps([dict(full_name='facebookresearch/brain-perception-decoder',
                           created_at='2026-12-10T10:00:00Z', description='Brain Perception Decoder')])
    spec = next(s for s in SOURCES if s['id'] == 'meta-repos')
    reader = SimpleNamespace(get=lambda url: 'Brain Perception Decoder for fMRI recordings. ' * 6)
    item = repository_entries(raw, spec, DAY, 14, reader)[0]
    assert business_context(item, CFG)
    provider = SimpleNamespace(chat=lambda *a, **kw: dict(relevant=True, single_event=True))
    state = State(':memory:')
    assert verify_finalist(item, reader, provider, state, DAY)
    assert item.event_date == '2026-12-10' and item.content_verified
    watch = ReleaseWatch(CFG, DAY)
    assert not watch.qualifies(item)  # no relevance assessment yet
    item.relevance = 90
    assert watch.qualifies(item)
    item.major_backfill = True
    assert '仓库创建日' in render([item], DAY, lookback_days=3)[1]
    state.close()
