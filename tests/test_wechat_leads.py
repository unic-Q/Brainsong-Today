from datetime import date
from pathlib import Path

import pytest

from brainsong.collect import from_search
from brainsong.editor import render
from brainsong.model import Article
from brainsong.pipeline import load
from brainsong.state import State
from brainsong.wechat_leads import fill_title_leads, title_candidate

DAY = date(2026, 12, 14)
CFG, POLICY, _ = load(Path(__file__).resolve().parents[1])
ARGS = (CFG, POLICY['rules'], POLICY['exclude'])
BIZ = 'MzA3MzI4MjgzMw=='
URL = 'http://mp.weixin.qq.com/s?__biz=' + BIZ + '&mid=234&idx=1&sn=' + 'a' * 32


def article(title='研究团队正式发布新一代脑电大模型', url=URL, media='机器之心', day=str(DAY)):
    return from_search([dict(title=title, link=url, media=media, publish_date=day,
                             content='不能采用的搜索摘要：强脑科技完成十亿元融资。')])[0]


def test_clean_title_and_separate_delivery():
    raw = article()
    lead = title_candidate(raw, *ARGS, DAY)
    assert lead.url.startswith('https://mp.weixin.qq.com/s?')
    assert not lead.summary and not lead.source_summary and not lead.content_verified
    assert lead.category == '学术' and not lead.competitor_event and lead.relevance >= 85
    body = render([lead], DAY)[1]
    assert f"**1. [学术] {lead.title}**" in body
    assert f"机器之心 · {DAY} · 标题线索 · 事件日期未核实" in body
    assert '十亿元' not in body and '推荐指数' in body
    state = State(':memory:')
    state.mark([lead], DAY, 'pending')
    assert state.sent(lead)
    state.mark([lead], DAY, 'sent')
    state.record_sent_events([lead], DAY)
    assert not state.recent_sent_events(DAY)
    assert state.sent(lead) and not state.sent(raw)
    state.mark([raw], DAY, 'sent')
    assert state.sent(lead)
    state.close()


@pytest.mark.parametrize('kwargs', [
    {'media': '其他账号'}, {'url': URL.replace(BIZ, 'unknown')},
    {'url': URL + '&__biz=' + BIZ}, {'url': URL.replace('qq.com', 'qq.com.example.org')},
    {'url': 'https://mp.weixin.qq.com/s/short'}, {'url': URL.split('&sn=')[0]},
    {'day': ''}, {'day': '2026-12-11'}, {'day': '2026-12-15'},
    {'title': '新一代脑电大模型即将发布？'}, {'title': '新一代智能手机正式发布'},
    {'title': '脑电耳机回顾：去年发布的产品'}, {'title': '脑电耳机技术有重大突破'},
    {'title': '国家发布脑机接口监管政策'}, {'title': '岩山科技股价涨停并发布脑电模型'},
])
def test_reject_unknown_or_weak_title(kwargs):
    assert title_candidate(article(**kwargs), *ARGS, DAY) is None


def test_wechat_titles_never_displace_news():
    state = State(':memory:')
    rows = [article(), article('非侵入式脑机接口企业完成新一轮融资', URL.replace('234', '235')),
            article('国内首款脑电耳机正式发布并开售', URL.replace('234', '236'))]
    full = Article('其他新闻', 'https://example.org/verified', str(DAY), '媒体', relevance=61)
    picks = fill_title_leads([full], rows, *ARGS, state, DAY)
    assert len(picks) == 3 and full in picks
    assert fill_title_leads([full], rows, dict(CFG, max_items=1), *ARGS[1:], state, DAY) == [full]
    same = Article(rows[0].title, 'https://example.org/same', str(DAY), '媒体', relevance=89)
    assert fill_title_leads([same], rows[:1], *ARGS, state, DAY) == [same]
    state.close()


def test_live_pipeline_only_outputs_title_on_unreadable_page(tmp_path, monkeypatch):
    import json
    from brainsong import pipeline
    from brainsong.provider import OfficialGLM
    cfg = dict(CFG, section_refill={'enabled': False}, competitors={})
    monkeypatch.setattr(pipeline, 'load', lambda root: (dict(cfg, routing=None), POLICY, []))
    monkeypatch.setattr(pipeline, 'api_key', lambda: 'fake')
    monkeypatch.setattr(pipeline, 'queries', lambda *a: [('核心', '脑电大模型')])
    monkeypatch.setattr(OfficialGLM, 'search', lambda *a, **kw: [
        dict(title='研究团队正式发布新一代脑电大模型', media='机器之心', link=URL,
             publish_date=str(DAY), content='错误的摘要描述为其他厂商完成一笔十亿元融资。')])
    def failed_read(reader, url):
        raise ValueError('unavailable')
    monkeypatch.setattr(pipeline.Reader, 'get', failed_read)
    monkeypatch.setattr(OfficialGLM, 'post', lambda *a, **kw: pytest.fail('unexpected API request'))
    result = pipeline.run(tmp_path, DAY)
    assert result['items'] == 1 and not result['sent']
    folder = Path(result['report']).parent
    data = json.loads((folder / 'brief.json').read_text(encoding='utf8'))['items'][0]
    assert data['summary_kind'] == 'wechat_title' and not data['content_verified']
    assert '十亿元' not in json.dumps(data, ensure_ascii=False)
    assert json.loads((folder / 'selection.json').read_text(encoding='utf8'))['wechat_title_leads'] == 1
    body = (folder / 'brief.md').read_text(encoding='utf8')
    assert '[学术]' in body and '机器之心 · 2026-12-14' in body
    assert not any(label in body for label in ('公众号线索', '仅据标题', '正文未核验', '搜索标注'))
