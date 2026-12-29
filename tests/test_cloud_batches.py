from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from brainsong import pipeline
from brainsong.model import Article
from brainsong.progress import Progress
from brainsong.state import State

DAY = date(2026, 9, 18)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def skip_page_verification_for_batch_quota_tests(monkeypatch):
    # This module tests the quota/refill scheduler, not the separate finalist
    # HTTP/date verification contract.
    def verified(item, *args, **kwargs):
        item.content_verified = True
        item.event_date = item.published
        return True
    monkeypatch.setattr(pipeline, 'verify_finalist', verified)


class NoNetwork:
    def get(self, url):
        pytest.fail('Unexpected page request: ' + url)


def make_item(n, category='行业', published='2026-09-18', title=None):
    category = ['行业', '资本', '政策'][n % 3] if category == '行业' else category
    if category == '资本' and title is None:
        title = f'脑机接口新品融资进展{n}'
    return Article(title or f'脑机接口新品研发进展{n}', f'https://example.org/{n}',
                   published, '官网', '公司发布脑电采集设备，提供面向教育和睡眠研究的数据采集功能。', category=category)


def run_batch(tmp_path, monkeypatch, items, reject_first=False, counts=None, cfg_updates=None):
    cfg, policy, _ = pipeline.load(ROOT)
    cfg["max_items"] = 7  # Exercise refill and scheduling with a larger synthetic pool.
    cfg.update(cfg_updates or {})
    state = State(tmp_path / 'test.sqlite3')
    if counts:
        state.put('counts', counts)
    state.retain_candidates(items, DAY)
    assessed = []
    def assess(batch, *args):
        assessed.extend(a.identity for a in batch)
        for a in batch:
            a.accepted = bool(a.matches)
        return [a for a in batch if a.accepted]
    monkeypatch.setattr(pipeline, 'relevance_filter', assess)
    monkeypatch.setattr(pipeline, 'merge_event_reports', lambda items, *args: items)
    def finish(item, *args, **kwargs):
        return not (reject_first and item.url.endswith('/0'))
    monkeypatch.setattr(pipeline, 'finish_item', finish)
    pool, picks = pipeline.process_candidates(items, cfg, policy['rules'], policy['exclude'],
        state, object(), NoNetwork(), DAY, Progress(tmp_path / 'progress.log'))
    return state, assessed, pool, picks


def test_weighted_batches_stop_and_keep_remaining(tmp_path, monkeypatch):
    unrelated = [make_item(100+i, '政策', title=f'普通财政事项公示{i}') for i in range(100)]
    relevant = [make_item(i) for i in range(30)]
    state, assessed, pool, picks = run_batch(tmp_path, monkeypatch, unrelated + relevant)
    assert len(picks) == 7
    assert 12 <= len(assessed) <= 24  # Category quotas may require a third batch, then one check.
    assert all(a.matches for a in picks)
    assert len(state.candidates()) == len(pool) == 130
    assert state.db.execute('select count(*) from delivered').fetchone()[0] == 0
    state.close()


def test_many_unknown_dates_cannot_starve_ready_news(tmp_path, monkeypatch):
    missing = [make_item(100+i, published='') for i in range(60)]
    ready = [make_item(i) for i in range(9)]
    state, assessed, _, picks = run_batch(tmp_path, monkeypatch, missing + ready,
                                          cfg_updates={'max_analysis_candidates': 9})
    assert len(picks) == 7
    assert set(assessed).issubset({a.identity for a in ready})
    assert len(state.candidates()) == 69
    state.prune(DAY, 3, drop_undated=True)
    assert len(state.candidates()) == 69  # Undated evidence stays available within the window.
    assert not any(state.deleted(a) for a in missing)
    state.close()


def test_full_academic_direction_yields_to_industry_and_capital():
    picks = [make_item(i, '学术') for i in range(3)]
    more_papers = [make_item(i+10, '学术') for i in range(20)]
    industry = make_item(30)
    capital = make_item(31)
    estimate = lambda a: 100 if a.category == '学术' else 70
    batch = pipeline.direction_batch(more_papers + [industry, capital], picks,
                                     {'max_category_items': 3}, estimate, 6)
    assert batch == [industry, capital] or batch == [capital, industry]


def test_analysis_slots_are_balanced_before_deepening_one_direction():
    papers = [make_item(i, '学术') for i in range(20)]
    other = [make_item(i) for i in range(30,39)]
    batch = pipeline.direction_batch(papers+other, [], {}, lambda a: 100 if a.category == '学术' else 70, 6)
    counts = {category:sum(a.category == category for a in batch)
              for category in {'学术','行业','资本','政策'}}
    assert all(counts[category] >= 1 for category in counts)
    assert counts['学术'] <= 2


def test_analysis_slots_follow_direction_priority_within_each_round():
    order = ['政策', '行业', '资本', '学术']
    rows = [Article(f'脑机接口进展{category}{i}', f'https://example.org/{category}/{i}',
                    str(DAY), '官网', '脑电产品发布新进展。', category=category)
            for i in range(2) for category in order]
    batch = pipeline.direction_batch(rows, [], {}, lambda a: 80, len(rows))
    assert [item.category for item in batch] == order * 2


def test_single_source_is_deprioritized_before_paid_analysis():
    rows = [Article(f'脑电新品A{i}', f'https://alpha.example.org/{i}', str(DAY), '甲媒体',
                    '脑电耳机新品发布。', category='行业') for i in range(8)]
    rows += [Article(f'脑电新品B{i}', f'https://beta.example.org/{i}', str(DAY), '乙媒体',
                     '脑电耳机新品发布。', category='行业') for i in range(2)]
    source_counts = Counter()
    chosen = pipeline.direction_batch(rows, [],
        {'max_analysis_candidates': 8, 'max_source_share': .25},
        lambda a: 100 if 'alpha' in a.url else 50, 4, source_counts=source_counts)
    assert sum('alpha' in a.url for a in chosen) == 2
    assert sum('beta' in a.url for a in chosen) == 2
    assert sum(source_counts.values()) == 4


def test_single_source_quota_blocks_weak_overflow_but_not_direct_eeg():
    weak = [Article(f'课堂耳机支持听觉训练{i}', f'https://alpha.example.org/{i}',
                    str(DAY), '甲媒体', category='行业') for i in range(8)]
    other = [Article(f'课堂耳机支持听觉训练B{i}', f'https://beta.example.org/{i}',
                     str(DAY), '乙媒体', category='行业') for i in range(2)]
    direct = Article('脑电耳机新品发布', 'https://alpha.example.org/direct',
                     str(DAY), '甲媒体', category='行业')
    counts = Counter()
    cfg = {'max_analysis_candidates': 8, 'max_source_share': .25}
    chosen = pipeline.direction_batch(weak + other, [], cfg, lambda _: 80, 8,
                                      source_counts=counts)
    assert len(chosen) == 4
    assert sum(item.url.startswith('https://alpha.') for item in chosen) == 2
    assert len(weak + other) == 10  # Candidates are not truncated or removed.
    next_batch = pipeline.direction_batch([direct], [], cfg, lambda _: 95, 1,
                                          source_counts=counts)
    assert next_batch == [direct]


def test_full_direction_gets_only_one_clear_replacement_check():
    picks = [make_item(i, '学术') for i in range(3)]
    papers = [make_item(i+10, '学术') for i in range(5)]
    replacements = Counter()
    first = pipeline.direction_batch(papers, picks,
        {'max_category_items':3,'max_academic_items':3,
         'max_replacement_candidates_per_category':1,'replacement_margin':1.25},
        lambda a:100 if a in picks else 200,3,replacement_counts=replacements)
    second = pipeline.direction_batch(papers, picks,
        {'max_category_items':3,'max_academic_items':3,
         'max_replacement_candidates_per_category':1,'replacement_margin':1.25},
        lambda a:100 if a in picks else 200,3,replacement_counts=replacements)
    assert len(first)==1 and second==[]


def test_skipped_metadata_does_not_spend_ai_budget(tmp_path, monkeypatch):
    cfg, policy, _ = pipeline.load(ROOT)
    cfg["max_items"] = 7  # Exercise refill and scheduling with a larger synthetic pool.
    cfg['max_analysis_candidates'] = 3
    state = State(tmp_path / 'state.db')
    rows = [make_item(i) for i in range(9)]
    for a in rows:
        a.summary = a.source_summary = a.body = a.source_excerpt = ''
    reads = []
    class Reader:
        def get(self, url):
            reads.append(url)
            return 'old' if len(reads) <= 6 else 'new'
    def metadata(a, html):
        a.published = '2020-01-01' if html == 'old' else str(DAY)
        a.summary = '公司发布脑电耳机新品，支持脑电数据采集和教育研究。'
    assessed = []
    def assess(batch, *args):
        assessed.extend(batch)
        return batch
    monkeypatch.setattr(pipeline, 'metadata', metadata)
    monkeypatch.setattr(pipeline, 'relevance_filter', assess)
    monkeypatch.setattr(pipeline, 'merge_event_reports', lambda items,*args: items)
    monkeypatch.setattr(pipeline, 'finish_item', lambda *args,**kwargs: True)
    pipeline.process_candidates(rows,cfg,policy['rules'],policy['exclude'],state,object(),Reader(),DAY,lambda *args,**kwargs: None)
    assert len(reads) == 9 and len(assessed) == 3
    assert len(state.candidates()) == 3
    assert all(a.published == str(DAY) for a in state.candidates())
    state.close()


def test_expired_articles_never_fetch_or_score(tmp_path, monkeypatch):
    old = make_item(90, published='2025-01-01')
    old.summary = old.body = old.source_summary = old.source_excerpt = ''
    state, assessed, _, picks = run_batch(tmp_path, monkeypatch, [old] + [make_item(i) for i in range(12)])
    assert old.identity not in assessed
    assert len(picks) == 7
    state.prune(DAY, 3, drop_undated=True)
    assert old.identity not in {a.identity for a in state.candidates()}
    assert state.deleted(old)
    state.close()


def test_failed_summary_keeps_original_ranked_link(tmp_path, monkeypatch):
    state, _, _, picks = run_batch(tmp_path, monkeypatch, [make_item(i) for i in range(15)], True)
    assert len(picks) == 7
    kept = next(a for a in picks if a.url.endswith('/0'))
    assert kept.summary_kind == 'link_only' and not kept.summary
    state.close()


def test_analysis_continues_past_initial_budget_when_fewer_than_seven_selected(tmp_path, monkeypatch):
    cfg, policy, _ = pipeline.load(ROOT)
    cfg["max_items"] = 7  # Exercise refill and scheduling with a larger synthetic pool.
    cfg['max_analysis_candidates'] = 3
    state = State(tmp_path / 'refill.db')
    rows = [make_item(i) for i in range(15)]
    assessed = []
    def assess(batch, *args):
        result = []
        for item in batch:
            item.accepted = len(assessed) >= 3
            assessed.append(item.identity)
            if item.accepted:
                result.append(item)
        return result
    monkeypatch.setattr(pipeline, 'relevance_filter', assess)
    monkeypatch.setattr(pipeline, 'merge_event_reports', lambda items, *args: items)
    monkeypatch.setattr(pipeline, 'finish_item', lambda *args, **kwargs: True)
    _, picks = pipeline.process_candidates(rows, cfg, policy['rules'], policy['exclude'],
        state, object(), NoNetwork(), DAY, Progress(tmp_path / 'refill.log'))
    assert len(picks) == 7
    assert len(assessed) > cfg['max_analysis_candidates']
    assert 'analysis refill' in (tmp_path / 'refill.log').read_text(encoding='utf-8')
    state.close()


def test_short_report_refills_from_source_overflow(tmp_path, monkeypatch):
    # The normal publisher share should balance the first batches, not strand
    # otherwise eligible articles when no other publishers can fill the brief.
    monkeypatch.setattr(pipeline, 'business_signal_tier', lambda item, cfg: 2)
    state, assessed, _, picks = run_batch(
        tmp_path, monkeypatch, [make_item(i) for i in range(12)],
        cfg_updates={'max_analysis_candidates': 4, 'max_source_share': .25})
    assert len(picks) == 7
    assert len(assessed) >= 7
    assert 'refill source share relaxed' in (tmp_path / 'progress.log').read_text(encoding='utf-8')
    state.close()


def test_short_report_refills_from_undated_article_reads(tmp_path, monkeypatch):
    cfg, policy, _ = pipeline.load(ROOT)
    cfg["max_items"] = 7  # Exercise refill and scheduling with a larger synthetic pool.
    cfg.update(max_metadata_reads=1, max_refill_metadata_reads=12)
    state = State(tmp_path / 'metadata-refill.db')
    rows = [make_item(i, published='') for i in range(12)]
    reads = []
    class Reader:
        def get(self, url):
            reads.append(url)
            return '<html>article</html>'
    def metadata(item, html):
        item.published = str(DAY)
        item.date_evidence = 'article'
    def assess(batch, *args):
        for item in batch:
            item.accepted = True
        return batch
    monkeypatch.setattr(pipeline, 'metadata', metadata)
    monkeypatch.setattr(pipeline, 'relevance_filter', assess)
    monkeypatch.setattr(pipeline, 'merge_event_reports', lambda items, *args: items)
    monkeypatch.setattr(pipeline, 'finish_item', lambda *args, **kwargs: True)
    _, picks = pipeline.process_candidates(
        rows, cfg, policy['rules'], policy['exclude'], state, object(), Reader(), DAY,
        Progress(tmp_path / 'metadata-refill.log'))
    assert len(picks) == 7
    assert len(reads) >= 7
    assert 'refill metadata budget expanded' in (
        tmp_path / 'metadata-refill.log').read_text(encoding='utf-8')
    state.close()


def test_academic_cap_survives_batches(tmp_path, monkeypatch):
    items = [make_item(i, '学术') for i in range(12)] + [make_item(i+30) for i in range(15)]
    state, _, _, picks = run_batch(tmp_path, monkeypatch, items)
    assert len(picks) == 7
    assert sum(a.category == '学术' for a in picks) <= 3
    state.close()


def test_errors_are_flushed_before_completion(tmp_path):
    state = State(tmp_path / 'test.sqlite3')
    path = tmp_path / 'progress.log'
    state.progress = Progress(path)
    state.error(DAY, '文章读取:https://example.org/private-query', ValueError('secret-response'))
    text = path.read_text(encoding='utf-8')
    assert 'ValueError' in text
    assert 'secret-response' not in text and 'private-query' not in text
    state.close()


def test_due_exploration_gets_a_chance_before_stop(tmp_path, monkeypatch):
    discovery = make_item(100, title='柔性生物传感初创发布技术')
    discovery.summary = '初创团队发布柔性生物传感设备，用于消费级可穿戴产品。'
    state, assessed, _, picks = run_batch(tmp_path, monkeypatch,
        [make_item(i) for i in range(30)] + [discovery], counts={'total': 7, 'exploration': 0})
    assert discovery.identity in assessed[:6]
    assert len(picks) == 7
    # Exploration gets analysis opportunity, not a guaranteed final slot.
    assert sum(a.exploration for a in picks) <= 1
    state.close()
