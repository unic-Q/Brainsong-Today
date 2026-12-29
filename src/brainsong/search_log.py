"""Append-only search diagnostics. Record public result fields, never HTTP payloads."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from urllib.parse import quote, quote_plus
import json
import os
import re
from time import monotonic
from uuid import uuid4

from .model import canonical, digest


_current = ContextVar("search_journal", default=None)
_query = ContextVar("search_query_id", default=None)
_credentials = re.compile(
    r'(?i)(?:https?://[^/\s?#]*@|https?://open\.feishu\.cn/open-apis/bot/[^?\s]+|'
    r'(?:authorization|cookie)\s*:\s*[^\r\n]*|'
    r'(?:bearer\s+|(?:\b(?:authorization|cookie|password|secret|token|key|sign|signature|'
    r'auth|session|sessionid|ticket|pass_ticket|access_token|auth_token|api[_-]?key|'
    r'x-amz-signature|x-amz-credential|uin|wxtoken|appmsg_token))\s*(?:=|:|%3D)\s*)[^\s&#]+)')


def _clean(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, '[redacted]')
        return _credentials.sub('[redacted]', value)
    if isinstance(value, dict):
        return {k: _clean(v, secrets) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_clean(v, secrets) for v in value]
    return value if value is None or type(value) in (int, float, bool) else None


@contextmanager
def session(root, today, key='', **options):
    directory = root / 'logs' / 'search' / today.isoformat()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (datetime.now().strftime('%H%M%S-%f-') + uuid4().hex[:10] + '.jsonl')
    secrets = [key] + [os.getenv(k) for k in ('ZHIPU_API_KEY', 'REPO_LLM_API_KEY', 'FEISHU_WEBHOOK',
                                              'DOUBAO_SEARCH_API_KEY', 'DOUBAO_SEARCH_FALLBACK_API_KEY')]
    with path.open('x', encoding='utf-8', errors='backslashreplace', buffering=1) as stream:
        masks = {variant for s in secrets if s for variant in (s, quote(s, safe=''), quote_plus(s))}
        token = _current.set((stream, sorted(masks, key=len, reverse=True)))
        try:
            log('run_start', day=today.isoformat(), **options)
            yield path
        except BaseException as exc:
            log('run_end', status='failed', error=type(exc).__name__)
            raise
        else:
            log('run_end', status='ok')
        finally:
            _current.reset(token)


def log(event, **fields):
    current = _current.get()
    if current is None:
        return
    stream, secrets = current
    row = dict(time=datetime.now().astimezone().isoformat(timespec='milliseconds'), event=event)
    if _query.get():
        row['query_id'] = _query.get()
    row.update(_clean(fields, secrets))
    stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')


def candidate(item, reason, **extra):
    if _current.get() is None:
        return
    log('candidate', reason=reason, id=item.identity, title=item.title, url=item.url,
        source=item.source, category=item.category, published=item.published,
        date_evidence=item.date_evidence, event_date=item.event_date, relevance=item.relevance,
        rules=[r.get('id') for r in item.matches], **extra)


@contextmanager
def request(channel, **params):
    token = _query.set(uuid4().hex[:12])
    start = monotonic()
    result = {}
    try:
        log('query_start', channel=channel, **params)
        yield result
    except BaseException as exc:
        result.update(status='failed', error=type(exc).__name__)
        response = getattr(exc, 'response', None)
        if isinstance(getattr(response, 'status_code', None), int):
            result['http'] = response.status_code
        raise
    else:
        result['status'] = 'ok'
    finally:
        try:
            log('query_end', channel=channel, elapsed_ms=round((monotonic()-start)*1000), **result)
        finally:
            _query.reset(token)


def result_id(link):
    try:
        url = canonical(str(link))
    except ValueError:
        return ''
    if url.startswith("http://mp.weixin.qq.com/s?"):
        url = "https:" + url[5:]
    return digest(url) if url else ''


def web_search(provider, query, domain='', recency='oneMonth', *, topic, cache=None, cache_key=None,
               registered=False, region='', source='', discovery=False):
    """Trace both the direction cache and OfficialGLM's transmitted-parameter cache."""
    if not registered and getattr(provider, 'router', None) is not None:
        return provider.router.extra(query, domain, topic, recency)
    with request(getattr(provider, 'engine', 'search_pro'), topic=topic, query=query, effective_query=query[:70],
                 region=region, source=source, discovery=discovery,
                 key_slot=getattr(provider, 'search_slot', 'primary'),
                 domain=domain, recency=recency, count=10,
                 content_size='snippet' if getattr(provider,'engine','')=='doubao_custom' else 'medium') as outcome:
        savings = getattr(provider, 'savings', {})
        hits = savings.get('search_hits', 0)
        diagnostics = getattr(provider, 'diagnostics', [])
        before = len(diagnostics)
        if cache is not None and cache_key in cache:
            rows = cache[cache_key]
            outcome['cache'] = 'direction'
        else:
            outcome['cache'] = 'miss'
            if getattr(provider, 'search_overdue', False):
                outcome.update(skipped=True, code='1113')
            try:
                options = {'domain': domain} if domain else {}
                if discovery:
                    options['discovery'] = True
                rows = provider.search(query, recency=recency, **options)
            except Exception:
                if len(diagnostics) > before:
                    code = diagnostics[-1].get('code', '')
                    if diagnostics[-1].get('engine')=='doubao_custom':
                        outcome['http'] = diagnostics[-1].get('http')
                        outcome['code'] = code
                    elif re.fullmatch(r'[0-9]{1,8}', str(code)):
                        outcome['code'] = str(code)
                raise
            if savings.get('search_hits', 0) > hits:
                outcome['cache'] = 'provider'
            if cache is not None:
                cache[cache_key] = rows
        outcome['results'] = len(rows)
        for rank, row in enumerate(rows, 1):
            if isinstance(row, dict):
                fields = ('title', 'link', 'media', 'publish_date', 'content')
                metadata = {k: row[k] for k in fields if isinstance(row.get(k), (str, float, int))}
                log('result', rank=rank, id=result_id(metadata.get('link', '')), **metadata)
            else:
                log('invalid_result', rank=rank)
        return rows
