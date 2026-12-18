"""Build the seven-season player-game feature table once.

Reuses study_reopt/learn.py features() so the rolling study stays directly
comparable with the frozen three-season model. Adds
  - label availability time = tipoff_utc + 6h (same six-hour completion proxy
    study_bounds / study_reopt use for the pre-game boundary)
  - observed labels (actual_p / played / actual_m) for every season
"""
import sys, os
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(os.path.join(HERE, '..', 'study_reopt'))
sys.path.insert(0, os.getcwd())
from pre import B, db, dt, timedelta          # noqa: E402
import pandas as pd                            # noqa: E402
from learn import features                     # noqa: E402


def main():
    d = features()
    tips = {i: dt.fromisoformat(t.replace('Z', '+00:00')) for i, t in
            db().execute('select espn_event_id,tipoff_utc from nba_hist_games')}
    d['avail'] = d.gid.map(tips) + timedelta(hours=6)
    obs = pd.read_csv(B + 'complete.csv.gz', usecols=['gid', 'pid', 'year', 'actual_p', 'played', 'actual_m'],
                      dtype={'gid': str, 'pid': str})
    d = d.merge(obs, on=['year', 'gid', 'pid'], how='left', validate='one_to_one')
    d.to_pickle(os.path.join(HERE, 'features.pkl'))
    print(d.shape)
    print(d.groupby('year').agg(n=('pid', 'size'), labelled=('actual_p', 'count'), opened=('opened', 'sum')))
    print('avail range', d.avail.min(), d.avail.max())


if __name__ == '__main__':
    main()
