"""Re-solve every game under the rolling corrections and the rule combinations.

Pre-game boundary: the candidate pool, features and corrections all come from
data observable before each game's own cutoff (see study_reopt/pre.py asserts
and study_roll/roll.py anchors).  Nothing here reads the game's own result.
"""
import os, sys, json, gzip, pickle
from dataclasses import replace
HERE = os.path.dirname(os.path.abspath(__file__))
REOPT = os.path.join(HERE, '..', 'study_reopt')
os.chdir(REOPT)
sys.path.insert(0, os.getcwd())
sys.path.insert(0, HERE)
import pandas as pd                                   # noqa: E402
from pre import R                                     # noqa: E402
from solve import stream                              # noqa: E402
from concurrent.futures import ProcessPoolExecutor    # noqa: E402

YEARS = range(2022, 2028)
# name -> (cadence, model, scale, rule code, opened, fixed captain)
POLICIES = {
    'Wf1': ('W', 'f1', 1, '', False, False),
    'Wf2': ('W', 'f2', 1, '', False, False),
    'Wf3': ('W', 'f3', 1, '', False, False),
    'Wf4': ('W', 'f4', 1, '', False, False),
    'Wf5': ('W', 'f5', 1, '', False, False),
    'Wg1': ('W', 'g1', 1, '', False, False),
    'Wg2': ('W', 'g2', 1, '', False, False),
    'Wg3': ('W', 'g3', 1, '', False, False),
    'Wsh': ('W', 'sh', 1, '', False, False),
    'Wlin1': ('W', 'lin1', 1, '', False, False),
    'Wlin2': ('W', 'lin2', 1, '', False, False),
    'Wlin3': ('W', 'lin3', 1, '', False, False),
    'Whalf': ('W', 'f5', .5, '', False, False),
    'Wflip': ('W', 'f5', -1, '', False, False),
    'Wfix': ('W', 'f5', 1, '', False, True),
    'Sf2': ('S', 'f2', 1, '', False, False),
    'Sf5': ('S', 'f5', 1, '', False, False),
    'Wf5R': ('W', 'f5', 1, 'R', False, False),
    'Wf5D': ('W', 'f5', 1, 'D', False, False),
    'Wf5RD': ('W', 'f5', 1, 'RD', False, False),
    'Wf5RDB': ('W', 'f5', 1, 'RDB', False, False),
    'LU': ('W', 'f5', 1, '', True, False),
    'frozenU': ('F', 'U', 1, '', False, False),
}


def load_fit():
    f = pd.read_pickle(os.path.join(HERE, 'rollfit.pkl'))
    f = f[f.cadence == 'W'].set_index(['gid', 'pid'])
    s = pd.read_pickle(os.path.join(HERE, 'rollfit.pkl'))
    s = s[s.cadence == 'S'].set_index(['gid', 'pid'])
    z = pd.read_csv(os.path.join(REOPT, 'fitted.csv.gz'), dtype={'gid': str, 'pid': str}).set_index(['gid', 'pid'])
    return f, s, z


def run(y):
    W, S, F = load_fit()
    out = os.path.join(HERE, f'roll{y}.jsonl.gz')
    with gzip.open(out, 'wt', compresslevel=3) as fh:
        for g, raw in zip(map(json.loads, gzip.open(f'decisions{y}.jsonl.gz')), stream(y), strict=True):
            i, _, cut, game, stamps, cand, h, inj, status = raw
            assert i == g['gid']
            by = {x.player_id: x for x in cand}
            m = g['meta']
            sol = {k: g['sol'][k] for k in ('base', 'R', 'D', 'RD', 'B', 'RDB') if k in g['sol']}
            anchor = None
            cache = {}
            for name, (cad, mdl, scale, code, opened, fixed) in POLICIES.items():
                if cad == 'F' and y < 2024:
                    continue
                src = {'W': W, 'S': S, 'F': F}[cad]
                pool = []
                ok = True
                for j, a in m.items():
                    x = by[j]
                    if (i, j) not in src.index:
                        ok = False
                        break
                    v = src.loc[(i, j)]
                    if a['opened']:
                        if not opened:
                            continue
                        if pd.isna(v.get('value')):
                            continue
                        x = replace(x, is_available=True, availability='ACTIVE',
                                    expected_power=round(float(v['value']), 2),
                                    play_probability=round(float(v['chance']), 4))
                    elif mdl:
                        c = float(v[mdl]) * scale
                        if code:
                            adj = (a['role'] if 'R' in code else 0) + (a['decay'] if 'D' in code else 0)
                            if 'B' in code and a.get('injury'):
                                adj += a['ret']
                            c += max(-5, min(5, adj))
                        if c:
                            x = replace(x, expected_power=round(max(0, x.expected_power + c), 2))
                    if fixed and sol['base'] and j == sol['base'][-1]:
                        x = replace(x, expected_power=x.expected_power + 1000)
                    pool.append(x)
                if not ok:
                    continue
                key = tuple((x.player_id, x.expected_power, x.play_probability) for x in pool)
                if key not in cache:
                    r = R._solve_exact_top_k(pool, top_k=3, max_questionable=1, punt_risk_lambda=1.,
                                             captain_mult=1. if fixed else 1.5)
                    line = []
                    if r:
                        z = r[0][1]
                        assert not R.validate_lineup(z) and sum(a.availability == 'QUESTIONABLE' for a in z.values()) <= 1
                        line = [z[s].player_id for s in R.SLOTS] + \
                               [max((z[s] for s in R.SLOTS), key=lambda a: (a.expected_power, a.l10_avg_power)).player_id]
                    cache[key] = line
                sol[name] = cache[key]
            anchor = str(W.loc[(i, list(m)[0]), 'anchor'])
            rec = dict(gid=i, day=g['day'], year=y, cut=cut, game=game, report=stamps, meta=m, sol=sol,
                       anchor=anchor)
            print(json.dumps(rec, separators=(',', ':')), file=fh)
    print(y, flush=True)


if __name__ == '__main__':
    with ProcessPoolExecutor(6) as pool:
        list(pool.map(run, YEARS))
