"""Bounded supplemental discovery for missing sections of a short daily report."""
from collections import Counter
from urllib.parse import urlsplit

from .search_log import candidate, web_search
from .collect import collect_source, from_search
from .competitors import low_signal_title
from .editor import same_event
from .model import verified_arxiv_date, title_key

CATEGORIES = ('行业', '资本', '政策', '学术')


class SelectionAudit:
    """Keep counts under a stable category, even when the full page changes it."""
    def __init__(self):
        self.counts = {category: Counter() for category in CATEGORIES}
        self.original = {}
        self.unreadable = []
        self.reviewed = set()
        self.expired = set()

    def count(self, item, reason):
        candidate(item, reason)
        if reason == 'analysed':
            self.reviewed.add(item.identity)
        elif reason == 'old_event':
            self.expired.add(item.identity)
        category = self.original.setdefault(id(item), item.category)
        self.counts.setdefault(category, Counter())[reason] += 1
        if reason in {'unreadable', 'blocked_before_ai'}:
            self.unreadable.append(item)


def supplement_sources(missing, unreadable, cfg, sources, provider, reader, today, rules):
    """Yield independent candidates, never attach unverified text to a blocked URL."""
    plan = cfg['section_refill']
    trusted = cfg['scoring']['source_domains']
    for category in missing:
        router = getattr(provider, 'router', None)
        if router and category in router.plan['refill']:
            def refill(category=category):
                return from_search(router.refill(category), category)
            yield '分栏补搜:' + category, refill
        failed = [a for a in unreadable if a.category == category] if not router else []
        failed = sorted(failed,
                        key=lambda a: a.relevance or 0, reverse=True)
        for item in failed[:plan['alternate_per_category']]:
            def alternate(item=item):
                rows = from_search(web_search(provider, item.title[:70], recency='oneWeek', topic='替代报道:' + item.category), item.category)
                found = []
                for row in rows:
                    host = urlsplit(row.url).hostname or ''
                    if row.url == item.url or host == 'mp.weixin.qq.com':
                        candidate(row, 'alternate_unavailable')
                        continue
                    if not any(host == d or host.endswith('.' + d) for d in trusted):
                        candidate(row, 'alternate_untrusted')
                        continue
                    if same_event(item, row) or (len(item.subject) >= 3 and item.subject in row.title):
                        found.append(row)
                    else:
                        candidate(row, 'alternate_mismatch')
                return found
            yield '替代报道:' + category, alternate
        if category == '学术':
            spec = next((s for s in sources if s['kind'] == 'arxiv' and s.get('enabled', True)), None)
            if spec:
                def papers(spec=spec):
                    academic = dict(spec, id='arxiv-week', query=plan['academic_query'])
                    return collect_source(academic, reader, today, rules, filter_relevance=False,
                                          lookback_days=7)
                yield 'arxiv-week', papers
        elif not router and category in plan['queries']:
            def news(category=category):
                query, domain = plan['queries'][category]
                return from_search(web_search(provider, query, domain, 'oneWeek', topic='分栏补搜:' + category), category, domain)
            yield '分栏补搜:' + category, news


def new_candidates(rows, existing, state, today, cfg):
    seen = {a.identity for a in existing}
    for a in rows:
        reason = ('duplicate' if a.identity in seen else 'missing_date' if not a.published else
                  'unverified_arxiv' if not verified_arxiv_date(a) else
                  'outside_window' if not a.in_window(today, cfg['windows'], True) else
                  'deleted' if state.deleted(a) else 'already_sent' if state.sent(a) else
                  'low_signal_title' if low_signal_title(a.title) or not title_key(a.title) else
                  'wechat_refill' if urlsplit(a.url).hostname == 'mp.weixin.qq.com' else '')
        if reason:
            candidate(a, reason)
            continue
        seen.add(a.identity)
        yield a


def audit_markdown(audits, picks):
    columns = [('pool', '候选'), ('eligible', '初筛通过'), ('blocked_before_ai', '站点禁止抓取'),
               ('analysed', '参与评分'), ('approved', '评分通过'), ('unreadable', '无可读原文'),
               ('evidence_failed', '核验失败'), ('irrelevant', '无相关事件'),
               ('old_event', '事件过期'), ('already_covered', '历史重复'), ('selected', '阶段入选')]
    lines = ['# 日报筛选记录', '', '最终入选 ' + '，'.join(
        f'{c} {sum(a.category == c for a in picks)} 条' for c in CATEGORIES) + '。',
        f'其中竞品消息 {sum(bool(a.competitor_event) for a in picks)} 条，已计入对应类别。', '']
    leads = sum(a.summary_kind == 'wechat_title' for a in picks)
    if leads:
        lines.extend([f'另有 {leads} 条仅依据标题的公众号线索，已计入最终入选，未计入全文核验通过数。', ''])
    labels = {'major': '重点机构发布及原文追溯', 'daily': '常规筛选', 'weekly': '近七天分栏补搜', 'monthly': '近三十天竞品补搜'}
    for stage, audit in audits.items():
        lines.extend(['## ' + labels[stage], '', '| 类别 | ' + ' | '.join(c for _, c in columns) + ' |',
                      '| --- |' + ' ---: |' * len(columns)])
        for category in CATEGORIES:
            counts = audit.counts[category]
            lines.append('| ' + category + ' | ' + ' | '.join(str(counts[k]) for k, _ in columns) + ' |')
        lines.append('')
    lines.append('过程按初筛类别统计，最终按核验后类别统计。补搜还需与已选新闻去重并检查名额。'
                 '各阶段可能检索到同一条新闻，候选数不能直接相加。详细计数见同目录 selection.json。')
    return '\n'.join(lines) + '\n'
