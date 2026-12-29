from datetime import date
import json
from pathlib import Path
import sqlite3
import httpx
import pytest

from brainsong import doubao
from brainsong.pipeline import load
from brainsong.provider import OfficialGLM, CHAT
from brainsong.routing import Router
from brainsong.search_log import log, session

DAY = date(2026, 12, 22)


def test_evaluation_combines_pilot_and_main_trace(tmp_path):
    from tools.search_evaluation import evaluate
    pilot, main = tmp_path/'pilot.jsonl', tmp_path/'main.jsonl'
    def write(path, *rows):
        path.write_text(''.join(json.dumps(row, ensure_ascii=False)+'\n' for row in rows), encoding='utf8')
    start = dict(event='run_start',day=str(DAY))
    write(pilot, start,
          dict(event='query_start',query_id='a',channel='doubao_custom',domain='example.org',topic='核心',effective_query='EEG'),
          dict(event='result',query_id='a',link='https://example.org/a',id='1',content='a\u2028b\u2029c'))
    write(main, start, dict(event='candidate',id='1',reason='parsed',title='EEG'))
    requests = evaluate(main, pilot, pilot)['requests']
    assert len(requests)==1 and requests[0]['admitted']==1
    write(main,dict(start,day='2026-12-23'))
    with pytest.raises(ValueError):
        evaluate(main,pilot)


def router(monkeypatch, reply, key="offline-doubao", *, db=None, day=DAY, backup=""):
    cfg, _, sites = load(Path(__file__).resolve().parents[1])
    assert cfg['routing']['engine'] == 'doubao_custom'
    monkeypatch.setenv('DOUBAO_SEARCH_API_KEY', key)
    monkeypatch.setenv('DOUBAO_SEARCH_FALLBACK_API_KEY', backup)
    client = httpx.Client(transport=httpx.MockTransport(reply))
    return Router(OfficialGLM('offline-chat',client=client),cfg,sites,day,db or sqlite3.connect(':memory:'))


def test_custom_contract_and_separate_keys(monkeypatch,tmp_path):
    def reply(request):
        if str(request.url)==CHAT:
            assert request.headers['Authorization']=='Bearer offline-chat'
            return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{"ok":true}'}}]})
        assert str(request.url)==doubao.ENDPOINT
        assert request.headers['Authorization']=='Bearer offline-doubao'
        data=json.loads(request.content)
        assert data==dict(Query='脑机接口',SearchType='web',Count=10,TimeRange='OneWeek',
                          Filter=dict(Sites='bciwiki.com',NeedUrl=True))
        rows=[dict(Title='脑机接口新品',Url='https://bciwiki.com/item/42',SiteName='脑机百科',
                   PublishTime='2026-12-20T19:30:00Z',Snippet='信息摘要',Summary='相关正文'),
              dict(Title='其他',Url='https://bciwiki.com.invalid/post',Snippet='offline-doubao')]
        return httpx.Response(200,json={'Result':{'WebResults':rows,'ResultCount':2}})
    r=router(monkeypatch,reply)
    with session(tmp_path,DAY,'offline-chat') as path:
        results=r.lookup('核心','国内','bciwiki','脑机接口')
        assert len(results)==1
        assert results[0]['content']=='相关正文'
        assert results[0]['publish_date']=='2026-12-21'
        assert r.provider.chat('test',{})=={'ok':True}
    log=path.read_text(encoding='utf8')
    assert 'offline-doubao' not in log and 'doubao_custom' in log
    assert r.provider.calls==dict(search=1,chat=1)


@pytest.mark.parametrize("code,body",[(401,{}),(200,{'ResponseMetadata':{'Error':{'Code':'AccessDenied'}}}),
                                      (200,{'Result':{}}),(307,{})])
def test_fatal_error_stops_without_fallback(monkeypatch,code,body):
    def reply(req):
        assert str(req.url)==doubao.ENDPOINT
        return httpx.Response(code,json=body,headers={'Location':'https://invalid.example/'})
    r=router(monkeypatch,reply,backup='offline-backup')
    assert not r.lookup('核心','国内','bciwiki','脑机接口')
    assert not r.lookup('核心','国内','bciwiki','脑电')
    assert r.provider.calls['search']==1 and r.provider.search_overdue
    assert r.provider.diagnostics[0]['http']==code


def test_no_key_never_sends_chat_credentials(monkeypatch):
    r=router(monkeypatch,lambda req:pytest.fail('unexpected API'),key='')
    assert not r.lookup('核心','国内','bciwiki','脑机接口')
    assert not r.spent()
    assert not r.provider.calls['search']


def test_zero_valid_and_only_registered(monkeypatch):
    r=router(monkeypatch,lambda req:httpx.Response(200,json={'Result':{'ResultCount':0}}))
    assert not r.lookup('核心','国内','bciwiki','脑机接口')
    assert not r.provider.search_overdue
    with pytest.raises(ValueError):
        r.provider.search('脑电',domain='unknown.example')


def quota(code='10406'):
    return httpx.Response(200, json={'ResponseMetadata': {'Error': {'Code': code}}})


def test_quota_retry_is_counted_masked_and_reset_next_month(monkeypatch, tmp_path):
    calls = []
    def reply(req):
        calls.append((req.headers['Authorization'], req.content))
        if len(calls) == 1:
            return quota()
        return httpx.Response(200, json={'Result': {'WebResults': [
            {'Url':'https://bciwiki.com/post', 'Title':'脑电', 'Summary':'脑电研究'}]}})
    db = sqlite3.connect(tmp_path/'ledger.db')
    r = router(monkeypatch, reply, db=db, backup='offline-backup')
    with session(tmp_path, DAY) as path:
        log('mask_test', text='offline-backup offline-doubao')
        assert r.lookup('核心','国内','bciwiki','脑机接口')
    assert r.spent() == {'核心': 2} and r.provider.calls['search'] == 2
    assert calls[0][1] == calls[1][1]
    raw = path.read_text(encoding='utf8')
    assert 'offline-backup' not in raw and 'offline-doubao' not in raw
    events = [json.loads(line) for line in raw.splitlines()]
    assert [e['key_slot'] for e in events if e['event']=='query_start'] == ['primary','fallback']
    assert [e['status'] for e in events if e['event']=='query_end'] == ['failed','ok']
    db.close()
    with sqlite3.connect(tmp_path/'ledger.db') as db:
        for day, term in [(DAY,'同日补跑'), (date(2026,12,31),'脑电融资'), (date(2027,1,1),'脑机接口新品')]:
            current = router(monkeypatch, reply, db=db, day=day, backup='offline-backup')
            assert current.lookup('核心','国内','bciwiki',term)
    assert [key for key, _ in calls] == ['Bearer offline-doubao'] + ['Bearer offline-backup']*3 + ['Bearer offline-doubao']


@pytest.mark.parametrize('backup,attempts', [('',1), ('offline-doubao',1), ('offline-backup',2)])
def test_no_repeated_switch_or_chat_key(monkeypatch, backup, attempts):
    calls = []
    def reply(req):
        calls.append(req.headers['Authorization'])
        return quota('10406' if len(calls)==1 else '10412')
    r = router(monkeypatch, reply, backup=backup)
    assert not r.lookup('核心','国内','bciwiki','脑电')
    assert not r.lookup('核心','国内','bciwiki','其他')
    assert r.provider.search_overdue
    assert calls == ['Bearer offline-doubao','Bearer offline-backup'][:attempts]
    assert r.spent() == {'核心': attempts}
    assert 'bciwiki' not in r.failed


@pytest.mark.parametrize('status', [200, 429, 503])
def test_empty_results_and_transient_errors_never_spend_backup(monkeypatch, status):
    def reply(req):
        return httpx.Response(status, json={'Result': {'WebResults': []}})
    r = router(monkeypatch, reply, backup='offline-backup')
    assert not r.lookup('核心','国内','bciwiki','脑电')
    assert r.spent() == {'核心':1} and r.provider.search_slot == 'primary'
    assert not r.history('doubao:primary_quota')


def test_quota_does_not_exceed_last_daily_slot(monkeypatch):
    r = router(monkeypatch, lambda req: quota(), backup='offline-backup')
    for bucket, limit in r.plan['limits'].items():
        for _ in range(limit - int(bucket == '核心')):
            assert r.reserve(bucket,'国内')
    assert not r.lookup('核心','国内','bciwiki','脑机接口')
    assert r.provider.calls['search'] == 1
    assert sum(r.spent().values()) == 75
    assert not r.reserve('核心','国内')


def test_open_search_retry_keeps_filter_and_resets_daily_package_error(monkeypatch):
    from brainsong.discovery import search_rows
    calls = []
    def reply(req):
        calls.append((req.headers['Authorization'],json.loads(req.content)))
        return quota('10412') if len(calls)==1 else httpx.Response(200,json={'Result':{'WebResults':[]}})
    r = router(monkeypatch, reply, backup='offline-backup')
    assert search_rows(r,'国内','脑电 融资') == ([],False)
    assert search_rows(r,'国内','脑电 融资') == ([],True)
    assert calls[0][1] == calls[1][1] and 'Sites' not in calls[1][1]['Filter']
    assert r.open_request is None and r.spent() == {'开放发现':2}
    tomorrow = router(monkeypatch, reply, db=r.db, day=date(2026,12,23), backup='offline-backup')
    assert tomorrow.provider.search_slot == 'primary'
