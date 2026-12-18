from extract import *
from case_clock import prep_replay,Source
from collections import defaultdict
db=sqlite3.connect('file:seven.db?mode=ro',uri=True);db.row_factory=sqlite3.Row
def demo():
 gs=[dict(r) for r in db.execute('select * from nba_hist_games where season_year=2027 and completed=1 and season_type=2 order by game_date_et,tipoff_utc')]
 gs.append(dict(season_year=2027,game_date_et='2026-12-17',slate_date_bjt='2026-12-18',tipoff_utc='2026-12-18T02:00:00Z',game_key='ATL@DEN',away_team='ATL',home_team='DEN',espn_event_id='401910132'))
 stt=defaultdict(list)
 for r in db.execute('select * from nba_hist_player_stats'):stt[r['espn_event_id']].append(dict(r))
 g=prep_replay()(Source(gs,stt),season_year=2027)['games'][-1]
 assert g['espn_event_id']=='401910132' and not g['actual_boxscore']['players']
 g.update(year=2027,partition='case')
 for p in g['pregame_players']:p['cutoff_bjt']=g['cutoff']
 return collect(g,{(r["espn_event_id"],r["player_id"],r["team"]):r for r in db.execute("select * from nba_hist_player_stats")})
r,l=demo()
with open('case.csv','w') as f:
 w=csv.DictWriter(f,fieldnames=r[0]);w.writeheader();w.writerows(r)
