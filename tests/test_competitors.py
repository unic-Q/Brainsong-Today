from datetime import date
import json
from pathlib import Path

from brainsong.competitors import competitor_event
from brainsong.editor import render
from brainsong.model import Article
from brainsong.pipeline import load


def test_previous_live_preview_excludes_reprint_but_allows_new_event(tmp_path):
    from brainsong.pipeline import add_prior_previews
    from brainsong.state import State

    day = date(2026, 12, 3)
    funding = Article('米哈游退出，交大系基金投资接手「零唯一思」丨36氪首发',
                      'https://example.org/funding', '2026-11-06', '零唯一思官网')
    model = Article('零唯一思开源新模型', 'https://example.org/model', str(day), '零唯一思官网')
    for folder, article in [('2026-12-01/live-preview', funding), ('2026-12-03/live-preview', model),
                            ('2026-12-02/offline-preview', model)]:
        path = tmp_path / folder
        path.mkdir(parents=True)
        (path / 'brief.json').write_text(json.dumps({'items': [dict(article.record(), stars='★')]}),
                                         encoding='utf-8')
    formal = State(':memory:')
    daily = formal.snapshot()
    add_prior_previews(daily, tmp_path, day, 60)
    monthly = daily.snapshot()
    reprint = Article(funding.title, 'https://example.net/reprint', funding.published, '媒体')
    for state in (daily, monthly):
        assert state.sent(funding) and state.sent(reprint) and not state.sent(model)
        assert [a.identity for a in state.recent_sent_events(day)] == [funding.identity]
        state.close()
    assert not formal.sent(funding)
    formal.close()


def test_competitor_preview_and_ambiguous_names():
    cfg, _, _ = load(Path(__file__).resolve().parents[1])
    for name, company in [
        ('岩思类脑', '岩山科技'),
        ('未来脑律', '未来脑律'),
        ('脑韵科技', '脑韵科技'),
        ('神舞科技', '神舞科技'),
        ('心可启境科技', '心可启境科技'),
    ]:
        article = Article(f'{name}完成融资', 'https://example.org/news', '2026-12-01', '测试')
        assert competitor_event(article, cfg) == f'竞品·{company}·融资与并购'
    day = date(2026, 12, 1)
    rows = []
    for title, expected in [
        ('全域智能开放 Omni-EEG 模型', '模型动态'),
        ('零唯一思完成融资', '融资与并购'),
        ('小柔享睡新品开售', '产品动态'),
        ('BrainCo 宣布渠道合作', '公司新闻'),
        ('Muse announces tour', ''),
        ('岩山科技宣布普通人事任命', ''),
    ]:
        item = Article(title, 'https://example.org/news', str(day), '测试')
        item.competitor_event = competitor_event(item, cfg)
        if expected:
            assert item.competitor_event.endswith(expected)
        else:
            assert not item.competitor_event
        rows.append(item)
    _, body = render(rows, day)
    assert '竞品·全域智能·模型动态' in body
    assert body.count('[竞品·') == 3
    assert '**5.' in body and '**6.' not in body
def test_competitor_quota_refills_with_other_news():
    from brainsong.editor import select, fill_link_only
    from brainsong.state import State

    cfg, _, _ = load(Path(__file__).resolve().parents[1])
    day = date(2026, 12, 1)
    rows = [Article(f'动态{i}', f'https://example.org/{i}', str(day), '测试',
                    category=['行业', '资本', '政策'][i % 3], relevance=100 if i < 6 else 65,
                    competitor_event='竞品动态' if i < 6 else '') for i in range(12)]
    cfg['scoring']['category_weights'] = dict.fromkeys(cfg['windows'], 1)
    state = State(':memory:')
    try:
        picks = select(rows, state, day, cfg)
        assert len(picks) == 7
        assert sum(bool(a.competitor_event) for a in picks) == 3
        for row in rows:
            row.summary_kind = 'failed'
        fallback = fill_link_only([], rows, state, day, cfg)
        assert len(fallback) == 7
        assert sum(bool(a.competitor_event) for a in fallback) == 3
    finally:
        state.close()


def test_monthly_competitors_filter_history_and_age(monkeypatch):
    from brainsong import pipeline
    from brainsong.collect import Reader
    from brainsong.state import State

    cfg, policy, _ = load(Path(__file__).resolve().parents[1])
    cfg['competitors'] = {'零唯一思': ['零唯一思']}
    day = date(2026, 12, 1)
    state = State(':memory:')
    titles = ['零唯一思完成融资', '零唯一思发布脑电模型', '零唯一思推出脑电新品']
    rows = [dict(title=title, link=f'https://example.org/story/{i}', publish_date=stamp)
            for i, (title, stamp) in enumerate(zip(titles, ['2026-11-06', '2026-11-15', '2026-11-01']))]
    from brainsong.collect import from_search
    state.mark(from_search(rows[:1]), day, 'sent')

    class Provider:
        def search(self, query, recency):
            assert recency == 'oneMonth'
            return rows

    def process(items, monthly, *args, **kwargs):
        assert monthly['lookback_days'] == 30 and monthly['max_items'] == 3
        assert [a.title for a in items] == titles[1:2]
        return items, items

    monkeypatch.setattr(pipeline, 'process_candidates', process)
    try:
        selected = pipeline.monthly_competitors(cfg, policy['rules'], policy['exclude'], state,
            Provider(), Reader(), day, lambda *a, **k: None, [], [], cached_only=False, no_ai=False)
        assert [a.title for a in selected] == titles[1:2]
    finally:
        state.close()


def test_watchlist_evidence_and_event_priority():
    cfg, _, _ = load(Path(__file__).resolve().parents[1])
    for title, summary, expected in [
        ('BrainCo 发布脑电耳机', '去年完成融资，与 Neurable 合作。', 'BrainCo·产品动态'),
        ('OmniEEG 开源新权重', '', '全域智能·模型动态'),
        ('Neurable has raised $2M', '', 'Neurable·融资与并购'),
        ('InteraXon introduces new headband', '', 'Muse·产品动态'),
        ('岩山科技融资余额增加', '岩思类脑', ''),
        ('Muse announces tour', '', ''),
        ('行业周报', 'Neurable 参加活动。另一家公司完成融资。', ''),
        ('NeurableX launches headphones', '', ''),
        ('用户数据如何被使用', 'Interaxon正在用用户脑电数据训练大脑基础模型。', 'Muse·模型动态'),
        ('新款耳机发布', 'Neurable 在展会展示新品。', 'Neurable·产品动态'),
        ('Neurable 与脑机接口', '另一家公司完成融资。', ''),
    ]:
        row = Article(title, 'https://example.org/story', '2026-12-01', '媒体', summary)
        assert competitor_event(row, cfg) == ('竞品·' + expected if expected else '')


def test_mixed_brand_device_registration_and_clinical_progress():
    from brainsong.acquisition import business_context
    from brainsong.editor import prepare
    from brainsong.model import company_keys
    cfg, policy, _ = load(Path(__file__).resolve().parents[1])
    for title, company in [
        ('强脑科技FocusXin医疗版取得两张二类证，适用于6至12岁ADHD儿童', 'BrainCo'),
        ('强脑科技ＦｏｃｕｓＸｉｎ获得第二类医疗器械注册证', 'BrainCo'),
        ('柔灵科技BM01完成医疗器械注册', '柔灵科技'),
        ('神舞科技D1注册申请获受理', '神舞科技'),
        ('BrainCo临床试验完成首例受试者入组', 'BrainCo'),
        ('神舞科技公布临床研究进展', '神舞科技'),
        ('Neuralink Completes First Surgery of LINK Pivotal Study', 'Neuralink'),
        ('Synchron completes pivotal clinical trial', 'Synchron'),
        ('EMOTIV receives FDA clearance', 'EMOTIV'),
    ]:
        row = Article(title, 'https://example.org/story', '', '媒体')
        assert prepare(row, policy['rules'], policy['exclude'])
        row.competitor_event = competitor_event(row, cfg)
        assert row.competitor_event == f'竞品·{company}·公司新闻'
        assert business_context(row, cfg)
        assert company.casefold() in company_keys(row, cfg['scoring'])
        assert not row.content_verified and not row.published
    for title in ('强脑科技用户注册指南', '柔灵科技BM01注册账号领取试用', '强脑科技注册资本变更',
                  'NeurableX completes clinical trial', 'Synchrony Bank clinical trial results',
                  'Muse clinical study results', '岩山科技完成医疗器械注册', 'EMOTIV conference registration'):
        assert not competitor_event(Article(title, 'https://example.org/story', '', '媒体'), cfg)


def test_watchlist_domain_rotation_and_fallback():
    from datetime import timedelta
    from brainsong.competitors import competitor_queries
    from brainsong.pipeline import search_direction

    cfg, _, _ = load(Path(__file__).resolve().parents[1])
    day = date(2026, 12, 1)
    for company in cfg['competitors']:
        plan = competitor_queries(company, cfg, day)
        assert all(len(q) <= 70 for q in plan)
        assert plan[-1] != competitor_queries(company, cfg, day + timedelta(days=1))[-1]

    class Provider:
        def search(self, query, recency, domain):
            assert domain == 'techcrunch.com' and query == 'Neurable'
            return [dict(title=title, link='https://' + host + '/story', publish_date=str(day))
                    for title, host in [('BrainCo 完成融资', 'techcrunch.com'),
                                        ('Neurable 完成融资', 'fake-techcrunch.com'),
                                        ('Neurable launches headphones', 'www.techcrunch.com')]]

    batches, errors = search_direction(Provider(), '竞品·Neurable',
                                       ['site:techcrunch.com Neurable'], cfg, day)
    assert not errors
    assert [b[1] for b in batches] == ['oneDay', 'oneWeek']
    assert [a.title for a in batches[0][3]] == ['Neurable launches headphones']
