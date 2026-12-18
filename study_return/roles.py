import sqlite3,gzip,json,itertools,csv
from datetime import datetime,timedelta
from collections import defaultdict
from dataclasses import replace
from replay import features,overlap,cfg,R
db=sqlite3.connect('file:archive.db?mode=ro',uri=True)
db.row_factory=sqlite3.Row
games={r['espn_event_id']:r for r in db.execute('select * from nba_hist_games')}
stats={(r['espn_event_id'],r['player_id'],r['team']):r for r in db.execute('select * from nba_hist_player_stats')}
def history(p,ids,cut,day):
 assert len(set(ids))==10
 assert all(games[i]['game_date_et']<day and datetime.fromisoformat(games[i]['tipoff_utc'])+timedelta(hours=6)<=datetime.fromisoformat(cut) for i in ids)
 assert ids==sorted(ids,key=lambda i:games[i]['game_date_et'],reverse=True)
 h=[stats.get((i,p['id'],p['team'])) for i in ids]
 known=[x for x in h if x is not None]
 s5=sum(x['starter'] for x in h[:5] if x is not None)
 m=sorted(x['minutes'] for x in known)
 floor=m[(len(m)-1)//4] if len(m)>=6 else p['m']
 ast=sum(x['ast'] for x in known)*36/max(1,sum(m))
 p.update(s5=s5,known=len(m),floor=floor,ast=round(ast,2),role=round(.5*p['m']+.5*floor+1.2*s5+.5*min(8,ast),3))
def solve(cand,delta):
 pool=[replace(x,expected_power=x.expected_power+delta.get(x.player_id,0)) for x in cand]
 l=R.optimize_game_lineups(pool,top_k=3,punt_risk_lambda=1.)['lineups'][0]['slots']
 by={x.player_id:x for x in pool}
 assert not R.validate_lineup({s['slot']:by[s['player_id']] for s in l})
 return [s['player_id'] for s in l]+[next(s['player_id'] for s in l if s['is_captain'])]
def decide(ps,cand):
 pairs=[]; adjustments=defaultdict(lambda:defaultdict(int))
 for a,b in itertools.combinations(ps.values(),2):
  if a['team']!=b['team'] or not overlap(a,b) or min(a['m'],b['m'])<25 or abs(a['s']-b['s'])>2000:continue
  scopes=['all']
  if all(p['risk'] or p['comp'] for p in [a,b]):scopes+=['alert']
  if a['risk'] and b['risk']:scopes+=['personal']
  if all(p['risk'] and p['comp'] for p in [a,b]):scopes+=['double']
  pairs.append((a,b,scopes))
  for k in scopes:
   for f in ['s5','role']:
    sign=int(a[f]>b[f])-int(a[f]<b[f])
    adjustments[k+f][a['id']]+=sign; adjustments[k+f][b['id']]-=sign
 base=solve(cand,{})
 sol={'base':base}
 for k in ['all','alert','personal','double']:
  for f in ['s5','role']:
   d={i:3*max(-1,min(1,x)) for i,x in adjustments[k+f].items() if x}
   sol[k+f]=solve(cand,d) if d else base
 return pairs,sol
def one(g):
 raw=g['pregame_players'];d={x['player_id']:x for x in raw}
 cand=[x for x in R.build_strategy_candidates(raw,cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True) if x.is_available]
 ps={x.player_id:dict(id=x.player_id,name=x.name,team=x.team,pos=x.eligible_positions,s=x.salary,e=x.expected_power,m=x.projected_minutes,avg=x.avg_minutes,hist={a['event_id']:a['min'] for a in d[x.player_id]['l10_log']}) for x in cand}
 features(list(ps.values()))
 for i,p in ps.items():history(p,d[i]['team_last10_ids'],g['cutoff'],g['game_date_et'])
 pairs,sol=decide(ps,cand)
 box=g['actual_boxscore']['players']
 for i,p in ps.items():
  b=box.get(i)
  ok=b and b['team']==p['team'] and 'played' in b
  p.update(t=b['min'] if ok and b['played'] else 0 if ok else None,a=b['actual_power'] if ok and b['played'] else 0 if ok else None,played=b['played'] if ok else None)
 meta=dict(group={'season_dev':'dev','season_val':'val'}.get(g['partition'],'cross'),day=g['game_date_et'],game=g['game_key'],id=g['espn_event_id'],cut=g['cutoff'])
 row={**meta,'baseids':sol['base']}
 for k,l in sol.items():
  row[k+'_names']=' / '.join(('*' if i==l[-1] else '')+ps[i]['name'] for i in l[:5])
  row[k+'_change']=set(l)!=set(sol['base']) or l[-1]!=sol['base'][-1]
  row[k]=sum(ps[i]['a'] for i in l[:5])+.5*ps[l[-1]]['a'] if all(ps[i]['a']!=None for i in l) else None
  base=sol['base']; w={i:l[:5].count(i)-base[:5].count(i)+.5*((i==l[-1])-(i==base[-1])) for i in set(l+base)}
  row[k+'_delta']=sum(ps[i]['a']*v for i,v in w.items() if v) if all(ps[i]['a']!=None for i,v in w.items() if v) else None
 return row,[{**meta,'scope':sc,**{z+k:v for z,p in zip('AB',[a,b]) for k,v in p.items() if k!='hist'}} for a,b,sc in pairs]
if __name__=='__main__':
 from concurrent.futures import ProcessPoolExecutor
 old={g['id']:g['sol']['base'] for g in map(json.loads,gzip.open('records.jsonl.gz'))}
 with ProcessPoolExecutor(5) as ex,open('out.jsonl','w') as f:
  for y in [2026,2027]:
   for row,pr in ex.map(one,json.load(gzip.open(str(y)+'-early10_proxy.json.gz')),chunksize=6):
    assert row['baseids']==old[row['id']],row
    print(json.dumps([row,pr]),file=f)
