from datetime import date
from pathlib import Path
import sqlite3

import httpx
import pytest
from brainsong.routing import Router, MAX, WX
from brainsong.pipeline import load
from brainsong.provider import OfficialGLM
from brainsong.search_log import web_search
from brainsong.model import Article
from brainsong.collect import Reader

ROOT=Path(__file__).resolve().parents[1]
DAY=date(2026,12,21)

def setup(rows=(),db=None):
    cfg,policy,sites=load(ROOT)
    cfg['routing']['engine']='search_std'  # compatibility with the original adapter
    requests=[]
    def reply(request):
        import json
        requests.append(json.loads(request.content))
        return httpx.Response(200,json={'search_result':list(rows)})
    provider=OfficialGLM('offline',client=httpx.Client(transport=httpx.MockTransport(reply)))
    return Router(provider,cfg,sites,DAY,db or sqlite3.connect(':memory:')),policy,requests

def test_daily_caps_language_and_registry():
    router,p,requests=setup()
    router.discover(p['rules'],p['exclude'])
    assert len(requests)==63
    assert router.spent()==dict(router.calls)
    assert sum('search_domain_filter' not in r for r in requests)==16
    assert all(r['search_engine']=='search_std' and
               ('search_domain_filter' not in r or r['search_domain_filter'] in router.allow|{WX}) for r in requests)
    assert all(r['search_recency_filter']!='oneDay' for r in requests)
    assert sum(r.get('search_domain_filter')==WX for r in requests)*100<=15*len(requests)
    for k in MAX:
        assert router.calls[k]<=MAX[k]
    assert web_search(router.provider,'brain','unknown.test',topic='产品页')==[]
    assert router.lookup('核心','海外','neurotech','混合 EEG')==[]
    for i in range(10):
        web_search(router.provider,'EEG test '+str(i),topic='test')
    assert len(requests)<=75
    other,_,again=setup(db=router.db)
    other.discover(p['rules'],p['exclude'])
    assert len(again)==0
    assert sum(other.spent().values())==len(requests)

def test_foreign_result_and_retry():
    router,_,requests=setup([dict(title='EEG',link='https://wrong.test/news'),
                              dict(title='EEG',link='https://techcrunch.com.evil.test/'),
                              dict(title='EEG',link='https://techcrunch.com/news')])
    result=router.lookup('核心','海外','techcrunch','EEG')
    assert len(result)==1
    second,_,calls=setup(db=router.db)
    assert second.lookup('核心','海外','techcrunch','EEG')==result
    assert calls==[]
    reader=Reader()
    reader.permits=router.permits
    with pytest.raises(ValueError,match='信源库'):
        reader.raw('https://not-registered.test/')
    reader.client.close()

def test_private_budget_failure_and_wx_cap():
    router,policy,_=setup()
    assert not router.reserve('机动','微信')
    for i in range(6):
        assert router.reserve('核心','海外')
    assert router.reserve('机动','微信')
    assert not router.reserve('机动','微信')
    assert router.spent()['机动']==1
    router.provider.search_overdue=True
    for i in range(7):
        router.unique.add(str(i))
        link='https://mp.weixin.qq.com/s?__biz=MzA3MzI4MjgzMw==&mid=123&idx='+str(i)+'&sn='+'a'*32
        router.queue_wx(Article('研究团队正式发布新一代脑电大模型',link,str(DAY),'机器之心',date_evidence='search'))
    router.discover(policy['rules'],policy['exclude'])
    assert len(router.wx)==1

def test_origin_feedback_and_failover():
    router,p,requests=setup()
    router.direct(router.sites['meta-repos'],[],'HTTPStatusError')
    router.record('term:techcrunch:EEG',empty=3)
    router.target('核心','海外',['techcrunch','spectrum'],'EEG',protected=True)
    assert requests[0]['search_domain_filter']=='spectrum.ieee.org'
    router.discover(p['rules'],p['exclude'])
    assert any(r['search_query']=='Meta EEG' for r in requests)

def test_charge_1113_stops_requests():
    router,p,requests=setup()
    def fail(request):
        requests.append(1)
        return httpx.Response(429,json={'error':{'code':'1113'}})
    router.provider.client=httpx.Client(transport=httpx.MockTransport(fail))
    router.discover(p['rules'],p['exclude'])
    assert len(requests)==router.provider.calls['search']==1
    assert router.provider.search_overdue


def test_feedback_uses_read_attempts_only():
    router,_,_=setup()
    rows=[Article('EEG study '+str(i),'https://techcrunch.com/'+str(i),str(DAY),'TechCrunch') for i in range(10)]
    router.direct(router.sites['techcrunch'],rows)
    router.reads[rows[0].identity]=False
    router.feedback({},[])
    assert router.history('site:techcrunch')['bad']==1
    assert router.rank('techcrunch','EEG')>router.rank('spectrum','EEG')


def test_pubmed_citation_not_incidental_date():
    from brainsong.collect import parse_listing
    spec = dict(id='pubmed', name='PubMed', url='https://pubmed.ncbi.nlm.nih.gov/',
                links='a.docsum-title', container='article')
    html = """<article><a class="docsum-title" href="/101/">EEG foundation model</a>
      <span class="docsum-journal-citation">Brain. 2026 Dec 19; 85:1</span>
      <p>Enrolment started 2024-01-01</p></article>"""
    assert parse_listing(html, spec)[0].published == '2026-12-19'
    assert not parse_listing(html.replace(' Dec 19',' Dec'),spec)[0].published


def test_prune_preserves_registered_release_but_not_expired_ordinary():
    from brainsong.major import ReleaseWatch
    from brainsong.state import State
    cfg,_,_=load(ROOT)
    db=State(':memory:')
    repo=Article('Meta 新建代码仓库 universal brain','https://github.com/facebookresearch/universal-brain',
                 '2026-12-09','Meta',summary='Universal Brain Model for EEG',date_evidence='repository_created')
    normal=Article('一般资讯','https://example.com/article','2026-12-09','媒体')
    db.save(repo)
    db.save(normal)
    db.prune(DAY,3,release_watch=ReleaseWatch(cfg,DAY))
    assert db.cached(repo) and not db.deleted(repo)
    assert db.deleted(normal)
    db.close()


def test_rolling_search_budget_and_exploration():
    from brainsong import yield_stats
    from datetime import timedelta
    router, policy, _ = setup()
    row = dict(site='techcrunch',term='EEG',bucket='核心',status='ok',
               fresh=2,first_approved=1,first_verified=1,first_sent=1)
    yield_stats.save(router.db,str(DAY-timedelta(days=1)),[row,dict(row,cached=True)])
    yield_stats.save(router.db,str(DAY-timedelta(days=31)),[row])
    router,policy,_ = setup(db=router.db)
    assert router.site_history['techcrunch'] == (1,2,1,1,1)
    assert router.rank('techcrunch','EEG') < router.rank('spectrum','EEG')
    router.discover(policy['rules'],policy['exclude'])
    assert len(router.explored)==7
    assert sum(site=='open' for site,term in router.explored)==4


def test_request_attribution_and_no_fake_delivery(tmp_path):
    import json
    from brainsong import yield_stats
    a=Article('EEG','https://example.org/news',str(DAY),'test')
    path=tmp_path/'events.log'
    rows=[]
    for i in ['a','b']:
        rows.extend([dict(event='query_start',query_id=i,source=i,topic='核心',query='EEG'),
                     dict(event='result',query_id=i,id=a.identity),
                     dict(event='query_end',query_id=i,status='ok',results=1)])
    rows.extend(dict(event='candidate',reason=k,id=a.identity) for k in ('pool','approved','verified'))
    path.write_text('\n'.join(map(json.dumps,rows)),encoding='utf8')
    queries,_=yield_stats.summarize(path,[a],False,set())
    assert [q['fresh'] for q in queries]==[1,0]
    assert [q['approved'] for q in queries]==[1,1]
    assert not any(q['sent'] for q in queries)
    queries,_=yield_stats.summarize(path,[a],True,set())
    assert sum(q['first_sent'] for q in queries)==1


def test_rolling_exports(tmp_path):
    import csv
    import json
    from datetime import timedelta
    from brainsong import yield_stats
    router,_,_ = setup()
    item=Article('EEG','https://techcrunch.com/topic',str(DAY),'test')
    path=tmp_path/'input.log'
    def run(offset, key, sent=False):
        router.today=DAY+timedelta(days=offset)
        router.daily=str(router.today)
        path.write_text('\n'.join(map(json.dumps,[
            dict(event='query_start',query_id=key,source='techcrunch',topic='核心',query='EEG'),
            dict(event='result',query_id=key,id=item.identity),
            dict(event='query_end',query_id=key,status='ok',results=1),
            dict(event='candidate',reason='pool',id=item.identity)])),encoding='utf8')
        yield_stats.report(router,path,[item],sent,True)
        yield_stats.export(router,tmp_path)
    run(0,'a')
    run(0,'a')
    run(0,'b',True)
    run(29,'c')
    def read(name):
        with (tmp_path/(name+'.csv')).open(encoding='utf-8-sig') as f:
            return list(csv.DictReader(f))
    assert len(read('搜索效果明细'))==3
    stats=next(r for r in read('信源效果统计') if r['信源']=='techcrunch')
    assert stats['首次入池']=='2' and stats['首次送达']=='1'
    run(30,'d')
    assert len(list(tmp_path.glob('*.csv')))==2
    assert [r['请求编号'] for r in read('搜索效果明细')]==['c','d']
