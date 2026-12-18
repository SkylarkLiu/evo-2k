import gzip,json,itertools
from src import nba_rules as R
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
cfg=json.load(open('frozen/config/nba_daily.json'))
archive={m['id']:(m,s,f) for m,_,_,s,f in map(json.loads,open('decisions.jsonl'))}
def one(g):
 m,s,f=archive[g['espn_event_id']];b=s['base'];cap=b[-1]
 assert m['cut']==g['cutoff']
 cand=[x for x in R.build_strategy_candidates(g['pregame_players'],cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True) if x.is_available]
 by={x.player_id:x for x in cand}
 def valid(l):
  return not R.validate_lineup(dict(zip(R.SLOTS,[by[i] for i in l[:5]]))) and sum(by[i].availability=='QUESTIONABLE' for i in l[:5])<=1 and l[-1] in l[:5]
 def rerun(d):
  slots=R.optimize_game_lineups([replace(x,expected_power=x.expected_power+d.get(x.player_id,0)) for x in cand],top_k=3,punt_risk_lambda=1.)['lineups'][0]['slots']
  return [x['player_id'] for x in slots]+[next(x['player_id'] for x in slots if x['is_captain'])]
 assert rerun({})==b and valid(b)
 results={}
 for k,d in f.items():
  free=s[k]; assert valid(free)
  if d:assert rerun(d)==free
  risk=set(d)&set(b)
  adj={i:p.expected_power+d.get(i,0) for i,p in by.items()}
  eff={i:v-R._punt_penalty(by[i],1.) for i,v in adj.items()}
  def key(l):
   return (round(sum(eff[i] for i in l[:5])+.5*adj[l[-1]],4),adj[l[-1]],-sum(by[i].salary for i in l[:5]))
  def best(opts):return max(opts,key=key,default=b)
  idx=[j for j,i in enumerate(b[:5]) if i in risk and i!=cap]
  def options(j):return [i for i,x in by.items() if i not in b and i not in d and R.SLOT_ROLE[R.SLOTS[j]] in x.eligible_positions]
  swaps=[b[:j]+[i]+b[j+1:] for j in idx for i in options(j) if valid(b[:j]+[i]+b[j+1:])]
  single=best([b]+swaps);forced=best(swaps)
  multi=single
  if len(idx)>1:
   for combo in itertools.product(*[[b[j]]+options(j) for j in idx]):
    l=b.copy()
    for j,i in zip(idx,combo):l[j]=i
    if valid(l) and key(l)>key(multi):multi=l
  fixed=free
  if free[-1]!=cap:
   # Exact search with a mandatory captain, whose bonus is constant.
   pool=[replace(x,expected_power=adj[i]+(1000 if i==cap else 0)) for i,x in by.items()]
   top=R._solve_exact_top_k(pool,captain_mult=1.,top_k=3,max_questionable=1,punt_risk_lambda=1.)
   fixed=[top[0][1][slot].player_id for slot in R.SLOTS]+[cap]
   assert valid(fixed)
   if key(fixed)==key(b):fixed=b
  assert key(free)[0]>=key(fixed)[0]>=key(multi)[0]>=key(single)[0]>=key(b)[0],(m,k)
  assert all(valid(l) and l[-1]==cap for l in [single,forced,multi,fixed])
  results[k]=dict(single=single,multi=multi,forced=forced,fixed=fixed,free=free,available=len(swaps),risk=sorted(risk))
 return m,b,results
if __name__=='__main__':
 with ProcessPoolExecutor(5) as ex,open('solutions.jsonl','w') as out:
  for y in [2026,2027]:
   for row in ex.map(one,json.load(gzip.open(f'{y}-early10_proxy.json.gz')),chunksize=5):print(json.dumps(row),file=out)
