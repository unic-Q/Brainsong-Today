"""Last-resort WeChat leads. Never use search prose as an article summary."""
import re
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urlsplit

from .acquisition import CORE, brain_model_context, estimated_relevance
from .competitors import competitor_event, low_signal_title
from .editor import prepare, same_event, select
from .model import Article
from .repeat_guard import possible_prior
from .collect import from_search
from .verification import verify_finalist


def identify_account(item, accounts):
    url = urlsplit(item.url)
    if url.scheme != 'https' or url.netloc != 'mp.weixin.qq.com' or url.path != '/s':
        return ''
    fields = parse_qs(url.query, keep_blank_values=True)
    if any(len(fields.get(k, ())) != 1 for k in ('__biz', 'mid', 'idx', 'sn')):
        return ''
    if (not re.fullmatch('[0-9]+', fields['mid'][0]) or not re.fullmatch('[0-9]+', fields['idx'][0])
            or not re.fullmatch('[0-9a-fA-F]{32}', fields['sn'][0])):
        return ''
    name = accounts.get(fields['__biz'][0], '')
    if item.source.strip() not in {name, '', 'mp.weixin.qq.com', '微信公众平台', '微信公众号', '微信'}:
        return ''
    return name


NOISE = re.compile(
    r'[?？]|传闻|疑似|据传|或将|有望|拟于|将要|即将|前瞻|预计|预告|预测|猜想|辟谣|不实|否认|'
    r'疑将|拟收购|将发布|计划发布|将推出|未发布|尚未|并未|不再|取消|曾经|去年|回顾|复盘|盘点|周报|月报|汇总|合集|榜单|速览|'
    r'招募|招聘|教程|课程|直播|活动报名|解读|科普|投资建议|政策|监管|法规|条例|征求意见|获批|临床|疗效|治疗|治愈|'
    r'融资融券|融资余额|融资买入|融资净|股市|股价|上市公司|\.\.\.|…', re.I)
ACTION = re.compile(
    r'发布|推出|首发|开售|发售|量产|交付|上线|开源|开放下载|公布|签约|达成合作|'
    r'完成.{0,18}融资|获.{0,18}融资|获.{0,10}轮投资|获投|收购|'
    r'\b(?:launches|releases|raises|raised|acquires|unveils|publishes)\b', re.I)


def title_candidate(original, cfg, rules, exclusions, today):
    options = cfg['wechat_title_leads']
    name = identify_account(original, options['accounts'])
    title = original.title.strip()
    if (not name or original.date_evidence != 'search' or not original.published
            or original.content_verified or original.body or original.source_excerpt
            or not 8 <= len(title) < 250 or low_signal_title(title)
            or NOISE.search(title) or not ACTION.search(title)):
        return None
    # Rebuild from a small allowlist. Do not inherit scores, prose, tags, model
    # inferences, display headlines, or links from merged search results.
    lead = Article(title, original.url, original.published, name, date_evidence='search',
                   summary_kind='wechat_title', source_kind='unknown',
                   source_authority=40, source_recognition=40)
    if not prepare(lead, rules, exclusions) or not lead.accepted or lead.exploration:
        return None
    if lead.category == '政策' or not lead.in_window(today, {lead.category: 3}, True):
        return None
    lead.competitor_event = competitor_event(lead, cfg)
    if not (CORE.search(title) or brain_model_context(title) or lead.competitor_event):
        return None
    lead.relevance = estimated_relevance(lead, cfg)
    if lead.relevance < options['min_priority']:
        return None
    return lead


def fill_title_leads(picks, unreadable, cfg, rules, exclusions, state, today,
                     provider=None, reader=None):
    options = cfg.get('wechat_title_leads', {})
    if not options.get('enabled') or len(picks) >= cfg['max_items'] or not options['max_items']:
        return picks
    history = state.recent_sent_events(today, cfg.get('cross_day_dedup_days', 60))
    candidates = []
    for item in unreadable:
        lead = title_candidate(item, cfg, rules, exclusions, today)
        if not lead or state.sent(lead) or state.deleted(lead):
            continue
        # A possible reprint is not worth a paid comparison for a title-only lead.
        if possible_prior(lead, history + picks) or any(same_event(lead, a) for a in picks):
            continue
        candidates.append(lead)
    candidates.sort(key=lambda a: (a.relevance, a.published, a.identity), reverse=True)
    unique = []
    for lead in candidates:
        if possible_prior(lead, unique) or any(same_event(lead, other) for other in unique):
            continue
        unique.append(lead)
    # One bounded search per title; only a readable report about the same event
    # can replace the title-only fallback.
    if provider is not None and reader is not None:
        for lead in unique[:options['max_items']]:
            try:
                rows = provider.search(lead.title[:65], recency='oneWeek')
                reports = from_search(rows, lead.category)
                reports.sort(key=lambda a: SequenceMatcher(None, a.title, lead.title).ratio(), reverse=True)
                for report in reports[:2]:
                    if report.url == lead.url or SequenceMatcher(None, report.title, lead.title).ratio() < .72:
                        continue
                    if not verify_finalist(report, reader, provider, state, today,
                                           aliases=cfg.get('verification_aliases')):
                        continue
                    if not report.in_window(today, cfg['windows'], True):
                        continue
                    if not prepare(report, rules, exclusions) or not report.accepted:
                        continue
                    report.relevance = estimated_relevance(report, cfg)
                    if report.relevance < options['min_priority']:
                        continue
                    report.capture_source()
                    lead.title, lead.url, lead.source = report.title, report.url, report.source
                    lead.summary, lead.source_summary = report.summary, report.source_summary
                    lead.body, lead.event_date, lead.published = report.body, report.event_date, report.published
                    lead.date_evidence, lead.content_verified = report.date_evidence, True
                    lead.summary_kind, lead.sources = report.summary_kind, report.sources
                    lead.tags, lead.category, lead.subject = report.tags, report.category, report.subject
                    break
            except Exception:
                continue
    cap = min(cfg['max_items'], len(picks) + options['max_items'])
    chosen = select(unique, state, today, dict(cfg, max_items=cap), reserved=picks)
    return picks + [a for a in chosen if a.summary_kind == 'wechat_title']
