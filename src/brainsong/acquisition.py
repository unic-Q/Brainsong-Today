"""Cheap business-context gate before paid analysis; not a substitute for AI relevance."""
import re
from datetime import date
from dataclasses import replace
from urllib.parse import urlsplit
from .model import company_keys, source_factor

BRAIN_MODEL = re.compile(
    r'大?脑感知解码器|通用大?脑模型|大?脑基础模型|脑信号基础模型|神经基础模型|多模态脑信号模型|'
    r'(?<![a-z0-9])(?:brain perception decoder|universal brain model|(?:brain(?: activity)?|neural) foundation model|'
    r'foundation model for brain signal)s?(?![a-z0-9])', re.I)


def brain_model_context(text):
    return bool(BRAIN_MODEL.search(text) or (
        re.search(r'(?<![a-z0-9])(?:Meta FAIR|NeuroAI|UBM)(?![a-z0-9])', text, re.I)
        and re.search(r'脑模型|脑信号|脑活动|brain (?:model|signals?|activity|recordings?)\b', text, re.I)))


CORE = re.compile(r'脑机|脑电|神经数据|神经接口|耳周|耳部电极|干电极|生物电|神经反馈|\b(?:eeg|bci|ecog)\b|electroencephal|brain.computer|brain.machine|neural (?:data|signal|interface)|ear.eeg|neurofeedback|dry electrode', re.I)
AUDIO = re.compile(r'耳机|headphones?|headsets?|earbuds?', re.I)
GLASSES = re.compile(r'AI\s*眼镜|智能眼镜|脑电眼镜|眼电眼镜|\b(?:AI|smart|EEG|EOG)\s+glasses\b', re.I)
WEARABLE = re.compile(r'AI可穿戴|智能可穿戴|\bAI\s+wearables?\b', re.I)
BIOSIGNAL = re.compile(r'脑电|神经反馈|生理信号|生物电|认知|睡眠|情绪|\b(?:EEG|EOG|biosignal|neurofeedback)\b', re.I)
APPLICATION = re.compile(r'教育|课堂|教学|听觉训练|学习|睡眠|情绪|新品|发布|降噪|眼动|眼控|交互|视障|无障碍|education|classroom|learning|sleep|emotion|launch|release|noise.cancel|eye.tracking|interaction', re.I)
TARGET_APPLICATION = re.compile(
    r'教育|课堂|教学|听觉训练|学习|专注|注意力|睡眠|情绪|情感|认知|眼动|眼控|视障|无障碍|'
    r'education|classroom|learning|attention|sleep|emotion|affective|cognitive|'
    r'eye.tracking|accessib', re.I)
EVENT = re.compile(r'发布|新品|研发|融资|收购|并购|任命|聘|更新|研究|产品|平台|数据|设备|传感|launch|release|funding|rais|appoint|sdk|studio|update|data|sensor|research|product', re.I)


def business_signal_tier(item, cfg):
    """Rank the article's business evidence, not its feed position or publisher."""
    text = item.title + ' ' + (item.source_summary or item.summary)[:2000] + ' ' + item.body[:1000]
    if item.competitor_event or CORE.search(text) or brain_model_context(text):
        return 3
    if AUDIO.search(text) and TARGET_APPLICATION.search(text):
        return 2
    if re.search(r'AI眼镜|脑电眼镜|脑电耳机|教育耳机|学习耳机|AI耳机', item.title, re.I):
        return 2
    if GLASSES.search(text) and (APPLICATION.search(text) or EVENT.search(text)):
        return 2
    if WEARABLE.search(text) and BIOSIGNAL.search(text):
        return 2
    # Companies inferred by an earlier AI pass are not source evidence for a
    # later cheap gate; use the headline and source excerpt only.
    companies = company_keys(replace(item, companies=[]), cfg.get('scoring', {}))
    broad = {name.casefold() for name in cfg.get('acquisition', {}).get('broad_company_names', [])}
    ambiguous = {name.casefold() for name in cfg.get('acquisition', {}).get(
        'ambiguous_company_names', [])}
    if companies - broad - ambiguous and EVENT.search(text):
        return 2
    if companies & ambiguous and EVENT.search(text):
        host = (urlsplit(item.url).hostname or '').lower()
        domains = cfg.get('acquisition', {}).get('ambiguous_company_domains', {})
        official = any(company.casefold() in companies and
                       any(host == domain or host.endswith('.' + domain)
                           for domain in hosts)
                       for company, hosts in domains.items())
        distinctive = any(name.casefold() in item.title.casefold()
                          for name in cfg.get('acquisition', {}).get('distinct_company_names', []))
        if official or distinctive:
            return 2
    # Exploration requires an explicit adjacent application, never merely a new name.
    if (item.exploration and re.search(r'可穿戴|wearable', text, re.I)
            and re.search(r'生物传感|柔性|睡眠|情绪|生理|biosens|flexible|sleep|emotion|physiolog', text, re.I)):
        return 1
    return 0


def business_context(item, cfg):
    return business_signal_tier(item, cfg) > 0


def source_priority(item, cfg):
    # Pre-analysis source_kind has not been verified; use domain reputation only.
    return source_factor(replace(item, source_kind='secondary'), cfg.get('scoring', {}))


def date_priority(item):
    try:
        return date.fromisoformat((item.first_reported or item.published)[:10]).toordinal()
    except ValueError:
        return 0


def estimated_relevance(item, cfg):
    """Cheap editable acquisition hints; AI still makes the actual admission decision."""
    text = item.title + ' ' + (item.source_summary or item.summary)[:2000]
    for hint in cfg.get('acquisition', {}).get('priority_hints', []):
        if all(re.search(pattern, text, re.I) for pattern in hint['all']):
            return hint['score']
    if brain_model_context(text):
        return 90
    return max((r['weight'] for r in item.matches), default=20)
