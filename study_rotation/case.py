import sqlite3,json
from replay import features
db=sqlite3.connect('file:../data/evo2k.db?mode=ro',uri=True)
s=json.loads(db.execute("select snapshot from nba_pregame where game_key='ATL@DEN' and slate_date='2026-12-18'").fetchone()[0])
d={p['player_id']:p for p in s['raw']}
ps=[dict(id=x['player_id'],name=x['name'],team=x['team'],pos=x['eligible_positions'],m=x['projected_minutes'],avg=d[x['player_id']]['avg_minutes'],hist={a['event_id']:a['min'] for a in d[x['player_id']]['l10_log']}) for x in s['rec']['available_players']]
features(ps)
for p in ps:
 if p['team']=='ATL' and p['m']>=25: print(s['rec']['generated_at'],p)
