"""Rolling (expanding-window) training with strict forward validation.

Every prediction for a game is produced by a model whose training set only
contains player-games whose result was already observable at that game's own
cutoff.  Label availability uses the same six-hour-after-tipoff completion
proxy as study_bounds / study_reopt.

Two cadences are produced:
  W*  weekly retraining  (anchor = earliest cutoff of a 7-day block)
  S*  season retraining  (anchor = earliest cutoff of the target season)

Feature ladders (all HistGradientBoostingRegressor, same hyper-parameters as
study_reopt/learn.py, corrections clipped to +-6):
  f1  salary / position eligibility / injury-report flags
  f2  f1 + original prediction, minutes, availability history      (= C)
  f3  f2 + last-five / previous-five window statistics
  f4  f3 + tactical role-change signals (load, shift, powerdiff, role, decay) (= T)
  f5  f4 + return-from-absence signals                              (= U)
  sh  f5 trained on residuals permuted inside each season (null control)

Opened minimum-salary players get rolling `value` / `chance` models (L).
"""
import os, sys, json, gzip
from datetime import timedelta
import numpy as np
import pandas as pd
from concurrent.futures import ProcessPoolExecutor
from sklearn.ensemble import HistGradientBoostingRegressor as H
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

HERE = os.path.dirname(os.path.abspath(__file__))
REOPT = os.path.join(HERE, '..', 'study_reopt')
BOUNDS = os.path.join(HERE, '..', 'study_bounds')
TEST_YEARS = range(2022, 2028)

F1 = ['salary', 'g', 'c', 'question', 'reported']
F2 = F1 + ['e', 'minutes', 'prob', 'l10', 'avgmin', 'appear', 'recent']
WIN = ['newstarter', 'newminutes', 'newactual_power', 'newast', 'newfga', 'newfta',
       'newtov', 'newreb', 'newstl', 'newblk', 'newppm',
       'oldstarter', 'oldminutes', 'oldactual_power', 'oldast', 'oldfga', 'oldfta',
       'oldtov', 'oldreb', 'oldstl', 'oldblk', 'oldppm', 'newest']
ROLE = ['load', 'shift', 'powerdiff', 'role', 'decay']
RET = ['carry', 'prior_min', 'extra_min', 'injury', 'k', 'absence', 'main']
STRUCT = ['newstarter', 'newminutes', 'oldstarter', 'oldminutes', 'newest']
OUTPUT = ['newactual_power', 'oldactual_power', 'newppm', 'oldppm']
USAGE = ['newast', 'newfga', 'newfta', 'newtov', 'newreb', 'newstl', 'newblk',
         'oldast', 'oldfga', 'oldfta', 'oldtov', 'oldreb', 'oldstl', 'oldblk']
LADDER = {'f1': F1, 'f2': F2, 'f3': F2 + WIN, 'f4': F2 + WIN + ROLE, 'f5': F2 + WIN + ROLE + RET,
          'g1': F2 + STRUCT, 'g2': F2 + OUTPUT, 'g3': F2 + USAGE}
LOW = F2 + WIN + ROLE          # features for the opened minimum-salary models

PARAMS = dict(max_iter=90, max_leaf_nodes=12, min_samples_leaf=180, learning_rate=.065,
              l2_regularization=10, random_state=3, early_stopping=False)
LOW_PARAMS = dict(max_iter=40, max_leaf_nodes=5, min_samples_leaf=100, learning_rate=.06,
                  random_state=3, early_stopping=False)


def games():
    rows = []
    for y in range(2021, 2028):
        for g in map(json.loads, gzip.open(os.path.join(REOPT, f'decisions{y}.jsonl.gz'))):
            rows.append(dict(gid=g['gid'], year=y, day=g['day'], cut=g['cut']))
    return pd.DataFrame(rows)


def blocks(gm, cadence):
    """Return [(anchor_cut, [gids])] with anchor = earliest cutoff of the block."""
    gm = gm[gm.year.isin(TEST_YEARS)].copy()
    gm['cut'] = pd.to_datetime(gm.cut, utc=True)
    gm = gm.sort_values('cut')
    out = []
    if cadence == 'season':
        for y, z in gm.groupby('year'):
            out.append((z.cut.min(), list(z.gid)))
    else:
        # weekly blocks, never spanning a season boundary (an off-season gap must not
        # force the first games of a new season onto a model frozen months earlier)
        for y, z in gm.groupby('year'):
            days = sorted(z.day.unique())
            for i in range(0, len(days), 7):
                chunk = z[z.day.isin(days[i:i + 7])]
                if len(chunk):
                    out.append((chunk.cut.min(), list(chunk.gid)))
    return out


def _num(df, cols):
    x = df[cols].copy()
    for c in cols:
        if x[c].dtype == bool or x[c].dtype == object:
            x[c] = x[c].astype(float)
    return x


def work(job):
    cadence, anchor, gids = job
    d = pd.read_pickle(os.path.join(HERE, 'features.pkl'))
    low = pd.read_csv(os.path.join(REOPT, 'players.csv.gz'), usecols=['gid', 'pid', 'year', 'played', 'actual_p'],
                      dtype={'gid': str, 'pid': str})
    d = d.merge(low.rename(columns={'played': 'low_played', 'actual_p': 'low_actual'}),
                on=['year', 'gid', 'pid'], how='left', validate='one_to_one')
    train = d[(d.avail <= anchor) & ~d.opened].dropna(subset=['actual_p'])
    test = d[d.gid.isin(gids)]
    res = test[['year', 'gid', 'pid', 'opened', 'e', 'actual_p', 'played']].copy()
    res['cadence'] = cadence
    res['anchor'] = anchor
    res['train_rows'] = len(train)
    if len(train) < 2000:
        return res
    y = train.actual_p - train.e
    for name, cols in LADDER.items():
        m = H(**PARAMS).fit(_num(train, cols), y)
        res[name] = m.predict(_num(test, cols)).clip(-6, 6)
    # linear recalibration probes: how much of the tree correction is simple shrinkage?
    for name, cols in [('lin1', ['e']), ('lin2', F2), ('lin3', F2 + WIN)]:
        sc = StandardScaler().fit(_num(train, cols))
        m = Ridge(alpha=1.0).fit(sc.transform(_num(train, cols)), y)
        res[name] = m.predict(sc.transform(_num(test, cols))).clip(-6, 6)
    # null control: residuals permuted inside each training season
    yshuf = y.groupby(train.year.values).transform(lambda s: np.random.default_rng(11).permutation(s.values))
    m = H(**PARAMS).fit(_num(train, LADDER['f5']), yshuf)
    res['sh'] = m.predict(_num(test, LADDER['f5'])).clip(-6, 6)
    # opened minimum-salary players
    ltr = d[(d.avail <= anchor) & d.opened].dropna(subset=['low_played'])
    if len(ltr) >= 300:
        for key, target, hi in [('value', 'low_actual', 6), ('chance', 'low_played', 1)]:
            m = H(**LOW_PARAMS).fit(_num(ltr, LOW), ltr[target].astype(float))
            res[key] = m.predict(_num(test, LOW)).clip(0, hi)
    return res


def main():
    gm = games()
    jobs = [('W', a, g) for a, g in blocks(gm, 'week')] + [('S', a, g) for a, g in blocks(gm, 'season')]
    print('blocks', len(jobs), flush=True)
    with ProcessPoolExecutor(8) as pool:
        parts = list(pool.map(work, jobs, chunksize=1))
    out = pd.concat(parts, ignore_index=True)
    assert not out.duplicated(['cadence', 'gid', 'pid']).any()
    out.to_pickle(os.path.join(HERE, 'rollfit.pkl'))
    print(out.groupby('cadence').size())
    print(out.groupby(['cadence', 'year']).train_rows.agg(['min', 'max']))


if __name__ == '__main__':
    main()
