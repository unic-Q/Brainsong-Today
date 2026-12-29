"""Identify watchlist events from publisher text before candidate selection."""
import re
import unicodedata
from functools import lru_cache
from urllib.parse import urlsplit


def brand_queries(company, cfg):
    """Keep whole aliases within the provider's 70-character limit."""
    names = cfg.get('competitor_search_names', {}).get(company, cfg['competitors'][company])
    queries, query = [], ''
    for name in dict.fromkeys(names):
        term = f'"{name}"'
        if len(term) > 70:
            raise ValueError(f'竞品搜索词过长 {name}')
        if query and len(query + ' OR ' + term) > 70:
            queries.append(query)
            query = ''
        query = query + ' OR ' + term if query else term
    if query:
        queries.append(query)
    return queries


def competitor_queries(company, cfg, today):
    queries = brand_queries(company, cfg)
    supplement = cfg.get('competitor_supplement_queries', {}).get(company)
    if supplement:
        queries.append(supplement)
    # Stagger publishers across brands so each run samples multiple outlets.
    for group in cfg.get('competitor_press', []):
        if company in group['terms'] and group['domains']:
            offset = list(group['terms']).index(company)
            domain = group['domains'][(today.toordinal() + offset) % len(group['domains'])]
            queries.append(f"site:{domain} {group['terms'][company]}")
    return list(dict.fromkeys(queries))


@lru_cache(maxsize=256)
def alias_pattern(names):
    # Latin brand names need word boundaries. A Chinese name can touch a model number.
    def bounded(name):
        left = r'(?<![a-z0-9])' if name[0].isascii() else ''
        right = r'(?![a-z0-9])' if name[-1].isascii() else ''
        return left + re.escape(name) + right
    return re.compile('|'.join(bounded(name) for name in names if name) or r'(?!)', re.I)


# Registration must concern a device or trial, never a user account or trade fair.
MILESTONE = re.compile(
    r'(?:取得|拿到|获得|获发|获颁|获准|通过|完成|提交|申请|获).{0,12}'
    r'(?:[一二三123ⅠⅡⅢI]{1,3}类(?:医疗器械)?(?:注册)?证|医疗器械注册|注册证|注册批件|上市许可|CE认证|FDA认证)|'
    r'(?:医疗器械|器械产品|NMPA|FDA|临床试验).{0,8}注册(?:成功|完成|获准|获批|申请|受理|证|登记)|'
    r'(?:注册申请|上市申请)(?:正式|已|获得|获|被)?(?:受理|批准|通过)|'
    r'(?:注册获批|通过注册审评|获准注册|完成产品注册|产品注册成功)|'
    r'(?:临床(?:试验|研究|验证|评价)?|人体试验).{0,10}(?:进展|入组|首例|启动|完成|获准|结果|数据公布|里程碑)|'
    r'(?:启动|开展|完成|进入|获准|批准|注册).{0,8}(?:临床试验|临床研究|临床验证|人体试验)|'
    r'首(?:例|位|名)(?:受试者|患者|病人|人体)?.{0,10}(?:植入|入组|手术)|'
    r'\b(?:FDA[- ](?:cleared|approved)|CE mark(?:ing)?|medical device registration|'
    r'first (?:human implant|surgery|patient|participant|subject) (?:in|of|enrolled|implanted|treated)|'
    r'(?:starts?|initiates?|completes?|begins?|launches?|registers?|started|initiated|completed|began|registered)'
    r' (?:\w+ ){0,4}(?:clinical trial|clinical study|human trial|patient enrollment)|'
    r'(?:clinical (?:trial|study)|human trial) (?:results|progress|milestone|enrollment|registration))\b',
    re.I)


def event_kind(text):
    if re.search(r'融资融券|融资余额|融资买入|融资净偿还|融资净买入|融资盘|融资客|融资交易|融资偿还|融券余额|股价涨跌', text):
        return ''
    if re.search(r'融资|获投|基金投资|投资接手|投资入股|股权投资|战略投资|并购|收购|募资|完成.*轮投资|'
                 r'\b(?:funding|financing|acquires?|acquired|acquisition|raised|raises|series [a-e])\b', text, re.I):
        return '融资与并购'
    release = re.search(r'发布|推出|开源|开放|升级|更新|首发|上线|release|launch|unveil|open.source|introduc|debuts?|rolls? out', text, re.I)
    if re.search(r'训练.{0,24}模型|模型.{0,10}预训练|train(?:s|ed|ing)? .{0,40}model', text, re.I):
        return '模型动态'
    if release and re.search(r'模型|权重|\bmodels?\b|Omni-?EEG|Dcode\.AI|\bAxon\b', text, re.I):
        return '模型动态'
    if (re.search(r'新品|发货|预售|开售|定价|订阅|降价|新版|升级|推出|上市发售|正式上市|'
                  r'launch|shipping|pre.order|pricing|rollout|new features|product update|now available', text, re.I)
            or release and re.search(r'产品|耳机|头环|眼镜|设备|硬件|软件|平台|固件|功能|SDK|API|headband|headset|headphones?|firmware|device|app\b', text, re.I)):
        return '产品动态'
    if release or MILESTONE.search(text) or re.search(r'宣布|合作|签约|亮相|入选|试点|获批|落地|任命|获证|路演|参展|授权|'
                            r'\bpartners? with|partnership|announc|approval|appoint|collaborat|licensing|clearance', text, re.I):
        return '公司新闻'
    return ''


def low_signal_title(title):
    return bool(re.search(
        r'涨停|跌停|龙虎榜|股价|股市复盘|主力资金|概念股|逆势大涨|今日行情|个股点评|融资余额|'
        r'财经早报|财经早餐|盘前情报|盘前必读|实时行情|要闻盘点|资讯\d{2,4}月\d{1,2}日|'
        r'安装教程|安装指南|环境搭建|搭建.{0,20}环境|从零搭建|使用教程|入门教程|'
        r'how to (?:install|set up)|installation (?:guide|tutorial)|stock (?:price|rally)',
        title, re.I))


def competitor_event(item, cfg):
    host = (urlsplit(item.url).hostname or '').lower().rstrip('.')
    title = unicodedata.normalize('NFKC', item.title)
    if low_signal_title(title):
        return ''
    evidence = item.source_summary or item.summary or (item.body if item.content_verified else '')
    summary = unicodedata.normalize('NFKC', evidence[:1000])
    # Prefer the headline over historical context and lists of rival products.
    sentences = re.split(r'[。！？!?；;\n]|(?<=\.)\s+', summary)
    for index, text in enumerate([title, *sentences]):
        kind = event_kind(text)
        if not kind:
            continue
        matches = []
        for company, aliases in cfg.get('competitors', {}).items():
            domain = cfg.get('competitor_domains', {}).get(company, '')
            official = domain and (host == domain or host.endswith('.' + domain))
            pattern = alias_pattern(tuple(aliases))
            match = pattern.search(text)
            # A headline may omit the subject identified at the start of the lead.
            lead_subject = not index and pattern.match(summary.lstrip())
            continuation = index == 1 and pattern.search(title) and re.match(
                r'^(该公司|该企业|其|公司|今日|近日|宣布|发布|推出|完成|it |the company )', text.strip(), re.I)
            if not (match or official or lead_subject or continuation):
                continue
            context = title + ' ' + (text if index else summary[:200])
            if company == 'Muse' and not official and not re.search(
                    r'InteraXon|Muse S Athena|脑电|EEG|neurofeedback|brain.sensing', context, re.I):
                continue
            if company == '岩山科技' and not re.search(
                    r'岩思类脑|脑电|脑机|EEG|LumiMind|LumiSleep', context, re.I):
                continue
            if match and index and not official:
                if re.search(r'(?:兼容|支持|适配|可配合|例如|如|compatible with|works with)\s*$',
                             text[:match.start()], re.I):
                    continue
                # An unrelated action far away in a long snippet is weak evidence.
                local = text[max(0, match.start()-100):match.end()+120]
                if event_kind(local) != kind:
                    continue
            matches.append((0 if official else 1, match.start() if match else len(text), company))
        if matches:
            return f'竞品·{min(matches)[2]}·{kind}'
    return ''
