"""Volcengine Doubao Search Custom, web results only (no generated summary)."""
from datetime import datetime, timedelta, timezone
import re

import httpx

ENGINE = 'doubao_custom'
ENDPOINT = 'https://open.feedcoopapi.com/search_api/web_search'
WINDOWS = {'oneDay': 'OneDay', 'oneWeek': 'OneWeek', 'oneMonth': 'OneMonth', '': ''}
BEIJING = timezone(timedelta(hours=8))


class SearchError(RuntimeError):
    """Never include the response body, request headers or a credential."""


class QuotaExhausted(SearchError):
    """Only explicit quota responses may trigger a second, budgeted attempt."""


def publication(value):
    if isinstance(value, str) and value:
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo:
                stamp = stamp.astimezone(BEIJING)
            return stamp.date().isoformat()
        except ValueError:
            pass
    return ''


def search(provider, query, domain, recency, *, discovery=False):
    key = provider.fallback_search_key if provider.search_slot == 'fallback' else provider.search_key
    if not key:
        provider.search_overdue = True
        raise SearchError('未配置 DOUBAO_SEARCH_API_KEY')
    payload = {'Query': query[:70], 'SearchType': 'web', 'Count': 10, 'Filter': {'NeedUrl': True}}
    if discovery:
        if domain or getattr(getattr(provider, 'router', None), 'open_request', None) != (query, recency):
            raise ValueError('开放搜索未获路由授权')
    else:
        if not domain or not re.fullmatch(r'[a-z0-9.-]+', domain) or not hasattr(provider, 'router'):
            raise ValueError('豆包搜索只允许已注册域名')
        payload['Filter']['Sites'] = domain
    if WINDOWS[recency]:
        payload['TimeRange'] = WINDOWS[recency]
    provider.calls['search'] += 1
    if provider.progress:
        provider.progress('API search start', engine=ENGINE, call=provider.calls['search'])
    try:
        response = provider.client.post(
            ENDPOINT, headers={'Authorization': 'Bearer ' + key},
            json=payload, follow_redirects=False, timeout=25)
    except httpx.HTTPError:
        provider.diagnostics.append({'endpoint':'search','engine':ENGINE,'code':'network'})
        raise SearchError('豆包搜索连接失败') from None
    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    metadata = data.get('ResponseMetadata') or {}
    error = metadata.get('Error') if isinstance(metadata, dict) else None
    result = data.get('Result')
    rows = result.get('WebResults') if isinstance(result, dict) else None
    if rows is None and isinstance(result, dict) and result.get('ResultCount') == 0:
        rows = []
    if not response.is_success or error or not isinstance(rows, list):
        raw_code = str(error.get('Code', '')) if isinstance(error, dict) else ''
        code = raw_code if re.fullmatch(r'[A-Za-z0-9_.-]{1,48}', raw_code) else 'invalid_response'
        if code in (provider.search_key, provider.fallback_search_key, provider.key):
            code = 'invalid_response'
        provider.diagnostics.append(dict(endpoint='search', engine=ENGINE, http=response.status_code, code=code))
        if code in ('10406', '10412') and response.status_code in (200, 400, 403, 429):
            provider.search_overdue = True
            raise QuotaExhausted(code)
        if response.status_code < 500:
            provider.search_overdue = True
        raise SearchError('豆包搜索返回错误')
    return [dict(title=str(row.get('Title') or ''), link=str(row.get('Url') or ''),
                 media=str(row.get('SiteName') or ''),
                 publish_date=publication(row.get('PublishTime')),
                 content=str(row.get('Summary') or row.get('Snippet') or row.get('Content') or '')[:2000])
            for row in rows if isinstance(row, dict)]
