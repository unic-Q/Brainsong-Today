from datetime import date

import pytest

from brainsong.model import Article
from brainsong.state import State
from brainsong.summary_review import review_summaries, tokens
from brainsong.verification import inspect_event

DAY = date(2026, 12, 29)
SOURCE = '星海科技完成2亿元B轮融资。'
PRODUCT = '星海科技计划明年推出脑电耳机，预计售价3999元。'


def article(summary, body=SOURCE + PRODUCT):
    return Article('星海科技最新动态', 'https://example.org/news', str(DAY), '媒体',
                   summary=summary, summary_kind='ai', body=body, recommendation_score=81)


class Model:
    calls = 0

    def __init__(self, *results):
        self.results = results

    def chat(self, task, payload, **kwargs):
        self.calls += 1
        self.payload = payload
        if not self.results:
            raise TimeoutError()
        return {'items': list(self.results)}


def check(items, model):
    state = State(':memory:')
    before = [(id(x), x.url, x.recommendation_score) for x in items]
    review_summaries(items, model, state, DAY)
    assert before == [(id(x), x.url, x.recommendation_score) for x in items]
    state.close()


def test_fact_extraction_has_no_draft_and_only_keeps_verbatim_evidence():
    item = article('模型草稿不应进入独立事实提取。')
    class Extract:
        def chat(self, task, payload, **kwargs):
            assert item.summary not in str(payload)
            return dict(relevant=True, single_event=True,
                        facts={'金额币种': SOURCE, '融资轮次':'A轮', '产品型号':None})
    inspect_event(item, Extract())
    assert item.fact_quotes == {'金额币种': SOURCE}


def test_omissions_equivalences_and_missing_table_fields():
    first = article('星海科技完成20000万元融资。')
    first.fact_quotes = {'进展状态': PRODUCT}
    second = article('星海科技计划明年推出脑电耳机。')
    model = Model(dict(id='1', status='ok', quotes=[SOURCE]),
                  dict(id='2', status='ok', quotes=[PRODUCT]))
    state = State(':memory:')
    for _ in range(2):
        review_summaries([first, second], model, state, DAY)
    assert model.calls == 1
    assert first.summary_check == second.summary_check == 'passed'
    assert len(model.payload['items']) == 2
    assert first.summary == '星海科技完成20000万元融资。'
    state.close()


@pytest.mark.parametrize('wrong', ['3亿元','2亿美元','A轮','Pre-B轮','5000万元'])
def test_wrong_amount_or_round_cannot_be_approved(wrong):
    item = article('星海科技已完成' + wrong + '融资。')
    check([item], Model(dict(id='1',status='ok',quotes=[SOURCE])))
    assert item.summary_kind == 'link_only' and not item.summary


def test_conditional_claims_repaired_using_complete_sentence_only():
    a = article('星海科技已经推出脑电耳机，售价3999元。')
    b = article('星海科技最新估值五十亿元。')
    check([a,b], Model(dict(id=1,status='conflict',replacement=PRODUCT),
                       dict(id=2,status='unsupported',replacement='售价3999元。')))
    assert a.summary == PRODUCT and a.summary_check == 'corrected'
    assert not b.summary


def test_failed_review_retains_only_original_or_link():
    a, b = article('星海科技完成50亿融资。'), article('星海科技已上市。')
    a.source_summary = SOURCE
    b.source_summary = '没有出现在正文中的搜索内容。'
    check([a,b], Model())
    assert a.summary == SOURCE and not b.summary


def test_review_non_generated_summaries_and_reject_fabricated_quotes():
    a, b = article(SOURCE), article(PRODUCT)
    a.summary_kind = 'source'
    model = Model(dict(id=1,status='ok',quotes=[SOURCE]), dict(id=2,status='ok',quotes=['虚构证据']))
    check([a,b], model)
    assert a.summary_check == 'passed'
    assert a.summary == SOURCE and not b.summary


def test_number_normalization():
    assert tokens('2亿元') == tokens('20,000万元')
    assert tokens('13名') != tokens('130名')
    assert tokens('FocusX1') != tokens('FocusX2')

def test_price_qualifier_cannot_be_dropped_even_if_model_approves():
    a = article('星海科技脑电耳机售价3999元。')
    b = article('星海科技脑电耳机预计售价3999元。')
    check([a,b], Model(dict(id=1,status='ok',quotes=[PRODUCT]),
                       dict(id=2,status='ok',quotes=[PRODUCT])))
    assert not a.summary and b.summary_check == 'passed'


def test_other_event_amount_is_not_support_for_current_claim():
    a = article('星海科技完成5亿元B轮融资。', SOURCE+'另一家公司完成5亿元融资。')
    check([a], Model(dict(id='1',status='ok',quotes=[SOURCE])))
    assert not a.summary


def test_duplicate_or_partial_answers_cannot_swap_evidence():
    a, b = article(SOURCE), article(PRODUCT)
    check([a,b], Model(dict(id=1,status='ok',quotes=[SOURCE]),
                       dict(id=1,status='ok',quotes=[PRODUCT])))
    assert not a.summary and not b.summary


def test_directory_and_policy():
    from brainsong.pipeline import directory_page, directory_articles
    from brainsong.editor import display_summary
    item = article('')
    item.title = '政策文件_首都之窗_北京市人民政府门户网站'
    item.url = 'https://example.org/index.html'
    assert directory_page(item)
    class Reader:
        def get(self, url):
            return '<li><time>2026-12-29</time><a href="/1.html">关于脑机接口创新发展的通知</a></li>'
    assert len(list(directory_articles([item], Reader(), None, False))) == 1
    item.title = '《关于加快推动脑机接口技术和产业创新发展的若干措施》相关问答_首都之窗'
    assert not directory_page(item)
    assert not display_summary('首都之窗门户网站政务信息频道政策服务栏目，内容涵盖地方性法规等。', item.title)


def test_main_event_does_not_inherit_experiment_date():
    background = '2026年11月14日开展脑电实验。'
    launch = '星海科技推出跨地域同步脑电系统。'
    item = article('', background + launch)
    class Events:
        def chat(self, task, payload, **kwargs):
            return dict(single_event=True, relevant=True, event_date='2026-11-14',
                        date_quote=background, events=[
                            dict(role='main', quote=launch, event_date=''),
                            dict(role='background', quote=background, event_date='2026-11-14')])
    assert inspect_event(item, Events())[1] == ''


@pytest.mark.parametrize('draft,expected', [(SOURCE, SOURCE), ('星海科技完成10亿元融资。','')])
def test_site_summary_rewritten_and_rechecked(draft, expected):
    item = article('门户网站政策服务栏目，内容涵盖地方性法规。')
    item.summary_kind = 'formatted'
    class Repair:
        calls = 0
        def chat(self, task, payload, **kwargs):
            self.calls += 1
            return {'items': [dict(id=1, **[
                dict(status='unsupported'), dict(summary=draft),
                dict(status='ok', quotes=[SOURCE])][self.calls-1])]}
    model = Repair()
    check([item], model)
    assert model.calls == 3 and item.summary == expected


def test_english_participant_count():
    assert tokens('131 participants') == tokens('131名参与者')

    assert tokens('38,314 one-second forecasts') == tokens('38314次预测')


def test_offline_fallback_extracts_verified_fact_sentence():
    item = article('门户网站政策服务栏目，内容涵盖地方性法规。')
    item.fact_quotes = {'进展状态': SOURCE}
    check([item], Model())
    assert item.summary == SOURCE and item.summary_check == 'source'

def test_long_english_quote_must_still_match_source():
    text = 'The study of sleep EEG used conditional flow matching for tail prediction. ' * 3
    item = article('该研究使用条件流匹配预测睡眠脑电极端波谷。', text)
    check([item], Model(dict(id='1',status='ok',quotes=[text])))
    assert item.summary_check == 'passed'
