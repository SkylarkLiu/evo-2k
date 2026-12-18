import duckdb as dd,sqlite3,glob,json,csv,gzip,re,unicodedata,collections
from datetime import datetime,timedelta
from functools import lru_cache
teams={str(1610612737+i):n for i,n in enumerate('ATL BOS CLE NOP CHI DAL DEN GSW HOU LAC LAL MIA MIL MIN BKN NYK ORL IND PHI PHX POR SAC SAS OKC TOR UTA MEM WAS DET CHA'.split())}
@lru_cache(None)
def name(x):return re.sub('(jr|sr|iii|ii|iv)$','',re.sub('[^a-z]','',unicodedata.normalize('NFKD',(x or '').lower())))
conn=sqlite3.connect('file:seven.db?mode=ro',uri=True)
games={str(i):(day,k,y,datetime.fromisoformat(t)) for i,day,k,y,t in conn.execute("select espn_event_id,game_date_et,game_key,season_year,tipoff_utc from nba_hist_games where espn_event_id not in (select espn_event_id from nba_hist_games where game_date_et='2025-12-16' and game_key='SAS@NYK')")}
games['401910132']=('2026-12-17','ATL@DEN',2027,datetime.fromisoformat('2026-12-18T02:00:00Z'))
schedule={(str(day),teams[a]+'@'+teams[h]):i for i,day,a,h in dd.sql("select game_id,game_date,away_team_id,home_team_id from 'raw/schedule_*.parquet' where game_id like '002%'").fetchall() if a in teams and h in teams}
mapping={i:schedule.get((d,k)) for i,(d,k,y,t) in games.items()}
print('unmapped',[(i,games[i][:2]) for i,g in mapping.items() if not g][:10],sum(g is None for g in mapping.values()),flush=True)
with open('game_ids.csv','w') as f:
 w=csv.writer(f);w.writerow(['gid','nba','et','game']);w.writerows((i,g,*games[i][:2]) for i,g in mapping.items())
names={(y,p):name(n) for y,p,n in dd.sql("select season,player_id,name from 'raw/player_seasons_*.parquet'").fetchall()}
news=collections.defaultdict(dict)
for y,stamp,i,t,p,s in dd.sql("select season,report_time,game_id,team_id,player_id,status from 'raw/injury_report_*.parquet' where game_id like '002%'").fetchall():
 if t in teams:news[i,teams[t],stamp][names.get((y,p),'')]=s
times=collections.defaultdict(list)
for i,t,stamp in news:times[i,t].append(stamp)
shift=collections.defaultdict(list)
for y,i,t,p,a,b in dd.sql("select season,game_id,team_id,player_id,in_time,out_time from 'raw/game_rotations_*.parquet' where matches_box_score and game_id like '002%'").fetchall():
 if t in teams:shift[i,teams[t],names.get((y,p),'')].append((a,b))
miss={(i,teams[t],names.get((y,p),'')) for y,i,t,p in dd.sql("select season,game_id,team_id,player_id from 'raw/player_game_status_*.parquet' where not played and game_id like '002%'").fetchall() if t in teams}
schedule_by_team=collections.defaultdict(list)
for i,(day,k,y,time) in games.items():
 for t in k.split('@'):schedule_by_team[y,t].append(i)
def features(path):
 D=collections.defaultdict(list)
 for r in csv.DictReader(open(path) if path=='case.csv' else gzip.open(path,'rt')):D[r['gid'],r['team']].append(r)
 for (i,t),rows in D.items():
  y=int(rows[0]['year']);cut=datetime.fromisoformat(rows[0]['cut']);day=rows[0]['day']
  ids=sorted([e for e in schedule_by_team[y,t] if games[e][0]<day and games[e][3]+timedelta(hours=6)<=cut],key=lambda e:games[e][3],reverse=True)[:10]
  assert len(ids)==10
  g=mapping[i];stamp=max((d for d in times[g,t] if d<cut),default=None)
  report=news.get((g,t,stamp),{})
  for r in rows:
   person=name(r['name']);h=[shift.get((mapping[e],t,person),[]) for e in ids];h=[a for a in h if a]
   avg=lambda v:sum(v)/max(len(v),1)
   r.update(stints=len(h),first_in=avg([min(z[0] for z in v)/60 for v in h]),close_share=avg([any(a<=2640<b for a,b in v) for v in h]),second_half=avg([any(a<=1450<b for a,b in v) for v in h]),shifts=avg([len(v) for v in h]),first_run=avg([(min(v)[1]-min(v)[0])/60 for v in h]))
   r['status']=report.get(person,'')
  for r in rows:
   s=r['status'];out=[v for v in rows if v!=r and v['status']=='Out'];active=[v for v in rows if v!=r and v['status']!='Out']
   r.update(reported=int(bool(stamp)),out=int(s=='Out'),doubt=int(s=='Doubtful'),question=int(s=='Questionable'),probable=int(s=='Probable'),available=int(s=='Available'),outminutes=sum(float(v['minutes']) for v in out),outshots=sum(float(v['usage36'])*float(v['minutes'])/36 for v in out),outcreator=sum(float(v['ast36'])*float(v['minutes'])/36 for v in out),sameout=sum(float(v['minutes']) for v in out if v['guard']==r['guard'] and v['center']==r['center']),active_stars=sum(float(v['minutes'])>=28 for v in active),active_power=sum(float(v['power']) for v in active),active_closers=sum(float(v['close_share'])>.5 for v in active),stamp=stamp.isoformat() if stamp else '')
   if i!='401910132' and not r['played'] and (g,t,name(r['name'])) in miss:r.update(played='0',actual_m='0',actual_p='0')
   yield r
with gzip.open('enriched.csv.gz','wt') as f:
 w=None
 for path in sorted(glob.glob('features*.csv.gz'))+['case.csv']:
  for r in features(path):
   if not w:w=csv.DictWriter(f,fieldnames=r.keys());w.writeheader()
   w.writerow(r)
  print(path,flush=True)
