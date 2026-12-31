from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import fields
from datetime import date, timedelta
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from repo_courier.pushers.feishu import FeishuPusher
from repo_courier.matching import match_rule
from . import major, routing, yield_stats
from .collect import REPOSITORY_KINDS, Reader, bing_news, collect_source, collect_wechat, from_search, metadata
from .editor import same_event, compact_title, display_summary, usable_summary, merge, merge_event_reports, prepare, relevance_filter, render, select, summarize
from .model import Article, digest, ranking_score, shortlist_score, freshness_factor, source_factor, source_key, star_text, verified_arxiv_date
from .provider import OfficialGLM
from .product_pages import detect_product_launches, enrich_product_pages
from .secrets import api_key, KeyConfigurationError
from .state import State
from .progress import Progress
from .search_log import candidate, log, session, web_search
from .acquisition import (business_context, business_signal_tier,
                          source_priority, date_priority, estimated_relevance)
from .authority import attach as attach_source_authority
from .verification import verify_finalist
from .summary_review import review_summaries
from .competitors import brand_queries, competitor_event, competitor_queries, low_signal_title
from .recovery import CATEGORIES, SelectionAudit, supplement_sources, new_candidates, audit_markdown
from .repeat_guard import previously_covered
from .wechat_leads import fill_title_leads, title_candidate


def load(root):
    root = Path(root)
    cfg = yaml.safe_load((root / "config/brainsong.yaml").read_text(encoding="utf-8"))
    rules = yaml.safe_load((root / "config/keywords.yaml").read_text(encoding="utf-8"))
    sources = yaml.safe_load((root / "config/sources.yaml").read_text(encoding="utf-8"))
    routes = root / 'config/search.yaml'
    if not routes.exists() and any('tier' in s for s in sources):
        raise ValueError('缺少定向检索配置 config/search.yaml')
    if routes.exists():
        plan = yaml.safe_load(routes.read_text(encoding='utf-8'))
        routing.load_plan(plan, sources)
        if plan['engine'] == 'doubao_custom' and not plan.get('enabled', True):
            raise ValueError('豆包 Custom 需要开启信源白名单')
        if plan.get('enabled', True):
            cfg['routing'] = plan
            cfg.update(public_news_search_enabled=False, bing_news_fallback_enabled=False, wechat_enabled=False)
    wechat_path = root / 'config/wechat.yaml'
    if wechat_path.is_file():
        options = (yaml.safe_load(wechat_path.read_text(encoding='utf-8')) or {}).get('title_leads', {})
        if options.get('enabled'):
            if (type(options.get('max_items')) is not int or not 0 <= options['max_items'] <= 2
                    or type(options.get('min_priority')) is not int or not 80 <= options['min_priority'] <= 100
                    or not isinstance(options.get('accounts'), dict)
                    or not all(isinstance(k, str) and k and isinstance(v, str) and v.strip()
                               for k, v in options['accounts'].items())):
                raise ValueError('公众号标题线索配置错误')
            cfg['wechat_title_leads'] = options
    aliases = cfg['scoring']['company_aliases']
    for company, names in cfg.get('competitors', {}).items():
        aliases[company] = list(dict.fromkeys(aliases.get(company, []) + names))
    for domain in cfg.get('competitor_domains', {}).values():
        cfg['scoring']['source_domains'].setdefault(domain, cfg['scoring']['source_reputation']['original'])
    profiles = cfg.get('operation_profiles', {})
    preset = profiles.get('presets', {}).get(profiles.get('active'))
    if (not isinstance(preset, dict) or type(preset.get('lookback_days')) is not int
            or not 1 <= preset['lookback_days'] <= 30
            or type(preset.get('delivery_interval_days')) is not int
            or not 1 <= preset['delivery_interval_days'] <= 30
            or preset.get('search_recency') not in {'oneDay', 'oneWeek', 'oneMonth'}
            or type(preset.get('strict_event_freshness')) is not bool
            or type(preset.get('reject_aggregate_pages')) is not bool):
        raise ValueError('运行预设格式错误')
    cfg.update(preset)
    cfg['windows'] = dict.fromkeys(('行业', '资本', '学术', '政策'), preset['lookback_days'])
    for example in cfg.get('relevance_examples', []):
        if not isinstance(example.get('text'), str) or type(example.get('score')) is not int or not 0 <= example['score'] <= 100:
            raise ValueError('相关性评分示例格式错误')
    for hint in cfg.get('acquisition', {}).get('priority_hints', []):
        if type(hint.get('score')) is not int or not 0 <= hint['score'] <= 100 or not hint.get('all'):
            raise ValueError('采集优先级规则错误')
        for pattern in hint['all']:
            re.compile(pattern)
    major.validate(cfg.get('major_releases', {}))
    extra = cfg.get('brain_model_queries', [])
    if not isinstance(extra, list) or any(not isinstance(q, str) or not 1 <= len(q.strip()) <= 70 for q in extra):
        raise ValueError('脑模型检索词应为 1 到 70 个字符')
    for rule in rules["rules"]:
        if not 1 <= rule["weight"] <= 100 or not rule["groups"] or not all(
                isinstance(g, list) and g and all(isinstance(w, str) and w.strip() for w in g) for g in rule["groups"]):
            raise ValueError("规则表格式错误")
        if not isinstance(rule.get('query'), str) or not rule['query'].strip():
            raise ValueError('检索词不能为空: ' + rule['id'])
    if not 0 <= cfg["exploration_ratio"] <= .3 or not 1 <= cfg["max_items"] <= 7:
        raise ValueError("推送配置超出范围")
    if type(cfg.get('max_competitor_items', 3)) is not int or not 0 <= cfg.get('max_competitor_items', 3) <= 3:
        raise ValueError('竞品条数必须为0至3')
    refill = cfg.get('section_refill', {})
    if refill.get('enabled'):
        if (type(refill.get('alternate_per_category')) is not int
                or refill['alternate_per_category'] not in (0, 1)
                or type(refill.get('max_candidates')) is not int
                or not 1 <= refill['max_candidates'] <= 24
                or not refill.get('academic_query')):
            raise ValueError('分栏补搜配置错误')
        for category, entry in refill.get('queries', {}).items():
            if (category not in {'资本', '行业', '政策'} or not isinstance(entry, list)
                    or len(entry) != 2 or not all(isinstance(x, str) for x in entry)
                    or not 1 <= len(entry[0].strip()) <= 70):
                raise ValueError('分栏补搜词配置错误')
    search_plan = cfg.get('search_plan', {})
    if search_plan != {'fixed_per_topic': 4, 'rotating_per_topic': 1}:
        raise ValueError('每个检索方向必须配置4个固定词和1个轮换词')
    if type(cfg.get("max_academic_items", 3)) is not int or not 0 <= cfg.get("max_academic_items", 3) <= 3:
        raise ValueError("学术条数必须为0至3")
    for key, maximum in [('max_category_items', 3), ('max_company_items', 2)]:
        value = cfg.get(key, maximum)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError('配额配置超出范围: ' + key)
    if type(cfg.get('cross_day_dedup_days')) is not int or not 7 <= cfg['cross_day_dedup_days'] <= 180:
        raise ValueError('跨天去重窗口必须为7至180天')
    replacements = cfg.get('max_replacement_candidates_per_category', 1)
    if type(replacements) is not int or not 0 <= replacements <= 2:
        raise ValueError('每类替换分析名额必须为0至2')
    margin = cfg.get('replacement_margin', 1.25)
    if not isinstance(margin, (int, float)) or not 1 < margin <= 2:
        raise ValueError('替换候选优势系数必须大于1且不超过2')
    if cfg.get('shortlist_items', 12) != 12:
        raise ValueError('当前两轮方案入围池必须为12条')
    minimum = cfg.get('minimum_recommendation_score', 45)
    if not isinstance(minimum, (int, float)) or not 0 <= minimum <= 100:
        raise ValueError('最低推荐分必须为0至100')
    if cfg.get('policy_scope') != 'china':
        raise ValueError('政策范围必须限定为中国国内')
    for topic in cfg['search_topics']:
        if topic == '学术':
            continue  # Academic entries come from arXiv Atom version dates.
        if sum(topic in rule.get('topics', []) and rule.get('search_enabled', True)
               for rule in rules['rules']) < 5:
            raise ValueError('检索方向不足5个可用词: ' + topic)
    site_limit = cfg.get('site_search_limit', 4)
    search_sources = [source for source in sources if source.get('enabled', True) and source['kind'] == 'search']
    if type(site_limit) is not int or site_limit < 1 or any(
            type(source.get('search_rotation_group')) is not int
            or source['search_rotation_group'] not in (0, 1) for source in search_sources):
        raise ValueError('定向搜索信源须分入轮换组0或1')
    if any(sum(source['search_rotation_group'] == group for source in search_sources) > site_limit
           for group in (0, 1)):
        raise ValueError('单个定向搜索轮换组超过每日站点上限')
    scoring = cfg.get('scoring', {})
    category_weights = scoring.get('category_weights', {})
    if set(category_weights) != {'行业', '资本', '政策', '学术'} or any(
            type(value) not in (int, float) or not 1 <= value <= 1.5
            for value in category_weights.values()):
        raise ValueError('分类业务权重必须完整，且为1到1.5')
    academic_factor = scoring.get('academic_eeg_without_emotion_factor', 1.0)
    if type(academic_factor) not in (int, float) or not .9 <= academic_factor <= 1.0:
        raise ValueError('非情绪识别脑电论文系数必须在0.9到1之间')
    weights = scoring.get('source_weights', {'authority': .7, 'recognition': .3})
    if set(weights) != {'authority', 'recognition'} or any(not isinstance(v, (int, float)) or not 0 <= v <= 1 for v in weights.values()) or abs(sum(weights.values())-1) > .000001:
        raise ValueError('来源权重必须非负且合计1')
    for values in list(scoring.get('source_domains', {}).values()) + list(scoring.get('source_reputation', {}).values()):
        if not isinstance(values, list) or len(values) != 2 or any(not isinstance(v,(int,float)) or not 0 <= v <= 100 for v in values):
            raise ValueError('来源权威性/知名度须为0到100')
    return cfg, rules, sources


def queries(rules, cfg, today):
    # Four highest-weight anchors per searchable direction, plus one daily rotation.
    # The academic direction is collected through verified arXiv Atom records.
    result = []
    fixed_count = cfg['search_plan']['fixed_per_topic']
    for topic, intent in cfg["search_topics"].items():
        if topic == '学术':
            continue
        rows = sorted([r for r in rules if topic in r.get("topics", []) and r.get('search_enabled', True)],
                      key=lambda r: -r["weight"])
        if len(rows) < fixed_count + 1:
            raise ValueError('检索方向不足5个可用词: ' + topic)
        rotating = rows[fixed_count:]
        regular = [r for r in rotating if not r.get('exploration')]
        exploratory = [r for r in rotating if r.get('exploration')]
        if exploratory and cfg['exploration_ratio'] > 0 and today.toordinal() % 10 == 0:
            chosen = exploratory[(today.toordinal() // 10) % len(exploratory)]
        else:
            pool = regular or exploratory
            chosen = pool[today.toordinal() % len(pool)]
        for rule in rows[:fixed_count] + [chosen]:
            # Search the editable query, including its synonym alternatives.
            # The matching groups are for article scoring, not query generation.
            words = rule['query'].strip()
            if len(rule['groups']) == 1 and topic in {'企业', '眼镜可穿戴'}:
                words += ' ' + intent.split()[0]
            if topic == '政策':
                words += ' 中国'
            if len(words) > 70:
                raise ValueError('联网搜索词超过70字符: ' + rule['id'])
            result.append((topic, words))
    return result


def planned_queries(rules, cfg, today):
    yield from queries(rules, cfg, today)
    for query in cfg.get('brain_model_queries', []):
        yield '核心', query.strip()
    for query in cfg.get('overseas_giant_queries', []):
        yield '核心', query.strip()


def site_search_ids(sources, today):
    """With eight configured sites, the two four-site groups alternate daily."""
    group = today.toordinal() % 2
    return {source['id'] for source in sources
            if source.get('enabled', True) and source['kind'] == 'search'
            and source['search_rotation_group'] == group}


def search_site(provider, source, cfg, today):
    """Search one scheduled domain, widening only when no dated hit survives."""
    domain = urlsplit(source['url']).hostname
    recencies = (('oneDay', 'oneWeek') if cfg.get('strict_event_freshness')
                 else (cfg['search_recency'],))
    found, collected, errors = [], [], []
    for recency in recencies:
        if getattr(provider, 'search_overdue', False):
            break
        try:
            rows = web_search(provider, source.get('query', '脑机接口 脑电 耳机 教育'), domain,
                              recency=recency, topic=source.get('id', domain))
            batch = from_search(rows, source.get('category', '行业'), domain)
            found.extend(batch)
            collected.extend(fresh_collection(batch, cfg, today))
        except Exception as exc:
            errors.append((recency, exc))
        if any(item.published for item in collected):
            break
    return found, collected, errors


def competitor_matches(items, topic, cfg, state):
    result = []
    for item in items:
        if not competitor_event(item, cfg).startswith(topic + '·'):
            candidate(item, 'competitor_mismatch', topic=topic)
        elif state is not None and state.sent(item):
            candidate(item, 'already_sent', topic=topic)
        else:
            result.append(item)
    return result


def search_direction(provider, topic, direction_queries, cfg, today, cache=None, *, state=None):
    """Search one day first; widen at most two queries if dated hits are scarce."""
    cache = cache if cache is not None else {}
    batches, errors, dated_hits = [], [], set()
    category = {'政策': '政策', '资本': '资本'}.get(topic, '行业')
    def fetch(query, recency):
        domain = ''
        terms = query
        if topic.startswith('竞品·') and query.startswith('site:'):
            site, _, terms = query.partition(' ')
            domain = site[5:].split('/')[0]
            if '/' in site:
                terms = query
        key = (query, recency, domain)
        rows = web_search(provider, terms, domain, recency, topic=topic, cache=cache, cache_key=key)
        found = from_search(rows, category, domain)
        collected = fresh_collection(found, cfg, today)
        if topic.startswith('竞品·'):
            collected = competitor_matches(collected, topic, cfg, state)
        batches.append((query, recency, found, collected))
        dated_hits.update(item.identity for item in collected if item.published)
    primary = 'oneDay' if cfg.get('strict_event_freshness') else cfg['search_recency']
    for query in direction_queries:
        if getattr(provider, 'search_overdue', False):
            log('search_skipped', topic=topic, reason='billing')
            break
        try:
            fetch(query, primary)
        except Exception as exc:
            errors.append((query, primary, exc))
    if cfg.get('strict_event_freshness') and len(dated_hits) < 2:
        for query in direction_queries[:2]:
            if len(dated_hits) >= 2 or getattr(provider, 'search_overdue', False):
                break
            try:
                fetch(query, 'oneWeek')
            except Exception as exc:
                errors.append((query, 'oneWeek', exc))
    return batches, errors


def active_window(item, cfg, today):
    return item.in_window(today, cfg['windows'], cfg.get('strict_event_freshness', False))


def fresh_collection(items, cfg, today):
    """Discard explicitly old rows before persistence; undated rows still need metadata."""
    result = []
    for item in items:
        if not verified_arxiv_date(item):
            candidate(item, 'unverified_arxiv')
        elif item.published and not active_window(item, cfg, today):
            candidate(item, 'outside_window', days=cfg['windows'].get(item.category))
        else:
            result.append(item)
    return result


def trusted_first_seen(items, source, state, today, lookback_days):
    """Only a newly observed item on a curated HTML list may use discovery time."""
    if (source.get('kind') != 'html' or not source.get('enabled', True)
            or source.get('category') not in {'行业', '资本'}):
        return {}
    eligible = {}
    for item in items:
        if item.published or (item.date_evidence != 'no_date_hint' and not (
                source.get('allow_recent_without_date') and item.date_evidence == 'hint_unparsed')):
            continue
        first_seen = state.first_seen(item)
        if not first_seen and state.ever_seen(item):
            continue
        first_seen = first_seen or today.isoformat()
        try:
            age = (today - date.fromisoformat(first_seen[:10])).days
        except ValueError:
            continue
        if 0 <= age < lookback_days:
            eligible[item.identity] = first_seen
    return eligible


def source_date_report(source_id, items, reader, raw_items=None):
    """Show date coverage before and after the freshness window, per source."""
    raw = next((row for row in reversed(reader.observations)
                if row.get('source') == source_id and row.get('stage') == 'date_parse'), None)
    baseline = raw_items if raw_items is not None else items
    parsed = raw['parsed'] if raw else len(baseline)
    dated = raw['dated'] if raw else sum(bool(item.published) for item in baseline)
    return {'id': source_id, 'status': 'ok', 'parsed': parsed,
            'dated_at_listing': dated,
            'date_rate_pct': round(100 * dated / parsed, 1) if parsed else None,
            'hint_unparsed': raw['hint_unparsed'] if raw else sum(
                item.date_evidence == 'hint_unparsed' for item in baseline),
            'no_date_hint': raw['no_date_hint'] if raw else sum(
                item.date_evidence == 'no_date_hint' for item in baseline),
            'returned': len(items), 'dated': sum(bool(item.published) for item in items)}


def source_failure_report(source_id, status, error=None):
    return {'id': source_id, 'status': status, 'error_type': type(error).__name__ if error else '',
            'parsed': 0, 'dated_at_listing': 0, 'date_rate_pct': None,
            'hint_unparsed': 0, 'no_date_hint': 0, 'returned': 0, 'dated': 0}


def aggregate_page(item):
    text = item.title + ' ' + item.source
    return bool(re.search(
        r'weekly|week in review|roundup|digest|newsletter|周报|周刊|一周(?:要闻|回顾)|合集|资讯汇总',
        text, re.I))


def finish_item(item, cfg, state, provider, reader, today, *, offline, no_ai):
    if item.summary_kind == "link_only":
        return True
    if (not offline and not getattr(provider, 'search_overdue', False)
            and not item.content_verified
            and not usable_summary(item.summary, item.title) and len(item.body) < cfg['short_body_chars']):
        try:
            extras = from_search(web_search(provider, item.title[:70], topic='同题补搜'))
            compatible = [a for a in merge([item] + extras) if a.url == item.url]
            if compatible:
                item.summary, item.body, item.sources = compatible[0].summary, compatible[0].body, compatible[0].sources
            if not usable_summary(item.summary, item.title):
                for source in item.sources[1:3]:
                    other = Article(item.title, source['url'], item.published, source['name'])
                    metadata(other, reader.get(source['url']))
                    item.summary = item.summary or other.summary
                    item.body = max([item.body, other.body], key=len)
        except Exception as exc:
            state.error(today, '短文补搜', exc)
    if offline or no_ai:
        from .editor import short_text
        item.summary = short_text(item.summary or item.body)
    else:
        summarize(item, provider, state, today)
    if offline or no_ai or display_summary(item.summary, item.title):
        if not offline and not no_ai:
            compact_title(item, provider, state, today)
        return True
    return False


def title_rule_hits(item):
    """Headline-level keyword strength of an item's matched rules.

    Daily digests, stock roundups and spam pages match high-weight rules only
    through incidental summary/body mentions, while genuine domain news carries
    the topic in its title (2026-12-17: "汤不热网站" beat the Meta brain-model
    scoop on freshness despite an empty headline).
    """
    return sum(1 for rule in item.matches if match_rule(item.title, rule["groups"]))


def directory_page(item):
    heading = re.split(r'[_|｜]', item.title.strip(), 1)[0].strip()
    if re.fullmatch(r'(?:政策服务|政策文件|我要找政策|市级部门文件|政策解读|搜索结果|新闻中心|新闻列表|首页|.{2,24}人民政府门户网站)', heading):
        return True
    path = urlsplit(item.url).path
    return bool(re.fullmatch(r'/(?:so|search)(?:/.*)?', path, re.I)
                and re.search(r'搜索结果|检索结果|站内搜索', item.title))


def directory_articles(items, reader, router, offline):
    """Use only the existing reader and same-host dated article links, never recurse."""
    from .collect import parse_listing
    seen = set()
    for item in items:
        if router and not router.permits(item.url):
            candidate(item, 'outside_registry')
            continue
        if not directory_page(item):
            yield item
            continue
        candidate(item, 'directory_page')
        if offline or not reader or len(seen) >= 3 or item.url in seen:
            continue
        seen.add(item.url)
        try:
            links = parse_listing(reader.get(item.url), dict(
                id='directory', url=item.url, name=item.source, category=item.category,
                links='a[href]', allow_empty_listing=True))
        except Exception as exc:
            candidate(item, 'directory_unavailable', detail=type(exc).__name__)
            continue
        for link in links:
            if (link.published and urlsplit(link.url).hostname == urlsplit(item.url).hostname
                    and not directory_page(link) and (not router or router.permits(link.url))):
                yield link


def direction_batch(queue, picks, cfg, estimate, size, can_read=True, exploration_due=False,
                    analysis_counts=None, replacement_counts=None, source_counts=None,
                    trusted_undated_ids=None, allow_source_overflow=False):
    """Recent business-relevant evidence first; convenience cannot outrank value."""
    analysis_counts = analysis_counts if analysis_counts is not None else Counter()
    replacement_counts = replacement_counts if replacement_counts is not None else Counter()
    source_counts = source_counts if source_counts is not None else Counter()
    trusted_undated_ids = trusted_undated_ids or set()
    source_limit = max(2, ceil(cfg.get('max_analysis_candidates', 36) * cfg.get('max_source_share', .25)))
    direction_priority = {'政策': 0, '行业': 1, '资本': 2, '学术': 3}
    def needs_read(a):
        return not a.published or (not usable_summary(a.summary, a.title) and not a.body)
    def full(a):
        limit = min(cfg.get('max_category_items', 3), cfg.get('max_academic_items', 3)) if a.category == '学术' else cfg.get('max_category_items', 3)
        return sum(p.category == a.category for p in picks) >= limit
    candidates = []
    for a in queue:
        if needs_read(a) and not can_read:
            continue
        if full(a):
            current = [p for p in picks if p.category == a.category]
            # Only clearly stronger, dated candidates can spend work replacing
            # a full direction; unknown dates cannot claim to be fresher.
            if (replacement_counts[a.category] >= cfg.get('max_replacement_candidates_per_category', 1)
                    or not current or not a.published
                    or estimate(a) <= min(estimate(p) for p in current) * cfg.get('replacement_margin', 1.25)):
                continue
        candidates.append(a)
    result = []
    while candidates and len(result) < size:
        available = [a for a in candidates if not full(a) or
                     replacement_counts[a.category] + sum(full(x) and x.category == a.category for x in result)
                     < cfg.get('max_replacement_candidates_per_category', 1)]
        # This is a paid-analysis quota, never a cut on stored source articles.
        # Once a publisher fills its normal share, only directly relevant
        # brain/EEG evidence can earn an additional analysis slot.
        if not allow_source_overflow:
            available = [a for a in available if
                         source_counts[source_key(a)] + sum(source_key(x) == source_key(a) for x in result) < source_limit
                         or business_signal_tier(a, cfg) >= 3]
        if not available:
            break
        def priority(a):
            evidence_level = 2 if not a.published else 1 if needs_read(a) else 0
            representation = sum(p.category == a.category for p in picks + result)
            recent = date_priority(a) if cfg.get('acquisition', {}).get('recency_first') else 0
            source_over_limit = source_counts[source_key(a)] + sum(
                source_key(x) == source_key(a) for x in result) >= source_limit
            # Analyze plausible candidates in priority order, cycling across
            # directions before allowing one rich source pool to fill the budget.
            return (full(a), source_over_limit, not (a.exploration and exploration_due),
                    estimated_relevance(a, cfg) < 60,
                    analysis_counts[a.category] + sum(x.category == a.category for x in result),
                    direction_priority.get(a.category, 5),
                    -business_signal_tier(a, cfg),
                    -title_rule_hits(a),
                    not (needs_read(a) and a.identity in trusted_undated_ids),
                    -recent,
                    -estimate(a), -source_priority(a, cfg), representation, evidence_level, a.identity)
        chosen = min(available, key=priority)
        candidates.remove(chosen)
        result.append(chosen)
    for item in result:
        analysis_counts[item.category] += 1
        source_counts[source_key(item)] += 1
        if full(item):
            replacement_counts[item.category] += 1
    return result


def process_candidates(items, cfg, rules, exclusions, state, provider, reader, today,
                       progress, *, offline=False, no_ai=False, date_checks=None,
                       recent_undated_ids=None, audit=None):
    """Retain everything; spend enrichment and AI work only on priority batches."""
    audit = audit or SelectionAudit()
    recent_undated_ids = recent_undated_ids or {}
    retained = []
    router = getattr(provider, 'router', None)
    for item in directory_articles(items, reader, router, offline):
        if router:
            item.sources = [s for s in item.sources if router.permits(s.get('url',''))]
        if state.deleted(item):
            candidate(item, 'deleted')
        elif not verified_arxiv_date(item):
            candidate(item, 'unverified_arxiv')
        else:
            retained.append(item)
    pool = merge(retained)
    queue = []
    for item in pool:
        prepared = prepare(item, rules, exclusions)
        audit.count(item, 'pool')
        exclusion = ('excluded' if not prepared else 'already_sent' if state.sent(item)
                     else 'low_signal_title' if low_signal_title(item.title) else '')
        if exclusion:
            candidate(item, exclusion)
            audit.count(item, 'excluded_or_sent')
            continue
        item.competitor_event = competitor_event(item, cfg)
        if not item.competitor_event and not business_context(item, cfg):
            audit.count(item, 'no_context')
            continue
        # Dates already known to be outside the window need no page request.
        if item.published and not active_window(item, cfg, today):
            audit.count(item, 'outside_window')
            continue
        audit.count(item, 'eligible')
        queue.append(item)
    scoring = cfg.get('scoring', {})
    def estimate(item):
        weight = estimated_relevance(item, cfg)
        return weight * (freshness_factor(item, today, scoring) if item.published else 0)
    queue.sort(key=lambda a: (a.exploration, -business_signal_tier(a, cfg), -title_rule_hits(a), -estimate(a),
                             a.category == '学术', a.category != '政策', a.identity))
    counts = state.get('counts', {'total': 0, 'exploration': 0})
    allowance = int((counts['total'] + cfg['max_items']) * cfg['exploration_ratio']) - counts['exploration']
    if allowance > 0:
        # Give the due exploration slot a chance before the early stop. It
        # still requires relevance approval and never becomes a forced filler.
        discovery = next((a for a in queue if a.exploration), None)
        if discovery is not None:
            queue.remove(discovery)
            queue.insert(0, discovery)
    progress('candidate queue', retained=len(pool), eligible=len(queue))
    ai = cfg['ai']['enabled'] and not offline and not no_ai
    history = state.recent_sent_events(today, cfg.get('cross_day_dedup_days', 60)) if ai else []
    accepted, picks, rejected = [], [], set()
    verification_counts = Counter()
    batch_size = min(6, max(1, cfg['ai']['batch_size']))
    cursor = analysed = extra_batches = metadata_reads = 0
    analysis_counts, replacement_counts, source_counts = Counter(), Counter(), Counter()
    remaining = list(queue)
    known_blocked = getattr(reader, 'known_blocked', None)
    leads = cfg.get('wechat_title_leads', {})
    check_titles = (ai and leads.get('enabled') and leads.get('max_items')
                    and not cfg.get('competitors_only') and not cfg.get('allowed_categories'))
    budget = cfg.get('max_analysis_candidates', 36)
    refill_analysis_limit = max(budget, cfg.get('max_refill_analysis_candidates', budget * 2))
    metadata_limit = cfg.get('max_metadata_reads', 12)
    refill_metadata_limit = max(metadata_limit, cfg.get('max_refill_metadata_reads', metadata_limit * 3))
    allow_source_overflow = False
    refill_logged = False
    while remaining:
        if analysed >= budget and len(picks) < cfg['max_items'] and not refill_logged:
            progress('analysis refill', ready=len(picks), deferred=len(remaining))
            refill_logged = True
        if analysed >= budget and len(picks) >= cfg['max_items']:
            break
        if analysed >= refill_analysis_limit:
            progress('refill analysis safety limit', ready=len(picks), deferred=len(remaining))
            break
        qualified = [a for a in accepted if a.identity not in rejected]
        shortlist_full = len(qualified) >= cfg.get('shortlist_items', 12)
        if len(picks) >= cfg['max_items'] and shortlist_full:
            cutoff = sorted((shortlist_score(a, today, scoring) for a in qualified), reverse=True)[cfg.get('shortlist_items', 12) - 1]
            promising = [a for a in remaining if a.published and estimate(a) > cutoff * 1.1]
            if not promising or extra_batches >= cfg.get('max_extra_batches', 1):
                break
            extra_batches += 1
            progress('priority check extra batch', candidates=len(promising))
            available = promising
        else:
            available = remaining
        raw = direction_batch(available, picks, cfg, estimate, min(batch_size, refill_analysis_limit - analysed),
                              can_read=offline or metadata_reads < metadata_limit,
                              exploration_due=allowance > 0 and not any(a.exploration for a in picks),
                              analysis_counts=analysis_counts, replacement_counts=replacement_counts,
                              source_counts=source_counts,
                              trusted_undated_ids=set(recent_undated_ids),
                              allow_source_overflow=allow_source_overflow)
        if not raw:
            if len(picks) < cfg['max_items'] and not allow_source_overflow:
                allow_source_overflow = True
                progress('refill source share relaxed', ready=len(picks), deferred=len(remaining))
                continue
            if len(picks) < cfg['max_items'] and metadata_limit < refill_metadata_limit:
                metadata_limit = refill_metadata_limit
                progress('refill metadata budget expanded', limit=metadata_limit, deferred=len(remaining))
                continue
            progress('no eligible refill within evidence and quota limits', ready=len(picks))
            break
        chosen_ids = {a.identity for a in raw}
        remaining = [a for a in remaining if a.identity not in chosen_ids]
        cursor += len(raw)
        progress('batch start', inspected=cursor, analysed=analysed, total=len(queue), ready=len(picks))
        batch = []
        blocked = set()
        for offset, item in enumerate(raw, 1):
            if (ai and ('mp.weixin.qq.com' in item.url or not usable_summary(item.source_summary or item.summary, item.title)) and known_blocked and not item.body and not item.content_verified
                    and item.date_evidence != 'arxiv_version' and known_blocked(item.url)
                    and all(known_blocked(s['url']) for s in item.sources if s.get('url'))):
                audit.count(item, 'blocked_before_ai')
                blocked.add(item.identity)
                continue
            # Read eligible WeChat pages before grading their search snippets.
            # A failed single-source read can then use the original headline alone.
            check_page = (check_titles and metadata_reads < metadata_limit
                          and item.url.startswith('https://mp.weixin.qq.com/s?')
                          and len(item.sources) == 1 and title_candidate(item, cfg, rules, exclusions, today))
            if not offline and (check_page or (not item.published) or
                                (item.published and not usable_summary(item.summary, item.title) and not item.body)):
                if metadata_reads >= metadata_limit:
                    progress('article deferred metadata budget')
                    continue
                metadata_reads += 1
                progress('article read', article=cursor-len(raw)+offset)
                version_date = item.published if item.date_evidence == 'arxiv_version' else ''
                try:
                    metadata(item, reader.get(item.url))
                    if version_date:
                        item.published = version_date
                        item.date_evidence = 'arxiv_version'
                    if router:
                        router.reads[item.identity] = bool(item.body)
                    candidate(item, 'detail_checked')
                    if date_checks is not None:
                        date_checks.append({'source': item.source, 'status': item.date_evidence,
                                            'dated': bool(item.published)})
                except Exception as exc:
                    if router:
                        router.reads[item.identity] = False
                    state.error(today, '文章读取:' + item.url, exc)
                    candidate(item, 'read_failed', error=type(exc).__name__,
                              http=getattr(getattr(exc, 'response', None), 'status_code', None))
                    if date_checks is not None:
                        date_checks.append({'source': item.source, 'status': 'read_failed', 'dated': False})
                    if check_page:
                        audit.count(item, 'unreadable')
                        blocked.add(item.identity)
                        continue
                finally:
                    if version_date:
                        item.published = version_date
                        item.date_evidence = 'arxiv_version'
            if not item.published and item.identity in recent_undated_ids:
                first = state.first_seen(item) or recent_undated_ids[item.identity]
                try:
                    age = (today - date.fromisoformat(first[:10])).days
                except ValueError:
                    age = -1
                if 0 <= age < cfg['lookback_days']:
                    item.first_reported = item.published = first
                    item.date_evidence = 'recent_first_seen'
                    candidate(item, 'first_seen_fallback', observed=first)
            item.competitor_event = competitor_event(item, cfg)
            # In strict mode, a page whose newly discovered date is already
            # outside the window must not refresh the candidate store.
            if not offline and (not item.published or active_window(item, cfg, today)):
                state.retain_candidates([item], today)
            if not item.published:
                state.error(today, '文章日期:' + item.url, 'missing_date')
                continue
            if (prepare(item, rules, exclusions) and business_context(item, cfg)
                    and active_window(item, cfg, today)):
                batch.append(item)
        # Missing/expired dates were inspected but never reached paid
        # relevance analysis, so they must not consume a publisher's AI share.
        analysable_ids = {item.identity for item in batch}
        for item in raw:
            if item.identity not in analysable_ids:
                if item.identity not in blocked:
                    audit.count(item, 'metadata_or_date_failed')
                source_counts[source_key(item)] -= 1
        analysed += len(batch)
        approved = relevance_filter(batch, provider, cfg, rules, state, today) if ai else [
            a for a in batch if a.accepted]
        accepted.extend(approved)
        approved_ids = {id(a) for a in approved}
        for item in batch:
            audit.count(item, 'analysed')
            audit.count(item, 'approved' if id(item) in approved_ids else 'screened_out')
        # Spend full-page checks only on the current leading candidates.
        # Refill with the next batch if any page or event fails verification.
        finalists = [a for a in accepted if a.identity not in rejected and not a.content_verified]
        finalists.sort(key=lambda a: (shortlist_score(a, today, scoring),
                                     estimated_relevance(a, cfg), a.identity), reverse=True)
        for index, item in enumerate(finalists):
            if index >= cfg.get('shortlist_items', 12) and len(select(
                    [a for a in accepted if a.content_verified and a.identity not in rejected],
                    state, today, cfg)) >= cfg['max_items']:
                break
            verification_counts['checked'] += 1
            failures = []
            if not verify_finalist(item, reader, provider, state, today, offline=offline or no_ai,
                                   aliases=cfg.get('verification_aliases'), failures=failures):
                if router:
                    router.reads[item.identity] = 'unreadable' not in failures
                audit.count(item, failures[0] if failures else 'evidence_failed')
                verification_counts['unreadable_or_unverifiable'] += 1
                rejected.add(item.identity)
                continue
            if router and not router.permits(item.url):
                audit.count(item, 'outside_registry')
                rejected.add(item.identity)
                continue
            if ai:
                # The verified page, not the discovery snippet, controls the label.
                item.competitor_event = competitor_event(item, cfg)
            if ((cfg.get('competitors_only') and not item.competitor_event)
                    or item.category not in cfg.get('allowed_categories', CATEGORIES)
                    or low_signal_title(item.title) or low_signal_title(item.display_title)):
                audit.count(item, 'out_of_scope')
                rejected.add(item.identity)
                continue
            if not active_window(item, cfg, today):
                audit.count(item, 'old_event')
                verification_counts['old_event'] += 1
                rejected.add(item.identity)
                progress('old event rejected')
                continue
            watch = cfg.get('_release_watch')
            if watch and not watch.qualifies(item):
                audit.count(item, 'major_unconfirmed')
                rejected.add(item.identity)
                continue
            attach_source_authority(item, state, scoring, today)
            if ai and previously_covered(item, history, provider, state, today):
                audit.count(item, 'already_covered')
                verification_counts['previously_covered'] += 1
                rejected.add(item.identity)
                progress('already covered rejected')
                continue
            if router:
                router.reads[item.identity] = item.verification_basis not in {'summary_only', 'link_only'}
            audit.count(item, 'verified')
        if ai and batch:
            verified = [a for a in accepted if a.content_verified and a.identity not in rejected]
            merged = merge_event_reports(verified, provider, state, today)
            kept = {a.identity for a in merged}
            for a in verified:
                if a.identity not in kept:
                    audit.count(a, 'duplicate')
                    rejected.add(a.identity)
        # Summary quality affects presentation only, never the selected order.
        picks = select([a for a in accepted if a.content_verified and a.identity not in rejected],
                       state, today, cfg)
        for item in picks:
            progress('summary start', ready=len(picks))
            if not finish_item(item, cfg, state, provider, reader, today,
                               offline=offline, no_ai=no_ai or not cfg['ai']['enabled']):
                audit.count(item, 'summary_failed')
                item.summary, item.summary_kind = '', 'link_only'
            state.save(item)
        # Preserve every completed score even if a later batch is cancelled.
        for item in batch:
            state.save(item)
        progress('batch complete', inspected=cursor, analysed=analysed, accepted=len(accepted), ready=len(picks))
        for category in ('行业', '资本', '政策', '学术'):
            progress('direction ' + category, ready=sum(a.category == category for a in picks),
                     remaining_ready=sum(a.category == category and bool(a.published) and
                                         (usable_summary(a.summary, a.title) or bool(a.body)) for a in remaining))
    for item in remaining:
        audit.count(item, 'deferred')
    for item in picks:
        audit.count(item, 'selected')
    for category in CATEGORIES:
        progress('筛选 ' + category, **audit.counts[category])
    progress('selection complete', inspected=cursor, analysed=analysed, deferred=len(remaining), ready=len(picks),
             analysed_mix=','.join(f'{k}:{analysis_counts[k]}' for k in ('行业','资本','政策','学术')),
             finalist_checked=verification_counts['checked'],
             unreadable=verification_counts['unreadable_or_unverifiable'],
             old_event=verification_counts['old_event'],
             previously_covered=verification_counts['previously_covered'])
    if cfg.get('lookback_days') == 3 and ai:
        approved = [a for a in accepted if a.content_verified and a.identity not in rejected
                    and a not in picks and a.accepted and a.relevance is not None]
        state.put('round_reserves', [a.record() for a in approved])
    return pool, picks


def reuse_approved(state, today, cfg, picks, provider, reader):
    """Only already verified, unsent runners-up. No additional search or relevance scoring."""
    saved = {}
    history = state.recent_sent_events(today, cfg.get('cross_day_dedup_days', 60))
    for value in state.get('approved_week', []) + state.get('round_reserves', []):
        item = Article(**value)
        if (item.content_verified and item.accepted and item.relevance is not None
                and item.in_window(today, {item.category: 7}, True)
                and not state.sent(item) and not state.deleted(item)
                and ranking_score(item,today,cfg.get('scoring')) >= cfg['minimum_recommendation_score']
                and (item.source_summary or item.summary or item.url)
                and not any(same_event(item, prior) for prior in history + picks)):
            saved[item.identity] = item
    expanded = dict(cfg, windows=dict.fromkeys(cfg['windows'], 7), strict_event_freshness=True)
    result = list(picks)
    pending = merge(list(saved.values()))
    while pending and len(result) < cfg['max_items']:
        selected = select(pending, state, today, expanded, reserved=result)
        new = [a for a in selected if a not in result]
        if not new:
            break
        for item in new:
            pending.remove(item)
            if any(same_event(item, a) for a in result):
                continue
            if not display_summary(item.summary, item.title) and not finish_item(
                    item, expanded, state, provider, reader, today, offline=False, no_ai=False):
                item.summary, item.summary_kind = '', 'link_only'
            result.append(item)
    state.put('round_reserves', [])
    state.put('approved_week', [a.record() for a in saved.values()])
    return result


def append_backfill(picks, extra, cfg, days, state, provider, today):
    """Keep the daily winners locked, including their category and company quotas."""
    if not extra or len(picks) >= cfg['max_items']:
        return picks
    expanded = dict(cfg, windows=dict.fromkeys(cfg['windows'], days), strict_event_freshness=True)
    fresh = []
    for item in extra:
        if any(same_event(item, a) for a in picks):
            continue
        if picks and previously_covered(item, picks, provider, state, today):
            continue
        fresh.append(item)
    return select(fresh, state, today, expanded, reserved=picks)


def refill_sections(cfg, rules, exclusions, state, provider, reader, today, progress,
                    sources, source_stats, date_checks, pool, picks, daily, audit):
    plan = cfg['section_refill']
    missing = [c for c in CATEGORIES if not any(a.category == c for a in picks)
               and (c != '学术' or cfg['max_academic_items'])]
    if not missing or len(picks) >= cfg['max_items']:
        return picks
    budget = plan['max_candidates']
    weekly = dict(cfg, lookback_days=7, windows=dict.fromkeys(cfg['windows'], 7),
                  strict_event_freshness=True, allowed_categories=missing,
                  max_analysis_candidates=budget, max_refill_analysis_candidates=budget,
                  max_category_items=1, max_items=min(len(missing), cfg['max_items'] - len(picks)))
    router = getattr(provider, 'router', None)
    candidates = (list(new_candidates(router.week, pool, state, today, weekly)) if router else [])
    for label, fetch in supplement_sources(missing, daily.unreadable, cfg, sources, provider,
                                           reader, today, rules):
        try:
            raw = fetch()
            new = list(new_candidates(raw, pool + candidates, state, today, weekly))
            candidates.extend(new)
            source_stats.append(source_date_report(label, new, reader, raw))
            progress(label, candidates=len(new))
        except Exception as exc:
            state.error(today, label, exc)
            source_stats.append(source_failure_report(label, 'failed', exc))
    if not candidates:
        return picks
    _, extra = process_candidates(candidates, weekly, rules, exclusions, state, provider, reader,
                                  today, progress, date_checks=date_checks, audit=audit)
    return append_backfill(picks, extra, cfg, 7, state, provider, today)


def monthly_competitors(cfg, rules, exclusions, state, provider, reader, today, progress,
                        source_stats, date_checks, *, cached_only, no_ai, sources=(), audit=None):
    monthly = dict(cfg, lookback_days=30, windows=dict.fromkeys(cfg['windows'], 30),
                   strict_event_freshness=True, competitors_only=True, max_items=cfg['max_competitor_items'])
    candidates = state.recent(today, 30) + state.candidates()
    router = getattr(provider, 'router', None)
    if router:
        candidates.extend(router.month)
        if not cached_only:
            candidates.extend(router.monthly_competitors())
        cached_only = True
    for spec in sources:
        if (cached_only or not spec.get('enabled', True) or spec.get('kind') == 'search'
                or spec.get('company') not in cfg['competitors']):
            continue
        source = '竞品月度官网:' + spec['id']
        try:
            rows = collect_source(spec, reader, today, rules, filter_relevance=False, lookback_days=30)
            found = [a for a in rows if competitor_event(a, cfg)
                     and (not a.published or active_window(a, monthly, today))]
            candidates.extend(found)
            source_stats.append(source_date_report(source, found, reader, rows))
            progress(source, candidates=len(found))
        except Exception as exc:
            state.error(today, source, exc)
            source_stats.append(source_failure_report(source, 'failed', exc))
    for company in cfg['competitors']:
        if cached_only:
            break
        queries_for_company = brand_queries(company, cfg)
        source = '竞品月度:' + company
        supplement = cfg.get('competitor_supplement_queries', {}).get(company)
        if supplement:
            queries_for_company.append(supplement)
        found = []
        for query in queries_for_company:
            if getattr(provider, 'search_overdue', False):
                break
            try:
                rows = from_search(web_search(provider, query, recency='oneMonth', topic=source), '行业')
                matches = competitor_matches(fresh_collection(rows, monthly, today), '竞品·' + company, cfg, state)
                found.extend(matches)
                source_stats.append(source_date_report(source, matches, reader, rows))
            except Exception as exc:
                state.error(today, source, exc)
                source_stats.append(source_failure_report(source, 'failed', exc))
        if not found and cfg.get('bing_news_fallback_enabled', False):
            try:
                rows = bing_news(queries_for_company[0], reader, today, '行业', lookback_days=30)
                found = competitor_matches(fresh_collection(rows, monthly, today), '竞品·' + company, cfg, state)
                source_stats.append(source_date_report(source + ':bing', found, reader, rows))
            except Exception as exc:
                state.error(today, source + ':bing', exc)
                source_stats.append(source_failure_report(source + ':bing', 'failed', exc))
        candidates.extend(found)
    candidates = [a for a in candidates if competitor_event(a, cfg) and not state.sent(a)
                  and a.identity not in cfg.get('_already_checked', set())]
    # Cached finalists also need event-date verification and comparison with today's history.
    for item in candidates:
        item.content_verified = False
    _, selected = process_candidates(candidates, monthly, rules, exclusions, state, provider,
                                     reader, today, progress, no_ai=no_ai, date_checks=date_checks, audit=audit)
    return selected


def add_prior_previews(snapshot, reports, today, days):
    """Index earlier live briefs only in the disposable preview state."""
    article_fields = {field.name for field in fields(Article)}
    for offset in range(days, 0, -1):
        day = today - timedelta(days=offset)
        path = reports / day.isoformat() / 'live-preview' / 'brief.json'
        if path.is_file():
            report = json.loads(path.read_text(encoding='utf-8'))
            items = [Article(**{k: v for k, v in row.items() if k in article_fields})
                     for row in report['items']]
            snapshot.mark(items, day, 'sent')
            snapshot.record_sent_events(items, day)


def run(root, today, *, offline=False, no_ai=False, send=False, fixture=None, state_path=None, resume=False, cached_only=False, key_prompt=None):
    root = Path(root)
    cfg, policy, sources = load(root)
    rules, exclusions = policy["rules"], policy["exclude"]
    if offline and send:
        raise ValueError("离线样例不允许推送")
    key = "" if offline else api_key()
    if not offline and not key and (cfg["ai"]["enabled"] or cfg["search_enabled"]):
        key = key_prompt() if key_prompt else ""
        if not key:
            raise KeyConfigurationError("缺少智谱密钥，请运行 brainsong-today --setup-key 或设置 ZHIPU_API_KEY。")
    with session(root, today, key, offline=offline, cached_only=cached_only, resume=resume,
                 send=send, no_ai=no_ai, lookback_days=cfg['lookback_days']) as path:
        return _run(root, today, cfg, rules, exclusions, sources, key, path,
                    offline, no_ai, send, fixture, state_path, resume, cached_only)


def _run(root, today, cfg, rules, exclusions, sources, key, search_path,
         offline, no_ai, send, fixture, state_path, resume, cached_only):
    state_path = Path(state_path) if state_path else (":memory:" if offline else root / "state/brainsong.sqlite3")
    state = State(state_path)
    history_snapshot = None
    if not send:
        preview = state.snapshot()
        state.close()
        state = preview
        # The snapshot is disposable. Keep explicit deletions but ignore delivery history.
        with state.db:
            for table in ('delivered','policy_delivered','sent_events'):
                state.db.execute('DELETE FROM ' + table)
        # Monthly backfill also needs the candidates from before the three-day prune.
        history_snapshot = state.snapshot()
    provider = OfficialGLM(key, cfg["ai"]["model"])
    reader = Reader()
    progress = Progress(root / 'logs' / f'{today}-progress.log')
    state.progress = provider.progress = progress
    progress('run start', cached_only=cached_only, resume=resume, send=send)
    reviews = None
    if history_snapshot is not None and not no_ai and cfg['ai']['enabled'] and str(state_path) != ':memory:':
        try:
            reviews = State(str(state_path) + '.preview.sqlite3')
            reviews.prune(today)
            state.preview_reviews = history_snapshot.preview_reviews = reviews
        except (sqlite3.Error, RuntimeError, OSError, ValueError):
            progress('preview cache unavailable')
    source_stats = []
    date_checks = []
    recent_undated_ids = {}
    plan = cfg.get('major_releases', {})
    watch = (major.ReleaseWatch(cfg, today) if plan.get('enabled') and not
             (offline or cached_only or resume or no_ai) and cfg['ai']['enabled'] else None)
    log('phase', name='daily')
    router = None
    retention = ((watch or major.ReleaseWatch(cfg,today))
                 if cfg.get('routing') and plan.get('enabled') else None)
    try:
        if cfg.get('routing') and not offline:
            router = routing.Router(provider, cfg, sources, today, (reviews or state).db)
            reader.permits = router.permits
        state.prune(today, cfg['lookback_days'], release_watch=retention, drop_undated=True,
                    use_first_reported=cfg.get('strict_event_freshness', False),
                    event_days=cfg.get('cross_day_dedup_days', 60))
        if offline:
            if not fixture:
                raise ValueError("离线预览需要样例文件")
            values = json.loads(Path(fixture).read_text(encoding="utf-8"))
            items = [Article(**dict(v, published=v.get("published") or today.isoformat())) for v in values]
        elif resume or cached_only:
            # Explicit local continuation: no website recrawl; only configured targeted search.
            items = []
            for category, query, domain in ([] if cached_only else cfg.get('supplement_queries', [])):
                if getattr(provider, 'search_overdue', False):
                    break
                try:
                    found = from_search(web_search(provider, query, domain, cfg['search_recency'], topic='定向补搜:' + category), category, domain)
                    collected = fresh_collection(found, cfg, today)
                    state.retain_candidates(collected, today)
                    items.extend(collected)
                    source_stats.append(source_date_report('supplement:' + category, collected, reader, found))
                except Exception as exc:
                    state.error(today, '定向补搜:' + category, exc)
                    source_stats.append(source_failure_report('supplement:' + category, 'failed', exc))
        else:
            items = []
            site_searches = 0
            scheduled_sites = site_search_ids(sources, today)
            # Within the paid site-search budget, official policy entries lead.
            ordered_sources = sorted(sources, key=lambda s: 0 if (urlsplit(s.get('url', '')).hostname or '').endswith('.gov.cn') else 1)
            if router:
                ordered_sources.sort(key=lambda s:s['tier'])
            for source in ordered_sources:
                if not source.get("enabled", True):
                    continue
                if source['kind'] in REPOSITORY_KINDS and not watch:
                    continue
                progress('source start ' + source['id'])
                try:
                    if source["kind"] == "search":
                        if source['id'] not in scheduled_sites or site_searches >= cfg.get('site_search_limit', 4):
                            log('deferred', source=source['id'], reason='rotation' if source['id'] not in scheduled_sites else 'limit')
                            progress('site search deferred ' + source['id'])
                            source_stats.append(source_failure_report(source['id'], 'deferred'))
                            continue
                        site_searches += 1
                        found, collected, errors = search_site(provider, source, cfg, today)
                        if watch:
                            watch.observe(found, source['id'])
                        for recency, exc in errors:
                            state.error(today, '定向搜索:' + source['id'] + ':' + recency, exc)
                        state.retain_candidates(collected, today)
                        items.extend(collected)
                        source_stats.append(source_date_report(source['id'], collected, reader, found)
                                            if len(errors) < (2 if cfg.get('strict_event_freshness') else 1)
                                            else source_failure_report(source['id'], 'failed', errors[-1][1]))
                    else:
                        collected = collect_source(source, reader, today, rules,
                                                   filter_relevance=False,
                                                   lookback_days=(max(watch.days, cfg['lookback_days'])
                                                                  if watch and source['kind'] != 'arxiv'
                                                                  else cfg['lookback_days']))
                        if router:
                            collected = router.direct(source, collected)
                            router.week.extend(collected)
                            if source.get('company'):
                                router.month.extend(collected)
                        if watch:
                            watch.observe(collected, source['id'])
                        collected = fresh_collection(collected, cfg, today)
                        recent_undated_ids.update(trusted_first_seen(
                            collected, source, state, today, cfg['lookback_days']))
                        state.retain_candidates(collected, today)
                        items.extend(collected)
                        source_stats.append(source_date_report(source['id'], collected, reader))
                except Exception as exc:
                    if router:
                        router.direct(source, [], type(exc).__name__)
                    state.error(today, "信源:" + source["id"], exc)
                    source_stats.append(source_failure_report(source['id'], 'failed', exc))
                progress('source complete ' + source['id'], total_candidates=len(items))
            if cfg.get("wechat_enabled", False):
                try:
                    original = collect_wechat(root, reader, today)
                    if watch:
                        watch.observe(original, 'wechat')
                    collected = fresh_collection(original, cfg, today)
                    state.retain_candidates(collected, today)
                    items.extend(collected)
                    source_stats.append(source_date_report('wechat', collected, reader))
                except Exception as exc:
                    state.error(today, "微信公众号", exc)
                    source_stats.append(source_failure_report('wechat', 'failed', exc))
            if cfg.get("public_news_search_enabled", False):
                for topic, query in planned_queries(rules, cfg, today):
                    if topic == "学术":
                        continue
                    try:
                        collected = bing_news(query, reader, today,
                                              {"政策": "政策", "资本": "资本"}.get(topic, "行业"),
                                              lookback_days=cfg['lookback_days'])
                        collected = fresh_collection(collected, cfg, today)
                        state.retain_candidates(collected, today)
                        items.extend(collected)
                        source_stats.append(source_date_report('bing:' + topic, collected, reader))
                    except Exception as exc:
                        state.error(today, "Bing补搜:" + topic, exc)
                        source_stats.append(source_failure_report('bing:' + topic, 'failed', exc))
            if cfg["search_enabled"] and router:
                discovered = router.discover(rules, exclusions)
                router.week.extend(discovered)
                router.month.extend(discovered)
                if watch:
                    watch.observe(discovered, '定向检索')
                collected = fresh_collection(discovered, cfg, today)
                state.retain_candidates(collected, today)
                items.extend(collected)
                source_stats.append(source_date_report('registered', collected, reader, discovered))
            elif cfg["search_enabled"]:
                search_results = {}
                topic_queries = {}
                for topic, query in planned_queries(rules, cfg, today):
                    topic_queries.setdefault(topic, []).append(query)
                for company in cfg.get('competitors', {}):
                    topic_queries['竞品·' + company] = competitor_queries(company, cfg, today)
                for topic, direction_queries in topic_queries.items():
                    batches, errors = search_direction(provider, topic, direction_queries, cfg, today,
                                                       search_results, state=state)
                    for query, recency, found, collected in batches:
                        if watch:
                            # 'found' is unfiltered, including different companies and older announcements.
                            watch.observe(found, topic)
                            if topic.startswith('竞品·'):
                                matched_ids = {a.identity for a in collected}
                                for row in found:
                                    if (row.identity not in matched_ids and row.identity in watch.rows
                                            and active_window(row, cfg, today) and not state.sent(row)):
                                        candidate(row, 'cross_brand_daily', via=topic)
                                        items.append(row)
                                        state.retain_candidates([row], today)
                        state.retain_candidates(collected, today)
                        items.extend(collected)
                        report_id = 'search:' + topic
                        if topic.startswith('竞品·'):
                            channel = query.split()[0] if query.startswith('site:') else '全网'
                            report_id += f':{channel}:{recency}'
                        source_stats.append(source_date_report(report_id, collected, reader, found))
                    if (topic.startswith('竞品·') and cfg.get('bing_news_fallback_enabled', False)
                            and not any(
                                a.published and not state.sent(a) for _, _, _, rows in batches for a in rows)):
                        company = topic.removeprefix('竞品·')
                        fallback_query = direction_queries[0]
                        source_id = 'bing:' + topic
                        try:
                            found = bing_news(fallback_query, reader, today, '行业',
                                              lookback_days=cfg['lookback_days'])
                            if watch:
                                watch.observe(found, source_id)
                            collected = competitor_matches(fresh_collection(found, cfg, today), topic, cfg, None)
                            state.retain_candidates(collected, today)
                            items.extend(collected)
                            source_stats.append(source_date_report(source_id, collected, reader, found))
                        except Exception as exc:
                            state.error(today, source_id, exc)
                            source_stats.append(source_failure_report(source_id, 'failed', exc))
                    for query, recency, exc in errors:
                        state.error(today, '搜索:' + topic + ':' + recency, exc)
                        source_stats.append(source_failure_report('search:' + topic, 'failed', exc))
        audits = {'daily': SelectionAudit()}
        pool, picks = process_candidates(items + state.candidates() + state.recent(today, cfg['lookback_days']),
                                         cfg, rules, exclusions, state, provider, reader, today,
                                         progress, offline=offline, no_ai=no_ai, date_checks=date_checks,
                                         recent_undated_ids=recent_undated_ids, audit=audits['daily'])
        supplemental = not offline and not no_ai and cfg['ai']['enabled'] and cfg['search_enabled']
        if watch:
            log('phase', name='major', lookback_days=watch.days)
            if cfg['search_enabled'] and not router:
                watch.search(provider, state, reader, audits['daily'], source_stats, source_date_report)
            releases = watch.candidates(audits['daily'], state, picks)
            if releases:
                audits['major'] = SelectionAudit()
                limit = plan['max_candidates']
                release_cfg = dict(cfg, windows=dict.fromkeys(CATEGORIES, watch.days),
                                   lookback_days=watch.days, strict_event_freshness=True,
                                   max_analysis_candidates=limit, max_refill_analysis_candidates=limit,
                                   max_metadata_reads=limit, max_refill_metadata_reads=limit,
                                   allowed_categories=('行业', '学术'), _release_watch=watch)
                _, extra = process_candidates(releases, dict(release_cfg, max_items=min(limit, 7)),
                                              rules, exclusions, state, provider, reader, today,
                                              progress, date_checks=date_checks, audit=audits['major'])
                picks = major.include_release(picks, extra, release_cfg, state, provider, today,
                                              cfg['lookback_days'])
            log('major_review', pending=len(releases))
        if supplemental and cfg['lookback_days'] < 7:
            picks = reuse_approved(state, today, cfg, picks, provider, reader)
        if (supplemental and not router and not cached_only and not resume and cfg['lookback_days'] < 7
                and cfg.get('section_refill', {}).get('enabled') and len(picks) < cfg['max_items']):
            log('phase', name='weekly', lookback_days=7)
            audits['weekly'] = SelectionAudit()
            before = len(picks)
            picks = refill_sections(cfg, rules, exclusions, state, provider, reader, today, progress,
                                    sources, source_stats, date_checks, pool, picks,
                                    audits['daily'], audits['weekly'])
            progress('section refill complete', added=len(picks) - before)
        if (supplemental and cfg.get('competitors') and cfg.get('max_competitor_items', 3)
                and len(picks) < cfg['max_items'] and cfg['lookback_days'] < 30
                and sum(bool(a.competitor_event) for a in picks) < cfg['max_competitor_items']):
            progress('monthly competitor search start')
            log('phase', name='monthly', lookback_days=30)
            audits['monthly'] = SelectionAudit()
            before = len(picks)
            available = cfg['max_competitor_items'] - sum(bool(a.competitor_event) for a in picks)
            checked = {a.identity for a in pool if a.relevance is not None}
            monthly_cfg = dict(cfg, _already_checked=checked | {a.identity for a in picks},
                               max_competitor_items=min(available, cfg['max_items'] - before))
            backfill = monthly_competitors(monthly_cfg, rules, exclusions, history_snapshot or state,
                                           provider, reader, today, progress, source_stats,
                                           date_checks, cached_only=cached_only or resume, no_ai=no_ai,
                                           sources=sources, audit=audits['monthly'])
            picks = append_backfill(picks, backfill, cfg, 30, state, provider, today)
            progress('monthly competitor search complete', selected=len(picks) - before)
        log('phase', name='final')
        detect_product_launches(picks, provider, state, today, offline=offline, no_ai=no_ai)
        enrich_product_pages(picks, sources, provider, reader, state, today, offline=offline)
        if supplemental and not cached_only and not resume:
            unreadable = list(router.wx.values()) if router else audits['daily'].unreadable
            picks = fill_title_leads(picks, unreadable, cfg, rules, exclusions, state, today)
        picks = [a for a in picks if ranking_score(a, today, cfg.get('scoring')) >= cfg.get('minimum_recommendation_score', 45)]
        picks.sort(key=lambda a: (ranking_score(a, today, cfg.get('scoring')), shortlist_score(a, today, cfg.get('scoring')), a.identity), reverse=True)
        for item in picks:
            item.recommendation_score = ranking_score(item, today, cfg.get('scoring'))
        if not offline and not no_ai and cfg['ai']['enabled']:
            review_summaries(picks, provider, state, today)
        title_count = sum(a.summary_kind == 'wechat_title' for a in picks)
        progress('公众号标题线索', selected=title_count)
        for item in pool:
            state.save(item)
        for item in picks:
            if item.summary_kind != 'wechat_title':
                state.save(item)
        for item in picks:
            candidate(item, 'final', kind=item.summary_kind)
        progress('render', items=len(picks))
        title, body = render(picks, today, lookback_days=cfg['lookback_days'])
        out = root / "reports" / today.isoformat() / ("offline-preview" if offline else "live-preview")
        out.mkdir(parents=True, exist_ok=True)
        funnel = {phase: audit.counts for phase, audit in audits.items()}
        funnel['final'] = {c: sum(a.category == c for a in picks) for c in CATEGORIES}
        report_text = audit_markdown(audits, picks)
        if watch:
            report_text += '\n' + watch.report(picks)
            log('major_summary', regions=watch.stats)
            funnel['major_regions'] = watch.stats
            funnel['major_backfill'] = sum(a.major_backfill for a in picks)
        funnel['wechat_title_leads'] = title_count
        funnel['competitor_items'] = sum(bool(a.competitor_event) for a in picks)
        log('selection', counts=funnel)
        (out / 'selection.md').write_text(report_text, encoding='utf-8')
        (out / 'selection.json').write_text(json.dumps(funnel, ensure_ascii=False, indent=2), encoding='utf-8')
        (out / "brief.md").write_text(body, encoding="utf-8")
        (out / "brief.json").write_text(json.dumps({"title": title, "offline_sample": offline,
                                                  "items": [dict(a.record(), freshness_factor=freshness_factor(a, today, cfg.get('scoring')),
                                                                 source_factor=source_factor(a, cfg.get('scoring')),
                                                                 shortlist_score=shortlist_score(a, today, cfg.get('scoring')),
                                                                 stars=star_text(a.recommendation_score),
                                                                 ranking_score=ranking_score(a, today, cfg.get('scoring'))) for a in picks],
                                                  }, ensure_ascii=False, indent=2), encoding="utf-8")
        state.export_source_authority(out / 'source_authority.csv')
        delivered = False
        if send and not picks:
            state.error(today, '无可发送内容', 'no_qualified_items')
        if send and picks:
            import os
            webhook = os.getenv("FEISHU_WEBHOOK", "")
            parsed = urlsplit(webhook)
            if parsed.scheme != "https" or parsed.hostname != "open.feishu.cn" or not parsed.path.startswith("/open-apis/bot/v2/hook/"):
                raise ValueError("未配置有效飞书Webhook")
            # Idempotent same-day report; uncertain prior send is held, not retried.
            delivery_key = "report:" + today.isoformat() + ":" + digest(body)
            if state.get(delivery_key) not in {"pending", "sent"}:
                state.put(delivery_key, "pending")
                state.mark(picks, today, "pending")
                progress('Feishu send start', items=len(picks))
                result = FeishuPusher(webhook).send(title, body)
                if result.success:
                    state.mark(picks, today, "sent")
                    state.record_sent_events(picks, today)
                    state.put(delivery_key, "sent")
                    if os.getenv('DAILY_DELIVERY') == 'true':
                        state.put('daily-delivery:' + today.isoformat(), 'sent')
                    count = state.get("counts", {"total": 0, "exploration": 0})
                    state.put("counts", {"total": count["total"] + len(picks),
                                         "exploration": count["exploration"] + sum(a.exploration for a in picks)})
                    delivered = True
                    state.release_candidates(today)
                    progress('Feishu send complete', items=len(picks))
                else:
                    state.error(today, "飞书发送", "failed_or_uncertain_requires_review")
                    raise RuntimeError("飞书发送失败或状态未知，详见本地记录")
        state.prune(today, cfg['lookback_days'], release_watch=retention, drop_undated=True,
                    use_first_reported=cfg.get('strict_event_freshness', False),
                    event_days=cfg.get('cross_day_dedup_days', 60))
        logs = root / "logs"
        logs.mkdir(exist_ok=True)
        for observation in reader.observations:
            if observation.get('stage') == 'date_parse':
                continue
            state.error(today, "采集详情:" + observation.get("source", ""), json.dumps(observation, ensure_ascii=False))
        source_names = {source['id']: source.get('name') or source['id'] for source in sources}
        for report in source_stats:
            checks = [row for row in date_checks if row['source'] == source_names.get(report['id'])]
            report['detail_checked'] = len(checks)
            report['detail_date_resolved'] = sum(row['dated'] for row in checks)
            report['detail_hint_unparsed'] = sum(row['status'] == 'hint_unparsed' for row in checks)
            report['detail_no_date_hint'] = sum(row['status'] == 'no_date_hint' for row in checks)
            report['detail_read_failed'] = sum(row['status'] == 'read_failed' for row in checks)
        (logs / f"{today.isoformat()}-sources.json").write_text(json.dumps(source_stats, ensure_ascii=False, indent=2), encoding="utf-8")
        (logs / f"{today.isoformat()}-ai.json").write_text(json.dumps({"calls": provider.calls, "usage": provider.usage,
                                                                   "responses": provider.diagnostics, "savings": getattr(provider, "savings", {})}, ensure_ascii=False, indent=2), encoding="utf-8")
        rows = state.db.execute("SELECT day,stage,detail FROM errors WHERE day=?", (today.isoformat(),)).fetchall()
        (logs / f"{today.isoformat()}.log").write_text("\n".join(" | ".join(r) for r in rows), encoding="utf-8")
        return {"search_log": str(search_path), "report": str(out / "brief.md"), "items": len(picks),
                "sent": delivered, "calls": provider.calls, "errors": len(rows),
                "empty_ok": bool(send and not picks and pool and not provider.search_overdue
                                 and not any(stage == 'AI相关性筛选' for _,stage,_ in rows)
                                 and not any(d.get('http',0) >= 400 for d in provider.diagnostics if isinstance(d.get('http'),int)))}
    finally:
        for observation in reader.observations:
            if observation.get('stage') != 'date_parse':
                log('source_detail', **observation)
        if router:
            summary = router.feedback(locals().get('audits', {}), locals().get('picks', []))
            try:
                summary['yield'] = yield_stats.report(router, Path(search_path),locals().get('picks',[]),
                    locals().get('delivered',False),send and not (resume or cached_only))
                if send and not (resume or cached_only):
                    yield_stats.export(router,root / 'reports')
            except (OSError, ValueError, sqlite3.Error) as exc:
                log('yield_report_error', error=type(exc).__name__)
            path = Path(search_path).with_suffix('.metrics.json')
            path.write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
        log('summary', sources=source_stats, search_calls=provider.calls.get('search', 0),
            search_hits=getattr(provider, 'savings', {}).get('search_hits', 0))
        logs = root / "logs"
        logs.mkdir(exist_ok=True)
        troubled = state.source_health(today)
        recent = state.recent_sent_events(today, 7)
        replacement_sites = []
        failed_hosts = {row['host'] for row in troubled}
        for article in recent:
            for source in article.sources:
                host = (urlsplit(source.get('url', '')).hostname or '').lower()
                if (host and host not in failed_hosts and
                        all(site['host'] != host for site in replacement_sites) and
                        source_factor(article, cfg.get('scoring')) >= .7):
                    replacement_sites.append({'host': host, 'name': source.get('name', host),
                                              'example_title': article.title,
                                              'example_url': source.get('url', '')})
        for row in troubled:
            row['recommendations'] = replacement_sites[:2]
            row['status'] = '待报告与复核；未自动剔除'
        (logs / f"{today.isoformat()}-source-health.json").write_text(
            json.dumps(troubled, ensure_ascii=False, indent=2), encoding='utf-8')
        (logs / f"{today.isoformat()}-ai.json").write_text(json.dumps({"calls": provider.calls, "usage": provider.usage,
                                                                   "responses": provider.diagnostics, "savings": getattr(provider, "savings", {})}, ensure_ascii=False, indent=2), encoding="utf-8")
        rows = state.db.execute("SELECT day,stage,detail FROM errors WHERE day=?", (today.isoformat(),)).fetchall()
        (logs / f"{today.isoformat()}.log").write_text("\n".join(" | ".join(r) for r in rows), encoding="utf-8")
        if reviews is not None:
            reviews.close()
        if history_snapshot is not None:
            history_snapshot.close()
        state.close()
        reader.client.close()
        provider.client.close()
