import sqlite3
from test_return import *
s=json.loads(sqlite3.connect('file:../data/evo2k.db?mode=ro',uri=True).execute("select snapshot from nba_pregame where game_key='ATL@DEN' and slate_date='2026-12-18'").fetchone()[0])
raw={p['player_id']:p for p in s['raw']}
cand=[R.PlayerCandidate(**{k:v for k,v in x.items() if k in R.PlayerCandidate.__dataclass_fields__}) for x in s['rec']['available_players']]
r,e=flags(s['raw'],cand,dt('2026-12-17T10:00:00+08:00'),'2026-12-17',2027)
for p in r:
 if p['kind']=='injury' and p['team']=='ATL':print(p)
ss,fx=decide(r,cand)
print(ss,fx)
for k,l in ss.items():print(k,[next(x.name for x in cand if x.player_id==i) for i in l])
