"""Track dated brain technology releases independently of daily and brand quotas."""
from collections import Counter
from copy import deepcopy
from datetime import date
from urllib.parse import urlsplit
import re

from .acquisition import CORE, brain_model_context
from .collect import from_search
from .editor import same_event, select
from .model import ranking_score, title_key
from .repeat_guard import previously_covered
from .search_log import candidate, log, web_search

ACTION = re.compile(r'发布|推出|开源|首发|上市|亮相|放出|新建|开放下载|上线|发售|'
                    r'\b(?:releas|launch|unveil|introduc|announc|open.sourc)\w*', re.I)
NOISE = re.compile(r'日报|早报|周报|汇总|预测|盘点|回顾|传闻|有望|即将|拟发布|将发布|融资|'
                   r'roundup|newsletter|rumou?r|plans to|will launch', re.I)
SIGNAL = re.compile(r'脑信号|脑活动|大脑感知|神经信号|脑感知|通用大脑|读心术|神经解码|brain[- ](?:signal|activity|perception|decoder)|'
                    r'\b(?:fMRI|fNIRS|MEG|iEEG)\b', re.I)


def validate(plan):
    if not plan.get('enabled'):
        return
    for key, low, high in [('days', 4, 30), ('max_candidates', 1, 12),
                           ('max_alternates', 0, 3), ('min_relevance', 80, 100)]:
        if type(plan.get(key)) is not int or not low <= plan[key] <= high:
            raise ValueError('重点发布配置错误 ' + key)
    if not plan.get('leaders') or any(not isinstance(names, list) or not names
            or not all(isinstance(n, str) and n.strip() for n in names)
            for group in plan['leaders'].values() for names in group.values()):
        raise ValueError('重点机构别名错误')
    if len(plan['queries']) > 8 or any(not 1 <= len(q.strip()) <= 70 or not isinstance(d, str)
                                       for q, d in plan['queries']):
        raise ValueError('重点检索词配置错误')


def is_signal(text):
    return CORE.search(text) or brain_model_context(text) or SIGNAL.search(text)


class ReleaseWatch:
    def __init__(self, cfg, today):
        self.plan = cfg['major_releases']
        self.today = today
        self.days = self.plan['days']
        self.rows = {}
        self.domains = {org: list(hosts) for org, hosts in self.plan['domains'].items()}
        for org, host in cfg.get('competitor_domains', {}).items():
            self.domains.setdefault(org, []).append(host)
        self.stats = {region: Counter() for region in self.plan['leaders']}
        self.lags = {region: [] for region in self.stats}
        self.patterns = {}
        for region, group in self.plan['leaders'].items():
            for org, names in group.items():
                self.patterns[org] = (region, re.compile(
                    r'(?<![a-z0-9])(?:' + '|'.join(map(re.escape, names)) + r')(?![a-z0-9])', re.I))

    def classify(self, item, *, verified=False):
        host = urlsplit(item.url).hostname or ''
        title = item.display_title or item.title
        if NOISE.search(title):
            return None
        excerpt = item.source_summary or item.summary
        repo = item.date_evidence == 'repository_created'
        if verified:
            # Do not let a search headline validate an unrelated page or sidebar.
            text = (item.body if repo else (excerpt or item.body))[:1200]
        else:
            text = title + ' ' + excerpt[:300]
            if not repo and not is_signal(title):
                return None
        if not is_signal(text) or not ACTION.search(text):
            return None
        for org, (region, pattern) in self.patterns.items():
            official = (item.date_evidence == 'repository_created' and item.source == org) or any(
                host == d or host.endswith('.' + d) for d in self.domains.get(org, []))
            if official or (pattern.search(text) and (verified or pattern.search(title) or
                                                      ACTION.search(excerpt[:200]))):
                return org, region, official
        return None

    def observe(self, items, via):
        """Keep copies before daily processing mutates dates, summaries and scores."""
        for item in items:
            if item.identity in self.rows or not item.url or not item.published:
                continue
            if not item.in_window(self.today, {item.category: self.days}, True):
                continue
            match = self.classify(item)
            if not match:
                continue
            org, region, official = match
            self.stats[region]['hits'] += 1
            if official:
                self.stats[region]['official_hits'] += 1
            self.rows[item.identity] = (deepcopy(item), org, region, official)
            candidate(item, 'major_discovery', organization=org, region=region, official=official, via=via)

    def search(self, provider, state, reader, daily, stats, report):
        queries = list(self.plan['queries'])
        alternatives = set()
        for item in sorted(daily.unreadable, key=lambda x: -(x.relevance or 0)):
            if len(alternatives) >= self.plan['max_alternates']:
                break
            if (item.relevance or 0) < self.plan['min_relevance']:
                break
            text = item.title + ' ' + (item.source_summary or item.summary)[:600]
            if not is_signal(text):
                continue
            for org, (_, pattern) in self.patterns.items():
                if pattern.search(text):
                    domain = next(iter(self.domains.get(org, [])), '')
                    if not domain:
                        continue
                    # Prefer the actual model name over a generic index title.
                    model = re.search(r'Universal Brain Model|Brain Perception Decoder|'
                                      r'[A-Za-z0-9-]+ (?:brain|EEG) foundation model', text, re.I)
                    name = model[0] if model else item.title
                    alternatives.add((f'{org} {name}'[:70], domain))
                    break
        for query, domain in queries + sorted(alternatives):
            if getattr(provider, 'search_overdue', False):
                log('search_skipped', topic='重点发布', reason='billing')
                break
            label = '重点原文追溯' if (query, domain) in alternatives else '重点发布'
            try:
                raw = web_search(provider, query, domain, 'oneMonth', topic=label)
                found = from_search(raw, '行业', domain)
                self.observe(found, label)
                stats.append(report(label, found, reader))
            except Exception as exc:
                state.error(self.today, label, exc)
                stats.append({'id': label, 'status': 'failed', 'error_type': type(exc).__name__})

    def candidates(self, daily, state, picks):
        pending = []
        for item, org, region, official in self.rows.values():
            if state.sent(item) or state.deleted(item) or any(same_event(item, a) for a in picks):
                candidate(item, 'major_duplicate')
                continue
            if item.identity in daily.reviewed and item.identity not in daily.expired:
                continue
            pending.append((not official, not bool(ACTION.search(item.title)),
                            not bool(brain_model_context(item.title)), item))
        pending.sort(key=lambda row: row[-1].published, reverse=True)
        pending.sort(key=lambda row: row[:-1])
        # Reprints share one review slot. Keep the other link for a failed read.
        unique = {}
        for *_, item in pending:
            key = title_key(item.title)
            if key in unique:
                unique[key].sources.extend(item.sources)
                candidate(item, 'major_reprint', into=unique[key].identity)
            elif len(unique) < self.plan['max_candidates']:
                unique[key] = item
            else:
                candidate(item, 'major_budget_deferred')
        return list(unique.values())

    def report(self, picks):
        lines = ['## 重点发布监测', '', '按机构归属统计，命中按链接去重，包含转载。核验通过后仍需查重和排序。', '',
                 '| 机构 | 命中 | 官方来源 | 官方占比 | 专项核验通过 | 入选（含常规） | 事件至入选平均天数 |',
                 '| --- | ---: | ---: | ---: | ---: | ---: | ---: |']
        for item in picks:
            if not item.content_verified:
                continue
            match = self.classify(item, verified=True)
            if match:
                region = match[1]
                self.stats[region]['selected'] += 1
                if item.event_date:
                    self.lags[region].append((self.today - date.fromisoformat(item.event_date[:10])).days)
        for region, counts in self.stats.items():
            counts['official_share_pct'] = round(100 * counts['official_hits'] / counts['hits'], 1) if counts['hits'] else None
            ages = self.lags[region]
            counts['mean_report_age_days'] = round(sum(ages) / len(ages), 1) if ages else None
            share = f"{counts['official_share_pct']}%" if counts['hits'] else '—'
            age = counts['mean_report_age_days'] if ages else '—'
            lines.append(f"| {region} | {counts['hits']} | {counts['official_hits']} | {share} | "
                         f"{counts['verified']} | {counts['selected']} | {age} |")
        return '\n'.join(lines) + '\n'

    def qualifies(self, item):
        if not item.content_verified or not item.event_date or (item.relevance or 0) < self.plan['min_relevance']:
            return False
        if not item.in_window(self.today, {item.category: self.days}, True):
            return False
        match = self.classify(item, verified=True)
        if not match:
            return False
        org, region, official = match
        if not item.subject:
            item.subject = org
        if org not in item.companies:
            item.companies.append(org)
        self.stats[region]['verified'] += 1
        candidate(item, 'major_verified', organization=org, region=region, official=official,
                  event_age_days=(self.today - date.fromisoformat(item.event_date[:10])).days)
        return True


def include_release(picks, extra, cfg, state, provider, today, lookback):
    """At most one replacement. Keep diversity limits, verified dates and sent-history guards."""
    score = lambda a: ranking_score(a, today, cfg['scoring'])
    for item in sorted(extra, key=score, reverse=True):
        if any(same_event(a, item) for a in picks) or (picks and previously_covered(
                item, picks, provider, state, today)):
            candidate(item, 'major_duplicate')
            continue
        options = [None] if len(picks) < cfg['max_items'] else sorted(picks, key=score)
        for old in options:
            if old and score(old) >= score(item):
                break
            kept = [a for a in picks if a is not old]
            chosen = select([item], state, today, cfg, reserved=kept)
            if len(chosen) > len(kept):
                item.major_backfill = not item.in_window(today, {item.category: lookback}, True)
                candidate(item, 'major_included', replaced=old.identity if old else '')
                return chosen
        candidate(item, 'major_quota_or_score')
    return picks
