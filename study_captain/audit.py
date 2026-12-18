from decomposition import *
details=[]
for m,b,R in D:
 v=R['injury'];p=G[m['id']]['ps'];l=v['single']
 x=next((x for x in parts if x['id']==m['id'] and x['signal']=='injury'),None)
 if x:
  assert x['single']+x['more_risk_slots']+x['other_slots']+x['unlocked_base']+x['unlocked_bonus']==x['free']
 if set(b)==set(l):continue
 i,=set(b)-set(l);j,=set(l)-set(b)
 assert i in v['risk'] and i!=b[-1] and j not in v['risk']
 details.append({**m,'out':p[i]['name'],'in':p[j]['name'],'expected_minutes':p[i]['m'],'actual_minutes':p[i]['t'] or 0,'out_score':value(m,i),'in_score':value(m,j),'delta':value(m,j)-value(m,i),'out_play':bool(p[i]['played']),'in_play':bool(p[j]['played'])})
save('single_swaps',details)
for g in ['dev','val','cross']:
 H=[x for x in details if x['group']==g];print(g,'played',[(x['out'],x['actual_minutes'],x['expected_minutes'],x['delta'],x['in_play']) for x in H])
for k in methods:
 H=[x for x in rows if x['signal']=='injury' and x['method']==k];assert len(H)==1305 and all(x['delta']!=None for x in H)
 print(k,ci(H),ci([x for x in H if x['group']!='dev']))
for m,_,_,s,f in map(json.loads,open('decisions.jsonl')):
 p=G[m['id']]['ps'];b=s['base']
 adjusted=lambda i:p[i]['e']+f['injury'].get(i,0)
 assert adjusted(b[-1])==max(adjusted(i) for i in b[:5])
print('original captain retained with original five, ties favor incumbent: 1305')
