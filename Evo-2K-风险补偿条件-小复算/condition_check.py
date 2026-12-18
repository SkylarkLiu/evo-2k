"""Same-optimizer D+D6, and whole-lineup stress. No target stats feed forecasts."""
import gzip,json,os,sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import numpy as np
from statistics import mean
import run_study as E
import report as R
from src import nba_rules as rules
SEED=164758
def raw_forecast(g, source, override=()):
 live=tuple({**p,'injury_status':'Out','injury_comment':'Out for stress only'} if str(p['player_id']) in override else p for p in g['pregame_players'])
 return rules.build_strategy_candidates(live,cfg=E.CFG,use_static_position_catalog=False,history_proxy_mode=source in ('early10_proxy','native'))
def direct(lineup, by):return sum(by[str(p['player_id'])].expected_power*(E.MULT if p['is_captain'] else 1.) for p in lineup['slots'])
def impact(l,m,base,after):
 a,b={p['player_id'] for p in l['slots']},{p['player_id'] for p in m['slots']}
 return {'D_ids':sorted(a),'alternative_ids':sorted(b),'pick':direct(l,base)-direct(m,base),'stress':direct(l,after)-direct(m,after)}
def job(x):
 mode,g,low,mins=x
 box=g['actual_boxscore']['players']
 out={'group':g['partition'],'day':g['game_date_et'],'mode':mode,'id':g['espn_event_id']}
 base_t={}
 with E.capture_minute(base_t):
  base=raw_forecast(g,mode)
 by={str(c.player_id):c for c in base}
 lu,_=E.solve(base,'D')
 if not lu:return out
 a=E.grade(lu,by,box)
 if low:
  players=[by[str(p['player_id'])] for p in lu['slots']]
  lowids={str(c.player_id) for c in players if E.pmin(c)<6}
  assert lowids
  lu6,_=E.solve([p for p in base if E.pmin(p)>=6],'D')
  out['f6']=lu6 is None
  if lu6:
   stress={str(c.player_id):c for c in raw_forecast(g,mode,lowids)}
   row=impact(lu,lu6,by,stress)
   row['static']=row['pick']-sum(c.expected_power*(E.MULT if next(p['is_captain'] for p in lu['slots'] if str(p['player_id'])==str(c.player_id)) else 1.) for c in players if str(c.player_id) in lowids)
   ref=E.grade(lu6,by,box)
   row['dnp_pair']=(a['dnp'],ref['dnp']) if a['complete'] and ref['complete'] else None
   row['real']=(a['power'],ref['power']) if a['complete'] and ref['complete'] else None
   row['weak_safe']=mean(by[str(p)].expected_power for p in set(row['alternative_ids'])-set(row['D_ids']))
   row['minlow']=min(p.projected_minutes for p in players if str(p.player_id) in lowids)
   row['minprob']=min(p.play_probability for p in players if str(p.player_id) in lowids)
   row['core_captain']=sum(p.salary>=25000 and p.expected_power for p in players)-sum(by[p['player_id']].expected_power for p in lu6['slots'] if by[p['player_id']].salary>=25000)
   row['core_captain']+=.5*(next(by[s['player_id']].expected_power for s in lu['slots'] if s['is_captain'])-next(by[s['player_id']].expected_power for s in lu6['slots'] if s['is_captain']))
   out['low']=row
 if mins and base_t:
  # Determine threatened players on the actual chosen predicted lineup before using any result.
  inc={r['pid']:old[r['pid']][0]-r['avg_min'] for _,(rr,old,*_) in base_t.items() for r in rr if r['is_avail'] and 6<=r['avg_min']<26 and r['play_prob']>=.7 and not E.ret_pred(r)}
  picked_boost=max((inc.get(s['player_id'],0.) for s in lu['slots']),default=0.)
  after_t={}
  with E.capture_minute(after_t,adjusted=True):
   alt=raw_forecast(g,mode)
  by2={str(c.player_id):c for c in alt}
  luM,_=E.solve(alt,'D')
  if luM:
   row=impact(lu,luM,by,by2)
   row['picked_boost']=picked_boost
   row['reoptimized_changed']=R.sig(a)!=R.sig(E.grade(luM,by2,box))
   high=E.grade(luM,by2,box)
   row['real']=(a['power'],high['power']) if a['complete'] and high['complete'] else None
   out['minute']=row
 return out
def measure(d):
 p=[(x,r['real']) for x,r in d if r['real']];names=[a['day'] for a,b in p]
 stats={'tested':len(d),'complete':len(p),'days':len(set(names))}
 if len(p):
  plus=[b[0] for _,b in p];minus=[b[1] for _,b in p];delta=np.array(plus)-np.array(minus)
  nr=max(1,(len(p)+4)//5)
  stats.update(mean=round(mean(delta),2),worst20=round(mean(sorted(plus)[:nr])-mean(sorted(minus)[:nr]),2),
               win=round(float(np.mean(delta>0)),2),ci={k:round(v,3) for k,v in R.paired_boot(names,delta).items()},
               score_delta_P20=round(float(np.quantile(delta,.2)),2))
 return stats
def main():
 base=Path('evo2k-two-tests'); known=[json.loads(x) for x in open(base/'all.jsonl')]
 lookup={(k['mode'],k['year'],k['id']):k for k in known if k['mode']!='native'
         and (R.air(k['sol'].get('D')) or k.get('minutes'))}
 conf=json.loads(Path('evo2k-shadow/srcgit/config/nba_daily.json').read_text())
 tasks=[]
 for y in (2026,2027):
  for mode in ('early10_proxy','official','late_11am'):
   src=base if mode=='early10_proxy' else Path('evo2k-all-replay/corpus')
   with gzip.open(src/f'{y}-{mode}.json.gz','rt') as f:
    for g in json.load(f):
     k=lookup.get((mode,y,g['espn_event_id']))
     if k:tasks.append((mode,g,R.air(k['sol'].get('D')),bool(k.get('minutes'))))
 with ProcessPoolExecutor(7,initializer=E.init,initargs=(conf,)) as pool:
  checked=list(pool.map(job,tasks,chunksize=3))
 (base/'conditions-D6.jsonl').write_text('\n'.join(map(json.dumps,checked))+'\n')
 for mode in ('early10_proxy','official','late_11am'):
  d=[x for x in checked if x['mode']==mode]
  ds=[(x,x['low']) for x in d if x.get('low') and x['group']=='season_dev']
  cut=float(np.quantile([p['pick'] for _,p in ds],.67)) if ds else None
  weak=float(np.quantile([p['weak_safe'] for _,p in ds],.67)) if ds else None
  print('mode',mode,'infeasible',sum(x.get('f6',False) for x in d),'locked Δ high',cut,'alternative quality',weak,flush=True)
  for group in ('season_dev','season_val','cross'):
   s=[x for x in d if x['group']==group or group=='cross' and x['group'].startswith('cross_')]
   if not s:continue
   l=[(x,x['low']) for x in s if x.get('low')]
   m=[(x,x['minute']) for x in s if x.get('minute')]
   for k,t in [('all',l),('hi',[p for p in l if p[1]['pick']>=cut]),('basezero',[p for p in l if p[1]['static']>=0]),('rerotate',[p for p in l if p[1]['stress']>=0]),('failrerotate',[p for p in l if p[1]['stress']<0]),('weak',[p for p in l if p[1]['weak_safe']<weak])]:
    print(group,k,measure(t),flush=True)
   m=[v for v in m if v[1]['reoptimized_changed']]
   for k,t in [('changed',m),('selected+5',[p for p in m if p[1]['picked_boost']>=5-.00001]),('selected+8',[p for p in m if p[1]['picked_boost']>=8-.00001])]:
    if not t:continue
    print(group,'MIN',k,measure(t),'pass stress',sum(v['stress']>0 for _,v in t),flush=True)
if __name__=='__main__':main()
