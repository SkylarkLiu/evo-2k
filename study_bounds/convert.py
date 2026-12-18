import csv,json,gzip,hashlib,collections
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from src.nba_rules import calc_power_value
from pathlib import Path
tm={'GS':'GSW','NY':'NYK','SA':'SAS','UTAH':'UTA','WSH':'WAS','NO':'NOP'}
def num(x):return int(float(x or 0))
audit={}
for y in range(2021,2026):
 path=Path(f'../datasets/nba_hist_{y}.jsonl.gz')
 S={x['id']:x for x in csv.DictReader(open(f'raw/nba_schedule_{y}.csv'))}
 games={};players=[];cnt=collections.Counter();teams=collections.Counter()
 blocks=collections.defaultdict(list)
 for x in csv.DictReader(open(f'raw/player_box_{y}.csv')):
  i=x['game_id']
  if x['season_type']!='2' or num(x['team_id'])>30 or i in ['401607495','401734908']:continue
  t=tm.get(x['team_abbreviation'],x['team_abbreviation'])
  s=S[i];date=datetime.fromisoformat(s['date']);day=date.astimezone(ZoneInfo('America/New_York')).date().isoformat()
  a,h=[tm.get(s[k+'_abbreviation'],s[k+'_abbreviation']) for k in ('away','home')]
  assert t in (a,h) and s['status_type_completed'].lower()=='true'
  games[i]=dict(espn_event_id=i,season_year=y,season_type=2,game_date_et=day,slate_date_bjt=date.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat(),tipoff_utc=s['date'],game_key=a+'@'+h,away_team=a,home_team=h,away_score=num(s['away_score']),home_score=num(s['home_score']),completed=1,synced_at=datetime.fromtimestamp(Path(f'raw/player_box_{y}.csv').stat().st_mtime,timezone.utc).isoformat(),vegas_over_under=None,vegas_home_spread=None,vegas_details='',vegas_provider='')
  v=[num(x[k]) for k in 'minutes points rebounds assists steals blocks three_point_field_goals_made turnovers field_goals_made field_goals_attempted three_point_field_goals_attempted free_throws_made free_throws_attempted offensive_rebounds defensive_rebounds fouls plus_minus'.split()]
  if i=='401267209' and x['athlete_id']=='6622':v=[10,3,2,0,0,1,0,0,1,3,2,1,1,1,1,2,-14]
  z=dict(zip('minutes pts reb ast stl blk fg3m tov fgm fga fg3a ftm fta oreb dreb pf plus_minus'.split(),v))
  pw=calc_power_value(**{k:z[k] for k in 'pts reb ast stl blk fg3m tov'.split()})
  played=int(v[0]>0 or any(v[1:]))
  pos=x['athlete_position_abbreviation'][-1]
  assert pos in 'GFC'
  r=dict(espn_event_id=i,player_id=x['athlete_id'],player_name=x['athlete_display_name'],team=t,position=pos,played=played,starter=int(x['starter']=='true'),dnp_reason='' if played else x['reason'],dd=int(pw.double_double),td=int(pw.triple_double),actual_power=pw.total,**z)
  players.append(r);blocks[i,t].append(r)
 assert len(set((r['espn_event_id'],r['player_id']) for r in players))==len(players)
 for i,g in games.items():
  for k in ['away','home']:
   t=g[k+'_team'];teams[t]+=1;H=blocks[i,t]
   assert sum(p['pts'] for p in H)==g[k+'_score'] and sum(p['starter'] for p in H)==5 and sum(p['minutes'] for p in H)>=235,(i,t,H)
 assert len(teams)==30 and set(teams.values())=={72 if y==2021 else 82},teams
 with gzip.open(path,'wt') as f:
  for t,L in [('game',sorted(games.values(),key=lambda g:g['tipoff_utc'])),('stat',players)]:
   for r in L:print(json.dumps(dict(t=t,d=r),ensure_ascii=False,separators=(',',':')),file=f)
 audit[y]=dict(games=len(games),rows=len(players),played=sum(z['played'] for z in players),zero_minutes_points=sum(z['pts']!=0 and not z['played'] for z in players),sha256=hashlib.sha256(path.read_bytes()).hexdigest());print(y,audit[y],flush=True)
json.dump(audit,open('data_audit.json','w'),indent=2)
