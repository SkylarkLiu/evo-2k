from roles import games,stats,db,solve,R,cfg
from prepare_10 import dt,report_stamp,LAG,court
from collections import defaultdict
import statistics as st,gzip,json,unicodedata,re
from concurrent.futures import ProcessPoolExecutor
def norm(x):return re.sub('[^a-z0-9]','',unicodedata.normalize('NFKD',x.lower()))
out={}
for r in db.execute("select * from nba_hist_injuries where status='Out' and reason like 'Injury/Illness%'"):
 t=report_stamp(r)
 if t:out[(r['game_date_et'],court(r['game_key']),r['team'],norm(r['player_name']))]=t
sched=defaultdict(list)
for i,r in games.items():
 if r['completed'] and r['season_type']==2 and (r['game_date_et'],r['game_key'])!=('2025-12-16','SAS@NYK'):
  for team in (r['home_team'],r['away_team']):sched[r['season_year'],team].append(i)
for v in sched.values():v.sort(key=lambda i:games[i]['tipoff_utc'],reverse=True)
def avg(x):return round(st.mean(x),3)
def flags(raw,cand,cut,day,year):
 teams=defaultdict(list); hits={};events=[]
 for p in raw:teams[p['team']].append(p)
 for team,pp in teams.items():
  ids=[i for i in sched[year,team] if games[i]['game_date_et']<day and dt(games[i]['tipoff_utc'])+LAG<=cut][:22]
  assert ids[:10]==pp[0]['team_last10_ids']
  def get(i,p):return stats.get((ids[i],p,team))
  def played(i,p):return get(i,p) is not None and get(i,p)['played']
  for q in pp:
   a=q['player_id']; n=0
   while n<len(ids) and played(n,a):n+=1
   if not 1<=n<=3:continue
   j=n
   while j<len(ids) and not played(j,a):j+=1
   if j-n>8 or j==len(ids):continue
   pre=[i for i in range(j,min(j+8,len(ids))) if played(i,a)]
   if len(pre)<3:continue
   am=avg(get(i,a)['minutes'] for i in pre)
   starts=avg(get(i,a)['starter'] for i in pre)
   if am<24 and starts<.5:continue
   dates=[]
   for i in range(n,j):
    r=games[ids[i]];stamp=out.get((r['game_date_et'],court(r['game_key']),team,norm(q['name'])))
    if stamp and stamp<cut:dates.append(stamp.isoformat())
   back=get(0,a)
   event=dict(team=team,returner=q['name'],back_day=games[ids[n-1]]['game_date_et'],since=n,gap=j-n,pre_min=am,pre_starts=starts,news=bool(dates),stamps=dates,back_min=back['minutes'],back_start=back['starter'],restored=bool(back['starter'] or back['minutes']>=.8*am))
   events.append(event)
   for x in cand:
    b=x.player_id
    if b==a or x.team!=team or not played(0,b):continue
    h=[get(i,b) for i in pre if played(i,b)]
    gap=[get(i,b) for i in range(n,j) if played(i,b)]
    if len(h)<3 or not gap or avg(z['starter'] for z in h)>=.5:continue
    normal=avg(z['minutes'] for z in h); peak=avg(z['minutes'] for z in gap)
    last=get(0,b); bench=not last['starter']
    role=lambda z:'G' if z.endswith('G') else 'C' if z.startswith('C') else 'F'
    same=role(back['position']) in x.eligible_positions if back['position'] else False
    ast=round(36*sum(z['ast'] for z in h)/max(1,sum(z['minutes'] for z in h)),2)
    lift=round(peak-normal,3);m=x.projected_minutes
    tactical=bench and (same or ast<4) and event['restored']
    residual=max(0,min(lift,m-normal))
    row=dict(**event,pid=b,name=x.name,normal=normal,peak=peak,lift=lift,last=last['minutes'],bench=bench,same=same,ast=ast,tactical=tactical,m=m,e=x.expected_power,remaining=round(residual,3),shrink=round(.5*residual,3),target=lift>=4)
    # one attribution per recipient, with and without prior official reports
    for key in ['proxy']+(['injury'] if dates else []):
     if (key,b) not in hits or (lift,-n,am)>tuple(hits[key,b][k]*s for k,s in [('lift',1),('since',-1),('pre_min',1)]):hits[key,b]=dict(row,kind=key)
 return list(hits.values()),events
def decide(rows,cand):
 base=solve(cand,{})
 sol={'base':base};effects={}
 for k in ['proxy','injury','role','guard','full','star']:
  d={}
  for p in rows:
   if p['kind']!=('proxy' if k=='proxy' else 'injury') or not p['target'] or not p['shrink']:continue
   if k in ['role','guard'] and not p['tactical']:continue
   if k=='star' and (p['pre_min']<24 or p['pre_starts']<.5 or not p['tactical']):continue
   if k in ['guard','full'] and (not p['tactical'] or (not p['same'] or p['last']>=p['peak'] or p['ast']>=4)):continue
   d[p['pid']]=-round((2 if k=='full' else 1)*p['shrink']*max(0,p['e'])/max(1,p['m']),2)
  sol[k]=solve(cand,d) if d else base
  effects[k]=d
 return sol,effects
def one(g):
 raw=g['pregame_players']
 assert all(not p.get('injury_status') and not p.get('vegas_over_under') for p in raw)
 cand=[x for x in R.build_strategy_candidates(raw,cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True) if x.is_available]
 rows,events=flags(raw,cand,dt(g['cutoff']),g['game_date_et'],g['year'])
 sol,effects=decide(rows,cand)
 meta=dict(id=g['espn_event_id'],day=g['game_date_et'],game=g['game_key'],cut=g['cutoff'],group={'season_dev':'dev','season_val':'val'}.get(g['partition'],'cross'))
 return meta,rows,events,sol,effects
if __name__=='__main__':
 with ProcessPoolExecutor(5) as ex, open('decisions.jsonl','w') as f:
  for y in [2026,2027]:
   for r in ex.map(one,json.load(gzip.open(str(y)+'-early10_proxy.json.gz')),chunksize=6):print(json.dumps(r),file=f)
