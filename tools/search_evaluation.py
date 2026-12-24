"""Compute path-specific precision proxies, benchmark coverage and keyword matches offline."""
import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

# Frozen examples from the earlier Dec 21 run. Match discovery (not eligibility)
# to avoid labelling older papers as today's new releases.
CASES = {
 'Meta Universal Brain 仓库': r'facebookresearch/universal-brain|Meta 新建代码仓库 universal brain',
 'LaBraM 跨被试泛化':r'LaBraM.{0,24}跨被试',
 'Nimbus 自适应 EEG 模型': r'Do You Need Backprop to Adapt EEG',
 'Vielight N20':r'Vielight.{0,18}N20',
 'TopoEEGNet':r'TopoEEGNet',
 '柔灵年度成绩单':r'年度成绩单.{0,30}柔灵|柔灵.{0,45}年度成绩单',
 '岩山科技游戏脑控':r'(?:岩山科技|岩思类脑).{0,65}黑神话',
 'EMOTIV 游戏控制':r'Hands-Free GTA 6',
}
TOPICS = {
 '脑电基础模型':r'脑电.{0,6}(?:大模型|基础模型|基座模型)|通用脑模型|LaBraM',
 '融资':r'融资|募资|获投',
 '脑电耳机':r'脑电.{0,6}耳机|耳周脑电',
 '非侵入式':r'非侵入式|非侵入性',
 '情绪识别':r'情绪识别|情感识别',
 '脑信号解码':r'脑.{0,4}解码',
 '脑电数据集':r'脑电.{0,10}数据集',
 'EEG foundation model':r'\b(?:EEG|brain) foundation model|universal[ -]brain',
 'BCI funding':r'\b(?:funding|series [a-e]|raises?|financing)\b',
 'EEG earbuds':r'ear[- ]?EEG|EEG.{0,12}(?:earbuds|headphones)',
 'Non-invasive BCI':r'non[- ]?invasive',
 'EEG emotion recognition':r'emotion recognition|affective computing',
 'Neural decoding':r'\b(?:neural|brain|EEG) (?:signal )?decod',
 'EEG dataset':r'EEG.{0,25}dataset|dataset.{0,25}EEG',
}

def evaluate(path, *additional):
    # Literal Unicode paragraph separators in search snippets are valid JSON.
    # Only physical newlines delimit JSONL records.
    log=[]
    for part in dict.fromkeys((path, *additional)):
        with part.open(encoding='utf-8-sig') as stream:
            log.extend(json.loads(line) for line in stream if line.strip())
    if len({row.get('day') for row in log if row['event']=='run_start'}) > 1:
        raise ValueError('请只合并同一天的搜索日志')
    queries={x['query_id']:x for x in log if x['event']=='query_start'}
    ends={x['query_id']:x for x in log if x['event']=='query_end'}
    paid={k:q for k,q in queries.items() if q['channel'] in ('search_std','search_pro','doubao_custom')}
    records=[x for x in log if x['event']=='candidate']
    stages=defaultdict(set)
    for x in records:
        stages[x['id']].add(x['reason'])
    parsed={x['id']:x for x in records if x['reason']=='parsed'}
    # A verification can resolve a permalink and change the ID. Keep exact
    # title + publisher evidence separate from strict ID matching.
    title_stages=defaultdict(set)
    for x in records:
        title_stages[(x.get('source'),x.get('title'))].add(x['reason'])
    matches={}
    results=defaultdict(list)
    admitted_open=defaultdict(set)
    for x in log:
        if x['event']=='open_admitted':
            admitted_open[(x['query'],x['original_id'])].add(x['id'])
    for x in log:
        if x['event']=='result' and x.get('query_id') in paid:
            results[x['query_id']].append(x)
    paid_ids=set()
    metrics=[]
    for k,q in paid.items():
        raw=results[k]
        if q.get('discovery'):
            eligible={i for row in raw for i in admitted_open.get((q['effective_query'],row['id']),())
                      if i in parsed}
        else:
            eligible={x.get('id') for x in raw if urlsplit(x.get('link','')).hostname==q['domain'] and x.get('id') in parsed}
        paid_ids.update(eligible)
        quality=Counter(stage for i in eligible for stage in stages[i])
        metrics.append(dict(region=q.get('region'),bucket=q['topic'],query=q['effective_query'],domain=q['domain'],
                            status=ends.get(k,{}).get('status'),raw=len(raw),admitted=len(eligible),
                            **{a:quality[a] for a in ('eligible','analysed','verified','final')}))
    for label,pattern in TOPICS.items():
        ids={i for i,x in parsed.items() if re.search(pattern,x.get('title',''),re.I)}
        matches[label]={'all':len(ids),'paid':len(ids & paid_ids),
                        'eligible':sum('eligible' in stages[i] for i in ids)}
    reference={}
    if log[0].get('day')=='2026-12-21':
        for label,pattern in CASES.items():
            ids={i for i,x in parsed.items() if re.search(pattern,x['title']+' '+x['url'],re.I)}
            reference[label]={'found':bool(ids),'paid':bool(ids & paid_ids),
                              'stages':sorted(set().union(*(stages[i] for i in ids))),
                              'same_title_stages':sorted(set().union(*(title_stages[(parsed[i].get('source'),parsed[i].get('title'))] for i in ids)))}
    return {'requests':metrics,'keywords':matches,'reference':reference,
            'stages':{label:dict(Counter(stage for i in ids for stage in stages[i]))
                      for label,ids in [('all',set(stages)),('paid',paid_ids)]}}

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('trace',type=Path)
    parser.add_argument('additional',nargs='*',type=Path,help='同日试搜等关联日志')
    args=parser.parse_args()
    args.trace.with_suffix('.evaluation.json').write_text(json.dumps(evaluate(args.trace,*args.additional),ensure_ascii=False,indent=2),encoding='utf-8')
