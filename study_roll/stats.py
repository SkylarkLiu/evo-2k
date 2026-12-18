"""Paired day-block bootstrap over every policy, overall and by season."""
import os
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
d = pd.read_csv(os.path.join(HERE, 'results.csv.gz'))
assert not d.duplicated(['rule', 'gid']).any()
assert (d.salary <= 100000).all()
print('games', d.gid.nunique(), 'rules', sorted(d.rule.unique()))

PAIRS = [('Wf1', 'base'), ('Wf2', 'base'), ('Wf3', 'base'), ('Wf4', 'base'), ('Wf5', 'base'),
         ('Wg1', 'base'), ('Wg2', 'base'), ('Wg3', 'base'),
         ('Wg1', 'Wf2'), ('Wg2', 'Wf2'), ('Wg3', 'Wf2'), ('Wg3', 'Wf3'),
         ('Wsh', 'base'), ('Wlin1', 'base'), ('Wlin2', 'base'), ('Wlin3', 'base'),
         ('Wlin2', 'Wf2'), ('Wlin3', 'Wf3'), ('Whalf', 'base'), ('Wflip', 'base'), ('Wfix', 'base'),
         ('Sf2', 'base'), ('Sf5', 'base'),
         ('Wf2', 'Wf1'), ('Wf3', 'Wf2'), ('Wf4', 'Wf3'), ('Wf5', 'Wf4'),
         ('Wf5', 'Wsh'), ('Wf5', 'Whalf'), ('Wf5', 'Wfix'), ('Wf5', 'Sf5'), ('Sf5', 'Wf2'),
         ('Wf5R', 'base'), ('Wf5D', 'base'), ('Wf5RD', 'base'), ('Wf5RDB', 'base'),
         ('Wf5R', 'Wf5'), ('Wf5D', 'Wf5'), ('Wf5RD', 'Wf5'), ('Wf5RDB', 'Wf5'),
         ('R', 'base'), ('D', 'base'), ('RD', 'base'), ('RDB', 'base'),
         ('LU', 'base'), ('LU', 'Wf5'), ('frozenU', 'base'), ('frozenU', 'Wf5'), ('frozenU', 'Sf5')]


def block_ci(delta, day, reps=5000, seed=137):
    days = delta.groupby(day).sum(); sz = delta.groupby(day).size().values
    if len(days) < 2:
        return np.nan, np.nan
    w = np.random.default_rng(seed).multinomial(len(days), np.full(len(days), 1 / len(days)), reps)
    q = np.quantile((w @ days.values) / (w @ sz)[:, None], [.025, .975])
    return q[0], q[1]


def run(z, period):
    a = z.pivot(index='gid', columns='rule', values='score')
    day = z[z.rule == 'base'].set_index('gid').day
    lines = z.pivot(index='gid', columns='rule', values='line')
    rows = []
    for s, t in PAIRS:
        if s not in a or t not in a:
            continue
        idx = a[[s, t]].dropna().index
        if not len(idx):
            continue
        v = (a[s] - a[t]).loc[idx]
        lo, hi = block_ci(v, day.loc[idx])
        key = lambda l: sorted(l.split('|')[:5]) + [l.split('|')[-1]]
        ks, kt = lines[s].loc[idx].map(key), lines[t].loc[idx].map(key)
        change = ks != kt
        cap = lines[s].loc[idx].str.split('|').str[-1] != lines[t].loc[idx].str.split('|').str[-1]
        ys = z[z.rule == s].set_index('gid').loc[idx]
        xs = z[z.rule == t].set_index('gid').loc[idx]
        rows.append(dict(period=period, rule=s, ref=t, n=len(v), changed=int(change.sum()),
                         win=int((v > 0).sum()), loss=int((v < 0).sum()), tie=int((v == 0).sum()),
                         mean=v.mean(), lo=lo, hi=hi, perswap=v[change].mean() if change.any() else np.nan,
                         score=ys.score.mean(), bonus=(ys.bonus - xs.bonus).mean(),
                         captain=int(cap.sum()), dnp=int((ys.dnp - xs.dnp).sum()),
                         no_inf=v[(ys.imp + xs.imp) == 0].mean(), full_rep=v[ys.reports == 2].mean(),
                         top1=v.abs().nlargest(max(1, len(v) // 100)).sum() / v.abs().sum()))
    return pd.DataFrame(rows)


out = [run(d, 'all'), run(d[d.year >= 2024], '2024-27'), run(d[d.year.isin([2026, 2027])], 'last2')]
out += [run(z, str(y)) for y, z in d.groupby('year')]
r = pd.concat(out, ignore_index=True)
r.to_csv(os.path.join(HERE, 'summary.csv'), index=False, float_format='%.6f')
cols = ['period', 'rule', 'ref', 'n', 'changed', 'win', 'loss', 'mean', 'lo', 'hi', 'perswap', 'bonus', 'dnp']
pd.set_option('display.width', 250)
print(r[r.period == 'all'][cols].round(3).to_string(index=False))
