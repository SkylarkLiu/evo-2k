import sqlite3
from test_return import *
s=json.loads(sqlite3.connect('file:../data/evo2k.db?mode=ro',uri=True).execute("select snapshot from nba_pregame where game_key='ATL@DEN' and slate_date='2026-12-18'").fetchone()[0])
raw={p['player_id']:p for p in s['raw']}
cand=[R.PlayerCandidate(**{k:v for k,v in x.items() if k in R.PlayerCandidate.__dataclass_fields__}) for x in s['rec']['available_players']]
r,e=flags(s['raw'],cand,dt('2026-12-17T10:00:00+08:00'),'2026-12-17',2027)
from pairs import pairs
b,L=pairs(s['raw'],cand,dict(id='card',day='2026-12-17',year=2027,game='ATL@DEN',cut='2026-12-17T11:24:11+08:00',group='case'))
json.dump([{},b,L],open('card.json','w'))
print([x for x in L if 'Flemings' in x['sub']])
