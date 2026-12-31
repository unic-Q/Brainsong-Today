from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from repo_courier.feeds import business_score
from repo_courier.matching import contains, match_rules, normalize
from .acquisition import brain_model_context
from .search_log import candidate
from .model import digest, title_key, dictionary_result, ranking_score, shortlist_score, company_keys, star_text, freshness_factor, canonical, effective_relevance
from .provider import QualityError, assess, record_reuse


# Major tech companies announcing brain models or brain interfaces are
# industry events, not academic papers. A hard "学术" hint starves them
# behind the two-item academic cap and the academic tail of the analysis
# queue (Meta UBM/BPD missed this way on 2026-12-17).
ENTERPRISE_SUBJECT = re.compile(
    r'(?<![A-Za-z0-9])(?:Meta|Google|DeepMind|Apple|Microsoft|OpenAI|Amazon|'
    r'Neuralink|Synchron|NVIDIA|Tesla|Samsung|Sony|OPPO|vivo)(?![A-Za-z0-9])'
    r'|谷歌|苹果|微软|英伟达|特斯拉|三星|华为|小米|字节跳动|腾讯|阿里巴巴|百度')
ENTERPRISE_ACTION = re.compile(r'发布|推出|开源|上线|亮相|发售|launch|release|open.?sourc|debut', re.I)


def category_hint(item):
    text = item.title + " " + item.summary[:300]
    if item.category == "政策" or re.search(r"(发布|印发|公布|征求意见).{0,30}(条例|规定|办法|标准|指南)|监管政策|国家标准", text):
        return "政策"
    if item.category == "学术" or "arxiv.org" in item.url:
        return "学术"
    if re.search(r"融资|并购|收购|天使轮|种子轮|[ABCDEF]轮|funding|raises|acquisition", text, re.I):
        return "资本"
    # 企业主体（Meta/谷歌等海内外大厂）+ 发布动作 → 行业动态。必须在两个
    # 学术分支之前判断：企业发布的脑科技新闻常含"解码/模型"等学术词，
    # 且脑模型关键词可能只出现在正文而非标题/摘要（Meta BPD 漏检教训）。
    if ENTERPRISE_SUBJECT.search(text) and ENTERPRISE_ACTION.search(text):
        return "行业"
    # 高校、研究院所或论文主体的脑模型内容归学术。
    if brain_model_context(text):
        return "学术"
    # 发布/推出等动词不能单独区分主体：研究团队也会“发布论文”，
    # 因此通用分支只认既有负向词，企业判定放在 brain_model_context 分支。
    if re.search(r'论文|研究团队|研究者|实验组|试验|准确率|解码|模型|dataset|decoding|accuracy|paper|study', text, re.I) and not re.search(r'融资|新品|SDK|产品发布|版本更新|release|launch|studio', text, re.I):
        return "学术"
    return "行业"


def prepare(item, rules, exclusions):
    if not item.url or dictionary_result(item.url):
        return False
    text = normalize(item.title + " " + item.summary)
    if any(contains(text, normalize(x)) for x in exclusions):
        return False
    item.matches = match_rules(item.title, item.summary, item.body, rules)
    # Zero keyword match is not proof of irrelevance. Require AI approval instead
    # of discarding emerging companies or technical SDKs before assessment.
    item.accepted = bool(item.matches)
    item.category = category_hint(item)
    item.exploration = bool(item.matches) and all(r.get("exploration", False) for r in item.matches)
    item.tags = list(dict.fromkeys(r["groups"][0][0] for r in sorted(item.matches, key=lambda r: -r["weight"])))[:3]
    item.score = business_score(item.matches)
    return True


def same_event(a, b):
    if {s['url'] for s in a.sources} & {s['url'] for s in b.sources}:
        return True
    if a.url == b.url or title_key(a.title) == title_key(b.title):
        return True
    # Conservative near-duplicate collapse: same day, nearly identical headlines,
    # all explicit numeric facts identical. Different financing rounds remain separate.
    return (a.published == b.published and bool(a.published)
            and len(title_key(a.title)) >= 14
            and re.findall(r"\d+(?:\.\d+)?", a.title) == re.findall(r"\d+(?:\.\d+)?", b.title)
            and SequenceMatcher(None, title_key(a.title), title_key(b.title)).ratio() >= .92)


def merge(items):
    output = []
    for item in items:
        item.capture_source()
        if item.summary_kind in {'ai', 'failed', 'formatted'}:
            item.summary = item.source_summary
            item.summary_kind = 'source'
            item.summary_version = ''
        existing = next((a for a in output if same_event(a, item)), None)
        if existing is None:
            output.append(item)
            continue
        candidate(item, 'merged', into=existing.identity)
        urls = {s["url"] for s in existing.sources}
        existing.sources.extend(s for s in item.sources if s["url"] not in urls)
        dates = [d for d in (existing.first_reported, existing.published, item.first_reported, item.published) if d]
        existing.first_reported = min(dates, default='')
        if len(item.summary) > len(existing.summary):
            existing.summary = item.summary
            existing.summary_kind = item.summary_kind
            existing.source_summary = item.source_summary
        if len(item.body) > len(existing.body):
            existing.body = item.body
            existing.source_excerpt = item.source_excerpt
        if not existing.published:
            existing.published = item.published
        # For an already matched policy event, keep its original official entry
        # as the main link while retaining the other report's source evidence.
        from urllib.parse import urlsplit
        if item.category == '政策' and (urlsplit(item.url).hostname or '').endswith('.gov.cn') and not (urlsplit(existing.url).hostname or '').endswith('.gov.cn'):
            existing.url, existing.title, existing.source = item.url, item.title, item.source
            existing.published = item.published or existing.published
            existing.category = '政策'
    return output


def relevance_filter(items, provider, cfg, rules, state, today):
    # Cache includes profile and rule content: changing preferences invalidates scores.
    profile = cfg['profile'] + ' 医疗及侵入式脑机保留重大突破，常规临床进展降低优先级。'
    if cfg.get('competitors'):
        profile += ' 重点竞品：' + '、'.join(cfg['competitors']) + '。关注有明确新增事实的产品、融资、公司合作与脑电模型发布。'
    if cfg.get('relevance_examples'):
        profile += '\n用户最新相关性评分锚点（优先于通用偏好；不是已发生的新闻）：' + json.dumps(cfg['relevance_examples'], ensure_ascii=False, separators=(',', ':'))
    signature = digest(json.dumps(["assessment-v8", getattr(provider, "model", ""), profile, rules], ensure_ascii=False, sort_keys=True))
    pending = []
    for item in items:
        evidence_hash = digest(json.dumps([
            item.title, item.date_evidence, item.published, item.first_reported, item.source,
            (item.summary or item.body)[:700], [(r['id'], r['weight']) for r in item.matches]
        ], ensure_ascii=False))
        cache_key = "ai:" + item.identity
        cached = state.get(cache_key)
        if cached and cached["signature"] == signature and cached["evidence"] == evidence_hash:
            record_reuse(provider, 'assessment_articles')
            row = cached["row"]
            apply_assessment(item, row, cfg.get('scoring'), cfg.get('policy_scope'))
        else:
            pending.append((item, cache_key, evidence_hash))
    batch_size = min(6, cfg["ai"]["batch_size"])
    for start in range(0, len(pending), batch_size):
        batch = pending[start:start+batch_size]
        queue = [(batch, 0)]
        while queue:
            remaining, attempt = queue.pop(0)
            try:
                rows = assess(provider, [x[0] for x in remaining], profile, rules,
                              evidence_limit=700 if attempt == 0 else 350)
                if rows.issues:
                    state.error(today, "AI相关性筛选", QualityError("/".join(rows.issues), expected=len(remaining), valid=len(rows), attempt=attempt+1))
            except Exception as exc:
                state.error(today, "AI相关性筛选", exc)
                rows = {}
            failed = []
            for item, key, evidence in remaining:
                if item.identity not in rows:
                    item.accepted, item.relevance, item.score = False, None, 0
                    failed.append((item, key, evidence))
                    continue
                apply_assessment(item, rows[item.identity], cfg.get('scoring'), cfg.get('policy_scope'))
                state.put(key, {"signature": signature, "evidence": evidence,
                                "row": rows[item.identity], "day": today.isoformat(), "short_retry": bool(attempt)})
            # Retry only failures. Smaller batches and clipped INPUT evidence
            # avoid repeating the same oversized request or parsing broken JSON.
            if failed and attempt == 0:
                size = max(1, len(failed) // 2)
                queue.extend((failed[i:i+size], 1) for i in range(0, len(failed), size))
    for item, _, _ in pending:
        if item.relevance is None:
            candidate(item, 'assessment_unavailable', detail='两次评分未返回有效结果')
    return [a for a in items if a.accepted]


def china_policy_evidence(item) -> bool:
    """Require affirmative Chinese jurisdiction evidence for policy items."""
    host = (urlsplit(item.url).hostname or '').lower()
    if host == 'gov.cn' or host.endswith('.gov.cn'):
        return True
    text = ' '.join((item.title, item.summary, item.body[:700], item.source))
    national = (r'中国|我国|国务院|全国人大|国家(?:药监局|市场监管总局|卫生健康委|卫健委|发改委|网信办|标准委|知识产权局)|'
                r'教育部|科技部|工信部|工业和信息化部|财政部|民政部|人力资源和社会保障部')
    local = (r'北京|天津|上海|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|'
             r'海南|四川|贵州|云南|陕西|甘肃|青海|内蒙古|广西|西藏|宁夏|新疆|香港|澳门')
    return bool(re.search(national, text) or re.search(local + r'(?:省|市|区|自治区|特别行政区)?(?:政府|药监|监管|卫健|工信|发改|教育|科技)', text))


def apply_assessment(item, row, scoring=None, policy_scope=None):
    item.relevance = row["relevance"]
    item.category = row["category"]
    # A category boost can admit a near-threshold business item, but never
    # override an explicit AI rejection.
    item.accepted = row["accept"] and effective_relevance(item, scoring) >= 60
    # First discovery is not publication evidence for policy or research.
    if item.date_evidence == 'recent_first_seen' and item.category not in {'行业', '资本'}:
        item.accepted = False
    if item.category == '政策' and policy_scope == 'china' and not china_policy_evidence(item):
        item.accepted = False
    item.tags = [re.sub(r"[\[\]<>\n]", "", t)[:18] for t in row["tags"][:3]]
    item.score = business_score(item.matches, item.relevance)
    # Launch detection happens only after a selected item's final summary has
    # release wording; relevance assessment does not classify every article.
    item.event_type = 'ordinary'
    item.product_name = ''
    item.product_url = ''
    evidence = item.title + ' ' + (item.summary or item.body)[:700]
    kind = row.get('source_kind', 'secondary')
    item.source_kind = kind if kind in {'original', 'media', 'secondary', 'unknown'} else 'unknown'
    names = row.get('companies', [])
    item.companies = [n for n in names if isinstance(n, str) and len(n.strip()) >= 2 and n not in {'公司', '企业', '团队', '研究团队'} and n.casefold() in evidence.casefold()][:3] if isinstance(names, list) else []
    subject = row.get('subject', '')
    item.subject = subject.strip() if isinstance(subject, str) and 2 <= len(subject.strip()) <= 80 and subject.strip() in evidence else ''
    if item.source_kind == 'unknown':
        item.accepted = False
    if not item.accepted:
        reason = str(row.get('reason') or '模型拒绝')[:80]
        if kind == 'unknown':
            reason = '来源无法核验'
        elif row['accept']:
            reason = '相关度低于门槛' if effective_relevance(item, scoring) < 60 else '政策范围或日期不符'
        candidate(item, 'assessment_rejected', detail=reason)


def merge_event_reports(items, provider, state, today):
    """Conservative AI duplicate grouping, using only already-stored short evidence."""
    rows = [a for a in items if a.category != '学术' and a.accepted]
    if len(rows) < 2:
        return items
    payload = [{'id': f'A{i}', 'title': a.title,
                'date': '' if a.date_evidence == 'recent_first_seen' else a.published,
                'first_seen': a.first_reported if a.date_evidence == 'recent_first_seen' else '',
                'category': a.category, 'summary': a.summary[:240]} for i, a in enumerate(rows)]
    key = 'dedup:' + digest(json.dumps([getattr(provider, 'model', ''), payload], ensure_ascii=False, sort_keys=True))
    cached = state.get(key)
    try:
        if cached:
            record_reuse(provider, 'dedup_hits')
            groups = cached['groups']
        else:
            result = provider.chat('识别同一事件的重复报道。仅合并有明确相同主体、同一次发布/同一标准/同一轮融资的报道；'
                                   '参与起草、科普解读如果仍围绕同一次标准发布，也合并。不同省政策、不同轮融资、不同产品不可合并。'
                                   '不因主题类似就合并。不确定就保留。只返回 {"groups":[["A0","A2"]]}，只列重复组，每个ID最多一次。', payload)
            groups = result.get('groups')
            if not isinstance(groups, list):
                raise QualityError('dedup_invalid')
        by_id = {p['id']: a for p, a in zip(payload, rows)}
        seen, valid = set(), []
        from datetime import date
        for group in groups:
            if not isinstance(group, list) or len(group) < 2 or any(not isinstance(k, str) or k not in by_id or k in seen for k in group) or len(set(group)) != len(group):
                raise QualityError('dedup_invalid_ids')
            members = [by_id[k] for k in group]
            # A model's grouping must never erase distinct financing rounds.
            rounds = {tuple(sorted(set(m.upper() for m in re.findall(
                r'(?<![A-Za-z])([A-F](?:\+)?)(?:轮|\s+round)', a.title, re.I)))) for a in members}
            rounds.discard(())
            if len(rounds) > 1:
                continue
            days = [date.fromisoformat(a.published[:10]) for a in members]
            if len({a.category for a in members}) != 1 or (max(days)-min(days)).days > 7:
                continue
            seen.update(group)
            valid.append(members)
        state.put(key, {'groups': groups, 'day': str(today)})
        removed = set()
        for members in valid:
            from urllib.parse import urlsplit
            primary = sorted(members, key=lambda a: ((urlsplit(a.url).hostname or '').endswith('.gov.cn'),
                                                     ranking_score(a, today)), reverse=True)[0]
            urls = {s['url'] for s in primary.sources}
            primary.first_reported = min(a.first_reported or a.published for a in members)
            for other in members:
                if other is primary:
                    continue
                removed.add(other.identity)
                for source in other.sources:
                    if source['url'] not in urls:
                        primary.sources.append(source)
                        urls.add(source['url'])
        return [a for a in items if a.identity not in removed]
    except Exception as exc:
        state.error(today, '事件合并', exc)
        return items


def competitor_slot_available(item, chosen, limit=3):
    return not item.competitor_event or sum(bool(a.competitor_event) for a in chosen) < limit


def select(items, state, today, cfg, *, reserved=()):
    eligible = [a for a in items if a.accepted and
        (a.date_evidence != 'recent_first_seen' or a.category in {'行业', '资本'}) and a.in_window(
        today, cfg["windows"], cfg.get('strict_event_freshness', False)) and not state.sent(a)]
    scoring = cfg.get('scoring', {})
    minimum = cfg.get('minimum_recommendation_score', 45)
    eligible = [a for a in eligible if shortlist_score(a, today, scoring) > 0
                and ranking_score(a, today, scoring) >= minimum]
    eligible.sort(key=lambda a: ((a.event_date or a.first_reported or a.published)[:10]
                                 if cfg.get('acquisition', {}).get('recency_first') else '',
                                shortlist_score(a, today, scoring), a.published, a.identity), reverse=True)
    cap = min(7, cfg["max_items"])
    category_cap = cfg.get('max_category_items', 3)
    def fits(item, chosen, relaxed=False):
        limit = min(category_cap, cfg.get('max_academic_items', 3)) if item.category == '学术' else category_cap
        if not relaxed and not competitor_slot_available(item, chosen, cfg.get("max_competitor_items", 3)):
            return False
        limit += int(relaxed)
        return (sum(a.category == item.category for a in chosen) < limit and
                all(sum(key in company_keys(a, scoring) for a in chosen) < cfg.get('max_company_items', 2) + int(relaxed)
                    for key in company_keys(item, scoring)))
    # First stage: relevance × age, with a soft diversity limit (4/direction,
    # 3/company) so the shortlist is not monopolized by one actor/topic.
    limit = cfg.get('shortlist_items', 12)
    shortlist = []
    for item in eligible:
        if fits(item, shortlist, relaxed=True):
            shortlist.append(item)
        if len(shortlist) == limit:
            break
    for item in eligible:
        if len(shortlist) >= limit:
            break
        if item not in shortlist:
            shortlist.append(item)
    def fill(candidates, locked):
        result = list(locked)
        remaining = list(candidates)
        while remaining and len(result) < cap:
            # Each category nominates its best article in its freshest time tier.
            heads = {}
            for item in remaining:
                if not fits(item, result):
                    continue
                key = (freshness_factor(item, today, scoring), ranking_score(item, today, scoring),
                       shortlist_score(item, today, scoring), item.identity)
                prior = heads.get(item.category)
                if prior is None or key > prior[0]:
                    heads[item.category] = (key, item)
            if not heads:
                break
            chosen = max((row[1] for row in heads.values()),
                         key=lambda a: (ranking_score(a,today,scoring), shortlist_score(a,today,scoring), a.identity))
            chosen.recommendation_score = ranking_score(chosen,today,scoring)
            result.append(chosen)
            remaining.remove(chosen)
        return result
    picks = fill(shortlist, reserved)
    # Refill vacant slots only; old candidates cannot evict already selected news.
    picks = fill([a for a in eligible if a not in shortlist], picks)
    picks.sort(key=lambda a: (ranking_score(a,today,scoring), shortlist_score(a,today,scoring),a.identity),reverse=True)
    return picks


def fill_link_only(picks, failed, state, today, cfg):
    """Only after full-summary candidates are exhausted; never displace a good summary."""
    result = list(picks)
    scoring = cfg.get('scoring', {})
    seen = {a.identity for a in result}
    for item in sorted(failed, key=lambda a: (ranking_score(a,today,scoring),shortlist_score(a,today,scoring),a.identity),reverse=True):
        if len(result) >= min(7,cfg['max_items']):
            break
        if not competitor_slot_available(item, result, cfg.get("max_competitor_items", 3)):
            continue
        if (item.identity in seen or not item.accepted or
                (item.date_evidence == 'recent_first_seen' and item.category not in {'行业', '资本'}) or
                item.relevance is None or effective_relevance(item, scoring) < 60
                or item.summary_kind != 'failed' or not canonical(item.url) or not item.title.strip()
                or state.sent(item) or state.deleted(item) or not item.in_window(
                    today, cfg['windows'], cfg.get('strict_event_freshness', False))
                or ranking_score(item,today,scoring) < cfg.get('minimum_recommendation_score', 45)
                or shortlist_score(item,today,scoring) <= 0):
            continue
        limit = cfg.get('max_category_items',3)
        if item.category == '学术':
            limit = min(limit,cfg.get('max_academic_items',3))
        if sum(a.category == item.category for a in result) >= limit:
            continue
        if any(sum(k in company_keys(a,scoring) for a in result) >= cfg.get('max_company_items',2)
               for k in company_keys(item,scoring)):
            continue
        item.summary = ''
        item.recommendation_score = ranking_score(item,today,scoring)
        result.append(item)
        seen.add(item.identity)
    return result


def short_text(text, limit=100):
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    sentences = re.split(r"(?<=[。！？!?])\s*|(?<!\d)\.(?!\d)\s*", text)
    chosen = ""
    for sentence in sentences:
        if len(chosen + sentence) <= limit:
            chosen += sentence
        else:
            break
    # Mark a source extract as an extract, not an invented full summary.
    return chosen or text[:limit-1].rstrip() + "…"


def boilerplate(text):
    return bool(re.search(r'门户网站.{0,30}栏目|栏目.{0,10}内容涵盖|当前位置[：:]|网站导航|点击查看全文|'
                          r'版权所有|免责声明[：:]|扫码关注|欢迎关注.{0,12}公众号|点击阅读原文', text or ''))


def usable_summary(text, title=""):
    text = re.sub(r"\s+", " ", text or "").strip()
    return (not boilerplate(text) and len(text) >= 12 and text != title.strip()
            and len(re.findall(r"[A-Za-z\u4e00-\u9fff]", text)) >= 8
            and text.casefold() not in {"doc", "pdf", "read more", "click here"}
            and not text.startswith('Abstract page for arXiv paper')
            and (not re.match(r"^[\d.+\-$]", text)
                 or bool(re.match(r"^20\d{2}(?:年\d{1,2}月\d{1,2}日|-\d{2}-\d{2})(?:[\s，,]|[\u4e00-\u9fff])", text))))


def display_summary(text, title=""):
    return usable_summary(text, title) and len(text) <= 100 and len(re.findall(r"[\u4e00-\u9fff]", text)) >= 6 and not text.endswith(("…", "..."))


def fit_summary(text, limit=100):
    """Deterministic final guard after the model has already tried compression."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    sentence = max((head.rfind(mark) for mark in "。！？!?"), default=-1)
    if sentence >= 40:
        return head[:sentence + 1].strip()
    clause = max((head.rfind(mark) for mark in "，,；;：:"), default=-1)
    if clause >= 50:
        return head[:clause].rstrip("，,；;：:、 ") + "。"
    return head[:limit - 1].rstrip("，,；;：:、。！？!? ") + "。"


def summarize(item, provider, state, today):
    version = '100-v6-undated-safety'
    item.capture_source()
    def claims_known_day(text):
        if item.date_evidence != 'recent_first_seen':
            return False
        first = item.first_reported[:10]
        try:
            from datetime import date
            known = date.fromisoformat(first)
            date_forms = (first, f'{known.year}年{known.month}月{known.day}日',
                          f'{known.month}月{known.day}日')
        except ValueError:
            date_forms = (first,) if first else ()
        return bool(re.search(r'今日|今天|当日|本日', text) or
                    any(form in text for form in date_forms))
    def subject_first(text):
        return item.subject + '：' + text if item.subject and not text.startswith(item.subject) else text
    if (display_summary(item.summary, item.title) and not claims_known_day(item.summary)
            and (item.summary_kind != 'ai' or item.summary_version == version)):
        front = subject_first(item.summary)
        if display_summary(front, item.title):
            if front != item.summary and item.summary_kind != 'ai':
                item.summary_kind = 'formatted'
            item.summary = front
            return
    source_summary = item.source_summary if usable_summary(item.source_summary, item.title) else ""
    paragraphs = (item.body or item.source_excerpt).splitlines()
    evidence = source_summary[:6000] or "\n".join(paragraphs[:4] + [p for p in paragraphs[4:] if match_rules("", "", p, item.matches)])[:6000]
    facts = {k:v for k,v in item.fact_quotes.items() if v in (item.body or item.source_excerpt)}
    if facts:
        evidence = ('目标事件事实：' + json.dumps(facts, ensure_ascii=False) + '\n' +
                    '\n'.join(p for p in paragraphs if not boilerplate(p)))[:6000]
    signature = digest(json.dumps([getattr(provider, 'model', ''), item.title, evidence, item.subject,
                                   item.date_evidence, item.published, item.first_reported], ensure_ascii=False))
    cache_key = "summary-v6:" + item.identity
    cached = state.get(cache_key)
    if (cached and cached.get("evidence") == signature and
            display_summary(cached.get("summary", ""), item.title) and
            not claims_known_day(cached["summary"])):
        record_reuse(provider, 'summary_hits')
        item.summary = cached["summary"]
        item.summary_kind = "ai"
        item.summary_version = version
        return
    if not usable_summary(evidence, item.title):
        item.summary = ""
        state.error(today, "摘要", QualityError("summary_insufficient_evidence"))
        return
    try:
        value = provider.chat('只根据原始材料写中文事实摘要，优先概括目标事件事实，忽略历史背景和导航文字，政策优先写具体措施及适用条件，摘要单独计算，含标点不超过100个字符；标题、日期、标签、来源与链接不计入。材料充分时目标70至100字。必须以subject指定的事件主体开头，再写动作和结果；不是以报道媒体开头。论文有机构/教授团队就写清；没有明确姓名不得猜测。subject为空时只使用证据中明确的主体。材料不足可更短，严禁扩写无依据的事实。保留重要数字和不确定性。区分报道日期与事件日期，历史政策解读须注明解读或回顾，不得写成刚发布，不随意使用今日。若publication_date为空，表示发布日期未知；first_seen仅是系统首次发现日期，绝不能写成当天发布。不要理由、评分或链接。返回 {"summary":"..."}。',
                              {"title": item.title, "evidence": evidence, 'subject': item.subject,
                               'publication_date': '' if item.date_evidence == 'recent_first_seen' else item.published,
                               'first_seen': item.first_reported if item.date_evidence == 'recent_first_seen' else ''})
        summary = value.get("summary")
        if isinstance(summary, str):
            summary = subject_first(summary.strip())
        if isinstance(summary, str) and len(summary.strip()) > 100:
            state.error(today, '摘要压缩重试', QualityError('summary_over_limit', characters=len(summary.strip())))
            value = provider.chat('根据原始证据压缩草稿。只保留证据支持的核心事实，不添加或推测。'
                                  '中文摘要含标点70至100字符，材料不足可更短。删去次要细节以确保不超过100字符。'
                                  '以subject事件主体开头，不猜测姓名。只返回 {"summary":"..."}。',
                                  {'title': item.title, 'evidence': evidence, 'draft': summary[:1000], 'subject': item.subject,
                                   'publication_date': '' if item.date_evidence == 'recent_first_seen' else item.published,
                                   'first_seen': item.first_reported if item.date_evidence == 'recent_first_seen' else ''})
            summary = value.get('summary')
        if isinstance(summary, str):
            summary = subject_first(summary.strip())
        if isinstance(summary, str) and len(summary) > 100:
            summary = fit_summary(summary)
        if isinstance(summary, str) and claims_known_day(summary):
            raise QualityError('undated_claims_discovery_day')
        if not isinstance(summary, str) or not display_summary(summary.strip(), item.title):
            raise QualityError("summary_invalid_or_over_100")
        item.summary = summary.strip()
        item.summary_kind = "ai"
        item.summary_version = version
        state.put(cache_key, {"summary": item.summary, "version": version, "evidence": signature, "day": today.isoformat()})
    except Exception as exc:
        state.error(today, "摘要", exc)
        fallback = fit_summary(source_summary) if source_summary else ''
        if display_summary(subject_first(fallback), item.title) and not claims_known_day(fallback):
            item.summary = subject_first(fallback)
            item.summary_kind = 'source'
        else:
            item.summary = ""
            item.summary_kind = "failed"


def compact_title(item, provider, state, today):
    """Rewrite long display headlines; preserve original titles for dedup/history.

    40 characters only triggers editing. It is not an output length limit and
    never shares the summary's 100-character budget.
    """
    if item.display_title:
        return
    if len(item.title) <= 40:
        item.display_title = item.title
        return
    key = "headline-v2:" + digest(json.dumps([getattr(provider, 'model', ''), item.title, item.summary]))
    cached = state.get(key)
    if cached and cached.get("title"):
        record_reuse(provider, 'headline_hits')
        item.display_title = cached["title"]
        return
    try:
        value = provider.chat(
            '将过长新闻标题改写为精炼、完整的中文标题，不按固定字数截断。保留主体、核心事件及必要限定，'
            '保留模拟、原型、计划、预告等限定，不得将应用介绍写成新品发布，不得新增事实、夸大效果或把历史研究写成新突破。去掉公文套话和不必要的编号。'
            '标题独立于摘要，100字限制仅用于摘要，不是标题加摘要。返回 {"title":"精简标题"}。',
            {"original_title": item.title, "summary": item.summary})
        title = value.get("title")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) >= len(item.title) or '\n' in title or title.endswith(('…', '...')):
            raise QualityError("headline_invalid")
        item.display_title = title.strip()
        state.put(key, {"title": item.display_title, "day": today.isoformat()})
    except Exception as exc:
        item.display_title = item.title
        state.error(today, "标题精简", exc)


def escape(text):
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", str(text)).replace("\n", " ")


def render(items, today, *, lookback_days=None):
    title = f"Brainsong Today | {today.isoformat()}"
    lines = [title, ""]
    visible = []
    for item in items:
        if competitor_slot_available(item, visible):
            visible.append(item)
        if len(visible) == 7:
            break
    for n, item in enumerate(visible, 1):
        if item.summary_kind == 'wechat_title':
            link = item.url.replace(')', '%29').replace('(', '%28')
            lines += [f"**{n}. [{escape(item.category)}] {escape(item.title)}**",
                      '推荐指数：' + star_text(item.recommendation_score if item.recommendation_score is not None else ranking_score(item, today)),
                      f"{escape(item.source)} · {item.published[:10]} · 标题线索 · 事件日期未核实",
                      f"[查看原文]({link})", ""]
            continue
        tags = "／".join(escape(t) for t in item.tags[:3])
        flag = " · 探索" if item.exploration else ""
        if lookback_days and not item.in_window(today, {item.category: lookback_days}, True):
            if item.major_backfill:
                flag += " · 重点补报"
            else:
                flag += " · 近7天补录" if item.in_window(today, {item.category: 7}, True) else " · 近30天补录"
        if item.disclosure_date:
            flag += ' · 首次披露 ' + item.disclosure_date
        if item.date_evidence == 'repository_created':
            flag += " · 仓库创建日"
        names = list(dict.fromkeys(s["name"] for s in item.sources))
        label = escape(item.competitor_event or item.category)
        lines += [f"**{n}. [{label}] {escape(item.display_title or item.title)}**",
                  '推荐指数：' + star_text(item.recommendation_score if item.recommendation_score is not None else ranking_score(item, today)),
                  f"{item.event_date or ('近期' if item.date_evidence == 'recent_first_seen' else item.published[:10])} · {tags}{flag}"]
        if item.summary:
            lines.append(escape(short_text(item.summary)))
        links = f"[原文]({item.url.replace(')', '%29').replace('(', '%28')})"
        if item.event_type == 'product' and item.product_url:
            links += f" [查看产品页]({item.product_url.replace(')', '%29').replace('(', '%28')})"
        lines += [f"（来源：{'、'.join(escape(n) for n in names[:5])}）{links}", ""]
    body = "\n".join(lines).strip()
    if len(body) > 18000:
        raise ValueError("简报超长，禁止静默截断")
    return title, body
