import csv,sqlite3,collections,unicodedata,re,gzip,json,pickle
from datetime import datetime as dt,timedelta
from concurrent.futures import ProcessPoolExecutor
from src import nba_rules as R
from statistics import mean
from functools import lru_cache
B='../study_bounds/'
teams={str(1610612737+i):n for i,n in enumerate('ATL BOS CLE NOP CHI DAL DEN GSW HOU LAC LAL MIA MIL MIN BKN NYK ORL IND PHI PHX POR SAC SAS OKC TOR UTA MEM WAS DET CHA'.split())}
@lru_cache(None)
def norm(x):return re.sub('(jr|sr|iii|ii|iv)$','',re.sub('[^a-z]','',unicodedata.normalize('NFKD',(x or '').lower())))
def db():return sqlite3.connect('file:'+B+'seven.db?mode=ro',uri=True)
def reports():
 import duckdb
 c=db()
 ids={r['nba']:r['gid'] for r in csv.DictReader(open(B+'game_ids.csv'))}
 tips={i:dt.fromisoformat(t) for i,t in c.execute('select espn_event_id,tipoff_utc from nba_hist_games')}
 for y in range(2021,2028):
  ns={p:norm(n) for p,n in duckdb.sql(f"select player_id,name from '{B}raw/player_seasons_{y}.parquet'").fetchall()}
  v=collections.defaultdict(dict)
  for g,t,p,u,s,r in duckdb.sql(f"select game_id,team_id,player_id,report_time,status,reason from '{B}raw/injury_report_{y}.parquet'").fetchall():
   i=ids.get(g)
   if i in tips and t in teams and u<tips[i] and ns.get(p):v[i,teams[t],u][ns[p]]=(s,r)
  h=collections.defaultdict(list)
  for (i,t,u),x in v.items():h[i,t].append((u,x))
  pickle.dump(dict(h),open(f'r{y}.pkl','wb'))
def one(y):
 c=db(); c.row_factory=sqlite3.Row
 cfg=json.load(open('../config/nba_daily.json'))
 h=pickle.load(open(f'r{y}.pkl','rb'))
 lookup={(r['espn_event_id'],r['team'],r['player_id']):r for r in c.execute('select s.* from nba_hist_player_stats s join nba_hist_games using(espn_event_id) where season_year=? and played=1',(y,))}
 tips={i:(dt.fromisoformat(t),day) for i,t,day in c.execute('select espn_event_id,tipoff_utc,game_date_et from nba_hist_games where season_year=?',(y,))}
 def rep(i,t,cut):
  return max(((u,x) for u,x in h.get((i,t),[]) if u<cut),default=(None,{}))
 count=collections.Counter()
 with open(f'p{y}.pkl','wb') as f:
  for g in json.load(gzip.open(B+str(y)+'-early10_proxy.json.gz')):
   i=g['espn_event_id'];day=g['game_date_et'];cut=dt.fromisoformat(g['cutoff'])
   raw=g['pregame_players'];hh={};stamps={};inj={}
   for p in raw:
    t=p['team'];j=p['player_id'];nm=norm(p['name']);ids=p['team_last10_ids']
    assert len(ids)==10 and all(tips[e][0]+timedelta(hours=6)<=cut and tips[e][1]<day for e in set(ids)|{z['event_id'] for z in p['prior_log_14']})
    u,x=rep(i,t,cut);stamps[t]=u.isoformat() if u else ''
    p['injury_status']=x.get(nm,('',None))[0]
    hh[j]=[dict(lookup[e,t,j]) if (e,t,j) in lookup else None for e in ids]
    inj[j]=[rep(e,t,tips[e][0])[1].get(nm)==('Out','Injury/Illness') for e in ids]
   cand=R.build_strategy_candidates(raw,cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True)
   for x in cand:
    if x.salary==3000:count[(x.availability,x.is_available)]+=1
   pickle.dump((i,day,g['cutoff'],g['game_key'],stamps,cand,hh,inj,{p['player_id']:p['injury_status'] for p in raw}),f)
 print(y,count,flush=True)
if __name__=='__main__':
 reports()
 with ProcessPoolExecutor(5) as pool:list(pool.map(one,range(2021,2028)))
