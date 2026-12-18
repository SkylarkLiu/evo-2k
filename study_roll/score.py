"""Score every policy on frozen pre-game decisions against final box scores.

Identical scoring rules to study_reopt/score.py (same label source, same
missing-row zero imputation, same captain bonus).  Only the decision files
differ: study_roll/roll{y}.jsonl.gz instead of study_reopt decisions/control.
"""
import os, sys, json, gzip, csv, collections
HERE = os.path.dirname(os.path.abspath(__file__))
REOPT = os.path.join(HERE, '..', 'study_reopt')
BOUNDS = os.path.join(HERE, '..', 'study_bounds')
os.chdir(REOPT)
sys.path.insert(0, os.getcwd())
from pre import B, db, norm, dt                      # noqa: E402
import duckdb, pandas as pd                          # noqa: E402

ids = {r['gid']: r['nba'] for r in csv.DictReader(open(B + 'game_ids.csv'))}
ns = collections.defaultdict(set); act = collections.defaultdict(set); tc = collections.Counter()
for y, p, n in duckdb.sql(f"select season,player_id,name from '{B}raw/player_seasons_*.parquet'").fetchall():
    ns[y, norm(n)].add(p)
for g, t, p in duckdb.sql(f"select game_id,team_id,player_id from '{B}raw/player_game_status_*.parquet' where played").fetchall():
    act[g].add(p); tc[g, t] += 1
complete = collections.Counter(g for (g, t), n in tc.items() if n >= 5)
obs = {(i, t, j): (m, p, b, 0) for i, t, j, m, p, b in
       db().execute('select espn_event_id,team,player_id,minutes,actual_power,played from nba_hist_player_stats')}

L = []; P = []; A = []; bad = 0
for y in range(2022, 2028):
    for g in map(json.loads, gzip.open(os.path.join(HERE, f'roll{y}.jsonl.gz'))):
        sol = g.pop('sol'); meta = g.pop('meta'); stamps = g.pop('report')
        assert all(dt.fromisoformat(s) < dt.fromisoformat(g['cut']) for s in stamps.values() if s)
        i = g['gid']; nba = ids[i]; actual = {}; b = sol['base']
        g.update(reports=sum(bool(s) for s in stamps.values()), available=sum(a['opened'] for a in meta.values()))
        for j, a in meta.items():
            key = ns[y, norm(a['name'])]; v = obs.get((i, a['team'], j))
            if len(key) == 1 and complete[nba] == 2 and not key & act[nba]:
                if not v:
                    v = (0, 0, 0, 1)
                if v[2]:
                    bad += 1
            actual[j] = v
            m, p, played, imputed = v or (None,) * 4
            P.append({**g, 'pid': j, **a, 'selected': j in b, 'actual_m': m, 'actual_p': p,
                      'played': played, 'imputed': imputed})

        def score(z):
            if not z or not all(actual[j] for j in z):
                return {}
            power = sum(actual[j][1] for j in z[:5]); bonus = .5 * actual[z[-1]][1]
            return dict(score=power + bonus, bonus=bonus, dnp=sum(not actual[j][2] for j in z[:5]),
                        imp=sum(actual[j][3] for j in z[:5]), open=sum(meta[j]['opened'] for j in z[:5]),
                        salary=sum(meta[j]['salary'] for j in z[:5]))
        base = score(b)
        for tag, z in sol.items():
            a = score(z)
            if not b and z:
                A.append({**g, 'rule': tag, **a})
            if not a or not base:
                continue
            changed = set(z) != set(b) or z[-1] != b[-1]
            L.append({**g, 'rule': tag, 'changed': changed, 'captain': z[-1] != b[-1],
                      'line': '|'.join(meta[j]['name'] for j in z), 'delta': a['score'] - base['score'],
                      'base': base['score'], 'base_imp': base['imp'], 'base_dnp': base['dnp'],
                      'bonus_diff': a['bonus'] - base['bonus'],
                      'new_p': sum(actual[j][1] for j in z[:5] if meta[j]['opened']),
                      'new_dnp': sum(not actual[j][2] for j in z[:5] if meta[j]['opened']), **a})
print('conflicts', bad)
pd.DataFrame(A).to_csv(os.path.join(HERE, 'new_feasible.csv'), index=False)
pd.DataFrame(P).to_csv(os.path.join(HERE, 'players.csv.gz'), index=False)
pd.DataFrame(L).to_csv(os.path.join(HERE, 'results.csv.gz'), index=False)
print('rows', len(L), 'players', len(P))
