from datetime import date
from pathlib import Path


from brainsong import pipeline
from brainsong.competitors import competitor_event, low_signal_title
from brainsong.editor import render
from brainsong.model import Article
from brainsong.recovery import SelectionAudit
from brainsong.state import State
from brainsong.verification import inspect_event

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 14)


def test_december_report_regressions():
    cfg, _, _ = pipeline.load(ROOT)
    for title, summary in [
        ('从0到1：EEG-ExPy完整安装教程，5分钟搭建可运行的脑电实验环境', '发布新版软件，适配 Muse 脑电头环'),
        ('结论先行：岩山科技今天逆势涨停，本质是脑机接口催化', '岩山科技推出脑电模型'),
    ]:
        row = Article(title, 'https://example.org/a', str(DAY), '转载', summary)
        assert low_signal_title(title)
        assert not competitor_event(row, cfg)
    row = Article('亮相央视 APEC财经之夜柔灵科技携脑机接口产品登陆机器人嘉年华',
                  'https://www.vbdata.cn/intelDetail/1153276', '2026-11-17', '动脉网')
    assert competitor_event(row, cfg) == '竞品·柔灵科技·公司新闻'


def test_exact_typographic_evidence_and_alias():
    class AI:
        def chat(self, *args, **kwargs):
            return self.answer
    ai = AI()
    row = Article('新品发布', 'https://example.org/a', str(DAY), '媒体',
                  body='１２月１３日，强脑科技发布“脑电\n耳机”。')
    ai.answer = dict(relevant=True, single_event=True, event_date='2026-12-13',
                     date_quote='12月13日', focus_quote='强脑科技发布"脑电耳机"。', subject='BrainCo')
    aliases = {'BrainCo': ['BrainCo', '强脑科技']}
    result = inspect_event(row, ai, aliases=aliases)
    assert result[2] == '强脑科技发布“脑电\n耳机”。' and result[4] == '强脑科技'
    for key, wrong in [('event_date', '2026-12-01'), ('focus_quote', '强脑科技计划发布脑电耳机'),
                       ('subject', '其他厂商')]:
        original = ai.answer[key]
        ai.answer[key] = wrong
        checked = inspect_event(row, ai, aliases=aliases)
        assert checked[0]
        for field, index in [('event_date', 1), ('focus_quote', 2), ('subject', 4)]:
            assert checked[index] == ('' if field == key else result[index])
        ai.answer[key] = original


def test_vacancies_only_and_no_reprints():
    cfg, _, _ = pipeline.load(ROOT)
    cfg.update(max_items=2)
    state = State(':memory:')
    daily = Article('教育耳机新品量产', 'https://example.org/a', str(DAY), '媒体', relevance=65)
    older = Article('柔灵科技亮相展会', 'https://example.org/c', '2026-11-17', '来源', relevance=98,
                    competitor_event='竞品·柔灵科技·公司新闻')
    copy = Article(daily.title, 'https://example.org/b', str(DAY), '转载', relevance=100)
    result = pipeline.append_backfill([daily], [older, copy], cfg, 30, state, object(), DAY)
    assert daily in result and older in result and len(result) == 2
    assert pipeline.append_backfill(result, [copy], cfg, 30, state, object(), DAY) == result
    state.close()


def test_weekly_recovers_blocked_finance_and_verified_paper(monkeypatch):
    cfg, policy, sources = pipeline.load(ROOT)
    state = State(':memory:')
    title = '新创脑电耳机公司完成天使轮融资'
    original = Article(title, 'https://mp.weixin.qq.com/s/unavailable', str(DAY),
                       '公众号', '', category='资本')
    sentence = '新创脑电耳机公司完成天使轮融资，资金将用于新款可穿戴设备的量产。'

    class Reader:
        observations = []
        def get(self, url):
            if 'weixin' in url:
                raise ValueError('robots禁止抓取')
            assert url == 'https://news.pedaily.cn/articles/2'
            return '<meta property="article:published_time" content="2026-12-10"><article>' + sentence + '</article>'

        def arxiv_api(self, url):
            return """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
                <title>Wearable EEG foundation model</title><id>http://arxiv.org/abs/2612.12345v1</id>
                <published>2026-12-09T00:00:00Z</published><updated>2026-12-09T00:00:00Z</updated>
                <summary>EEG wearable foundation models for emotional decoding and sleep studies.</summary>
                </entry></feed>"""

    class AI:
        calls = []
        def search(self, query, domain='', recency=''):
            assert recency == 'oneWeek'
            self.calls.append(query)
            if query == title:
                return [dict(title=title, link='https://' + host + '/articles/2',
                             publish_date='2026-12-10', content='融资报道提及新型耳机计划用于教育市场。')
                        for host in ['fakepedaily.cn', 'news.pedaily.cn']]
            return []

        def chat(self, task, payload, **kwargs):
            if 'articles' in payload:
                return {'items': [dict(id=a['id'], accept=True, relevance=95, tags=['脑电'],
                                       category='学术' if 'arxiv' in a['url'] else '资本',
                                       source_kind='media') for a in payload['articles']]}
            assert payload['body'] == sentence
            return dict(relevant=True, single_event=True, focus_quote=sentence, category='资本')

    ai, reader = AI(), Reader()
    daily, weekly = SelectionAudit(), SelectionAudit()
    monkeypatch.setattr(pipeline, 'finish_item', lambda *a, **kw: True)
    def progress(*args, **kwargs):
        pass
    args = (cfg, policy['rules'], policy['exclude'], state, ai, reader, DAY, progress)
    pool, picks = pipeline.process_candidates([original], *args, audit=daily)
    assert not picks and daily.unreadable == [original]
    picks = pipeline.refill_sections(*args, sources, [], [], pool, picks, daily, weekly)
    assert {a.category for a in picks} == {'资本', '学术'}
    assert all(a.content_verified for a in picks)
    assert next(a for a in picks if a.category == '资本').source_summary == sentence
    assert all('fakepedaily' not in a.url and 'weixin' not in a.url for a in picks)
    assert len(ai.calls) == 4
    assert weekly.counts['学术']['verified'] == weekly.counts['资本']['selected'] == 1
    state.close()


def test_blocked_page_skips_grading_but_is_available_for_recovery():
    cfg, policy, _ = pipeline.load(ROOT)
    state = State(':memory:')
    audit = SelectionAudit()
    item = Article('脑机接口企业融资', 'https://mp.weixin.qq.com/s/story', str(DAY), '公众号',
                   '脑电耳机企业完成新一轮融资，资金将用于产品开发。')

    class Blocked:
        def known_blocked(self, url):
            return True

    _, picks = pipeline.process_candidates([item], cfg, policy['rules'], policy['exclude'],
        state, object(), Blocked(), DAY, lambda *a, **kw: None, audit=audit)
    assert not picks
    assert audit.counts['资本']['blocked_before_ai'] == 1
    assert audit.counts['资本']['analysed'] == 0
    assert audit.unreadable == [item]
    state.close()


def test_refill_label_and_funnel():
    from brainsong.recovery import audit_markdown
    daily = Article('脑电产品', 'https://example.org/one', str(DAY), '媒体')
    week = Article('融资', 'https://example.org/two', '2026-12-09', '媒体', category='资本')
    month = Article('展会', 'https://example.org/three', '2026-11-19', '媒体',
                    competitor_event='竞品·柔灵科技·公司新闻')
    _, body = render([daily, week, month], DAY, lookback_days=3)
    assert body.count('近7天补录') == body.count('近30天补录') == 1
    audit = SelectionAudit()
    audit.count(week, 'pool')
    week.category = '行业'
    audit.count(week, 'approved')
    assert audit.counts['资本']['approved'] == 1
    report = audit_markdown({'weekly': audit}, [daily, week, month])
    assert '行业 3 条' in report and '竞品消息 1 条' in report


def test_report_integrates_three_windows_without_network(tmp_path, monkeypatch):
    import json
    from brainsong.collect import Reader
    from brainsong.provider import OfficialGLM

    cfg, policy, _ = pipeline.load(ROOT)
    cfg['competitors'] = {'柔灵科技': ['柔灵科技']}
    cfg['competitor_press'] = []
    cfg['search_topics'] = {'核心': '新品 技术'}
    cfg['section_refill']['enabled'] = True  # Legacy opt-in, never used in production
    cfg['max_items'] = 3
    capital_query = cfg['section_refill']['queries']['资本'][0]
    pages = {
        'today': ('脑电耳机采集能力提升', str(DAY), '行业', '科技企业将新型脑电耳机用于课堂注意力训练，设备可同步记录耳周信号。'),
        'week': ('脑机接口企业融资', '2026-12-09', '资本', '脑机接口企业获得新一轮融资，将资金用于非侵入式脑电采集设备研发。'),
        'month': ('柔灵科技亮相消费电子展', '2026-11-29', '行业', '柔灵科技在消费电子展上亮相，展示搭载脑电监测功能的智能安睡仪。'),
    }

    def search(self, query, domain='', recency='oneMonth'):
        if recency == 'oneMonth':
            key = 'month'
        elif query == capital_query:
            key = 'week'
        elif query == 'daily':
            key = 'today'
        else:
            return []
        title, day, _, text = pages[key]
        return [dict(link='https://example.org/' + key, title=title, publish_date=day, content=text)]

    def read(self, url):
        _, day, _, text = pages[url.rsplit('/', 1)[-1]]
        return f'<meta property="article:published_time" content="{day}"><article>{text}</article>'

    def chat(self, task, payload, **kwargs):
        if 'articles' in payload:
            return {'items': [dict(id=a['id'], accept=True, relevance=98, tags=['脑电'],
                        category=pages[a['url'].rsplit('/', 1)[-1]][2], source_kind='media')
                        for a in payload['articles']]}
        if 'body' in payload:
            return dict(relevant=True, single_event=True, focus_quote=payload['body'])
        if 'new' in payload:
            return {'duplicate': False}
        if 'evidence' in payload:
            return {'summary': payload['evidence']}
        raise AssertionError('unexpected call')

    monkeypatch.setattr(pipeline, 'load', lambda root: (dict(cfg, routing=None), policy, []))
    monkeypatch.setattr(pipeline, 'api_key', lambda: 'mock')
    monkeypatch.setattr(pipeline, 'queries', lambda *a: [('核心', 'daily')])
    monkeypatch.setattr(pipeline, 'bing_news', lambda *a, **kw: [])
    monkeypatch.setattr(Reader, 'get', read)
    monkeypatch.setattr(OfficialGLM, 'search', search)
    monkeypatch.setattr(OfficialGLM, 'chat', chat)
    monkeypatch.setattr(pipeline, 'detect_product_launches', lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, 'enrich_product_pages', lambda *a, **kw: None)
    result = pipeline.run(tmp_path, DAY)
    assert result['items'] == 3 and not result['sent']
    out = Path(result['report']).parent
    report = (out / 'brief.md').read_text(encoding='utf-8')
    assert all(r[0] in report for r in pages.values())
    assert report.count('近7天补录') == report.count('近30天补录') == 1
    stats = json.loads((out / 'selection.json').read_text(encoding='utf-8'))
    assert stats['final'] == {'行业': 2, '学术': 0, '资本': 1, '政策': 0}
    assert stats['competitor_items'] == 1
    assert '资本 1 条' in (out / 'selection.md').read_text(encoding='utf-8')
