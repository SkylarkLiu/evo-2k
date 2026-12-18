import gzip,json,itertools,statistics as st,math
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from src import nba_rules as R
cfg=json.load(open('frozen/config/nba_daily.json'))
def overlap(p,q):return bool(set(p['pos'])&set(q['pos']))
def features(ps):
 for p in ps:
  v=list(p['hist'].values())
  p.update(sd=round(st.pstdev(v),3) if v else 0,low=sum(x<15 for x in v),lift=round(p['m']-p['avg'],2))
 for p in ps:
  rivals=[q for q in ps if q!=p and p['team']==q['team'] and overlap(p,q) and q['m']>=18]
  def corr(q):
   h=p['hist'];k=q['hist'];ids=sorted(h.keys()&k.keys())
   a=[h[i] for i in ids];b=[k[i] for i in ids]
   return round(st.correlation(a,b),4) if len(a)>=5 and min(st.pstdev(a),st.pstdev(b))>0 else 0.
  q=min(rivals,key=corr,default=None)
  c=corr(q) if q else 0
  high=p['m']>=25
  p.update(rival=q['id'] if q else '',corr=c,nr=len(rivals),risk=high and (p['lift']>=4 or p['sd']>=7 or p['low']>=2),comp=high and c<=-.35,up8=high and p['lift']>=8)
def run(g):
 raw=g['pregame_players']; d={p['player_id']:p for p in raw}
 assert all(not p.get('injury_status') and not p.get('vegas_over_under') for p in raw)
 cand=[x for x in R.build_strategy_candidates(raw,cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True) if x.is_available]
 by={x.player_id:x for x in cand}
 ps={i:dict(id=i,name=x.name,team=x.team,pos=x.eligible_positions,s=x.salary,e=x.expected_power,m=x.projected_minutes,avg=x.avg_minutes,prob=x.play_probability,hist={a['event_id']:a['min'] for a in d[i]['l10_log']}) for i,x in by.items()}
 features(list(ps.values()))
 sol={}
 for mode in ['base','rank','risk','comp','both']:
  def score(p):
   if mode=='rank':return round(.75*p['e']+.25*(p['s']-3000)/800,2)
   return p['e']-3*int((mode in ('risk','both') and p['risk']) or (mode in ('comp','both') and p['comp']))
  pool=[replace(x,expected_power=score(ps[i])) for i,x in by.items()]
  l=R.optimize_game_lineups(pool,top_k=3,punt_risk_lambda=1.0)['lineups'][0]['slots']
  mp={t['slot']:by[t['player_id']] for t in l}
  assert not R.validate_lineup(mp)
  sol[mode]=[t['player_id'] for t in l]+[next(t['player_id'] for t in l if t['is_captain'])]
  if mode=='base':slots=mp
 swaps=[]
 for slot,x in slots.items():
  for i,z in by.items():
   if i not in sol['base'] and not R.validate_lineup({**slots,slot:z}) and sum(t.availability=='QUESTIONABLE' for t in {**slots,slot:z}.values())<=1:swaps.append((x.player_id,i))
 # Outcomes joined only after freezing all decisions and eligible swaps.
 for i,p in ps.items():
  b=g['actual_boxscore']['players'].get(i)
  ok=b and b['team']==p['team'] and 'played' in b
  p.update(a=(b['actual_power'] if b['played'] else 0) if ok else None,t=(b['min'] if b['played'] else 0) if ok else None,played=b['played'] if ok else None)
 return dict(day=g['game_date_et'],game=g['game_key'],cut=g['cutoff'],id=g['espn_event_id'],group={'season_dev':'dev','season_val':'val'}.get(g['partition'],'cross'),ps=ps,sol=sol,swaps=swaps)
if __name__=='__main__':
 with ProcessPoolExecutor(6) as ex,gzip.open('records.jsonl.gz','wt') as out:
  for y in [2026,2027]:
   for i,g in enumerate(ex.map(run,json.load(gzip.open(f'{y}-early10_proxy.json.gz')),chunksize=4)):
    out.write(json.dumps(g,ensure_ascii=False)+'\n')
    if i%100==0:print(y,i,flush=True)
