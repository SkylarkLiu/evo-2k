import csv,sqlite3,json,gzip,statistics as st,math,sys
from src import nba_rules as R
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime,timedelta
cfg=json.load(open('frozen/config/nba_daily.json'))
def avg(x):return sum(x)/max(1,len(x))
def q(a,b):
 a=sorted(a);u=b*(len(a)-1);j=int(u);return a[j]+(u-j)*(a[min(j+1,len(a)-1)]-a[j])
def collect(g,db):
 raw=g['pregame_players'];idx={x['player_id']:x for x in raw}
 assert not any(x.get('injury_status') or x.get('vegas_over_under') for x in raw)
 cand=[x for x in R.build_strategy_candidates(raw,cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True) if x.is_available]
 sol=R.optimize_game_lineups(cand,top_k=3,punt_risk_lambda=1.)['lineups']
 if not sol:print('no feasible',g['game_date_et'],g['game_key'],flush=True)
 sol=sol[0]['slots'] if sol else []
 by={x.player_id:x for x in cand}
 b={z['slot']:by[z['player_id']] for z in sol};cap=next((z['player_id'] for z in sol if z['is_captain']),None)
 assert not b or not R.validate_lineup(b)
 rows=[];pairs=[]
 for slot,a in b.items():
  if a.player_id==cap:continue
  for x in cand:
   l={**b,slot:x}
   if x.player_id not in [z.player_id for z in b.values()] and not R.validate_lineup(l) and sum(z.availability=='QUESTIONABLE' for z in l.values())<=1:pairs.append((g['espn_event_id'],a.player_id,x.player_id))
 ids={v.player_id:k for k,v in b.items()};alt={p[-1] for p in pairs}
 for x in cand:
  i=x.player_id;p=idx[i];games=p['team_last10_ids'];assert len(games)==10
  hist=lambda j:[db.get((eid,j,x.team)) for eid in games]
  h=hist(i);played=[bool(v and v['played']) for v in h]
  z=[v for v in h if v is not None];a=[v for v in z if v['played']]
  m=[v['minutes'] for v in a] or [x.avg_minutes];e=[v['actual_power'] for v in a] or [x.l10_avg_power]
  mm=[v['minutes'] if v and v['played'] else 0 for v in h]
  power=[v['actual_power'] if v and v['played'] else 0 for v in h]
  base=dict(year=g['year'],day=g['game_date_et'],game=g['game_key'],cut=g['cutoff'],gid=g['espn_event_id'],pid=i,name=x.name,team=x.team,slot=ids.get(i,''),captain=int(i==cap),alternative=int(i in alt))
  f=dict(salary=x.salary,power=x.expected_power,minutes=x.projected_minutes,prob=x.play_probability,home=int(p['is_home']),b2b=int(p['is_b2b']),guard=int('G' in x.eligible_positions),center=int('C' in x.eligible_positions),known=len(z),appear=sum(played),last3=sum(played[:3]),lastmin=mm[0],recentmin=avg(mm[:3]),avgmin=avg(m),sdmin=st.pstdev(m),floor=q(m,.2),top=q(e,.8),low=q(mm,.2),high=q(power,.8),avgp=avg(e),sdp=st.pstdev(e),recentp=avg(power[:3]),start5=sum(v['starter'] for v in h[:5] if v),startlast=int(h[0]['starter']) if h[0] else 0,starts=sum(v['starter'] for v in z),ast36=36*sum(v['ast'] for v in a)/max(1,sum(m)),usage36=36*sum(v['fga']+.44*v['fta']+v['tov'] for v in a)/max(1,sum(m)),ppm=sum(e)/max(1,sum(m)))
  others=[v for v in cand if v.team==x.team and v!=x]
  same=[v for v in others if set(v.eligible_positions)&set(x.eligible_positions)]
  tm=dict(peers=len(others),poscount=len(same),posmin=sum(v.projected_minutes for v in same),posstars=sum(v.projected_minutes>=25 for v in same),stronger=sum(v.expected_power>x.expected_power for v in others),support=sum(v.expected_power for v in others),creator=max([0]+[v.expected_power for v in same]),returners=0,back_min=0,missing_min=0,with_diff=0,opp_gain=0,astcomp=0,need=0,overlap=0)
  change=[]
  for v in others:
   k=hist(v.player_id);on=[bool(t and t['played']) for t in k];minutes=[t['minutes'] for t in k if t and t['played']];M=avg(minutes)
   if len(minutes)<2:continue
   comp=v in same
   ast=36*sum(t['ast'] for t in k if t)/max(sum(minutes),1)
   tm['astcomp']+=ast*v.projected_minutes/36
   if M<18:continue
   tm['overlap']+=int(on[0] and comp)
   if not on[0]:tm['missing_min']+=M
   tm['need']+=(M-v.projected_minutes)*(1 if comp else .4)
   back=on[0] and (not on[1] or (on[1] and not on[2]))
   if back:
    tm['returners']+=1;tm['back_min']+=k[0]['minutes']*(1 if comp else .4)
   common=[mm[t] for t in range(10) if played[t] and on[t]];alone=[mm[t] for t in range(10) if played[t] and not on[t]]
   if len(common)>=2 and alone:
    diff=(avg(alone)-avg(common))*(1 if comp else .4)
    if back:tm['with_diff']=max(tm['with_diff'],diff)
    if not on[0]:tm['opp_gain']=max(tm['opp_gain'],diff)
  rows.append({**base,**{k:round(v,4) for k,v in {**f,**tm}.items()}})
 # join targets only after decisions
 for row in rows:
  v=g['actual_boxscore']['players'].get(row['pid']);ok=v and v['team']==row['team'] and 'played' in v
  row.update(played=int(v['played']) if ok else '',actual_m=v['min'] if ok and v['played'] else 0 if ok else '',actual_p=v['actual_power'] if ok and v['played'] else 0 if ok else '')
 return rows,pairs
def run(y):
 conn=sqlite3.connect('file:seven.db?mode=ro',uri=True);conn.row_factory=sqlite3.Row
 db={(p['espn_event_id'],p['player_id'],p['team']):p for p in conn.execute('select s.* from nba_hist_player_stats s join nba_hist_games g using(espn_event_id) where season_year=?',(y,))}
 with gzip.open(f'{y}-early10_proxy.json.gz') as fp:games=json.load(fp)
 with gzip.open(f'features{y}.csv.gz','wt') as f,open(f'legal{y}.csv','w') as a:
  w=None;out=csv.writer(a);out.writerow(['gid','out_id','in_id'])
  for g in games:
   r,l=collect(g,db)
   if w==None:w=csv.DictWriter(f,fieldnames=r[0]);w.writeheader()
   w.writerows(r);out.writerows(l)
 print('complete',y,len(games),flush=True)
if __name__=='__main__':
 with ProcessPoolExecutor(4) as ex:list(ex.map(run,range(2021,2028)))
