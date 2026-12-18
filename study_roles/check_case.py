from roles import *
s=json.loads(sqlite3.connect('file:../data/evo2k.db?mode=ro',uri=True).execute("select snapshot from nba_pregame where game_key='ATL@DEN' and slate_date='2026-12-18'").fetchone()[0])
raw={p['player_id']:p for p in s['raw']}
cand=[R.PlayerCandidate(**{k:v for k,v in x.items() if k in R.PlayerCandidate.__dataclass_fields__}) for x in s['rec']['available_players']]
ps={x.player_id:dict(id=x.player_id,name=x.name,team=x.team,pos=x.eligible_positions,s=x.salary,e=x.expected_power,m=x.projected_minutes,avg=x.avg_minutes,hist={a['event_id']:a['min'] for a in raw[x.player_id]['l10_log']}) for x in cand}
features(list(ps.values()))
for i,p in ps.items():
 history(p,raw[i]['team_last10_ids'],'2026-12-17T10:00:00+08:00','2026-12-17')
 if i in ('4397183','5149077','4397020'):print(p)
pairs,sol=decide(ps,cand)
print(s['rec']['generated_at'],[(a['name'],b['name'],sc) for a,b,sc in pairs])
for k,l in sol.items():print(k,[ps[i]['name'] for i in l],sum(ps[i]['e'] for i in l[:5])+.5*ps[l[-1]]['e'])
