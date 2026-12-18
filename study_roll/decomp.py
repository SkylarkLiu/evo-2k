"""Factor attribution: which players, which signals and which mechanisms carry the gain."""
import os, json, gzip
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
pd.set_option('display.width', 250)

P = pd.read_csv(os.path.join(HERE, 'players.csv.gz'), dtype={'gid': str, 'pid': str})
F = pd.read_pickle(os.path.join(HERE, 'rollfit.pkl'))
F = F[F.cadence == 'W'][['gid', 'pid', 'f1', 'f2', 'f3', 'f4', 'f5', 'g1', 'g2', 'g3', 'sh', 'lin2', 'lin3']]
M = P.merge(F, on=['gid', 'pid'], validate='one_to_one')
M['res'] = M.actual_p - M.e

print('=== 1. 校正量与真实残差的相关性（全部候选 / 原阵容入选者）')
rows = []
for y, g in M[~M.opened].dropna(subset=['actual_p']).groupby('year'):
    r = dict(year=y, n=len(g), res_mean=g.res.mean())
    for m in ['f1', 'f2', 'g1', 'g2', 'g3', 'f3', 'f4', 'f5', 'sh', 'lin2', 'lin3']:
        r[m] = np.corrcoef(g[m], g.res)[0, 1]
    s = g[g.selected]
    for m in ['f2', 'f3', 'f5', 'sh']:
        r[m + '_sel'] = np.corrcoef(s[m], s.res)[0, 1]
    rows.append(r)
print(pd.DataFrame(rows).round(3).to_string(index=False))

print('\n=== 2. 线性模型能解释多少树模型校正量（样本外）')
for y, g in M[~M.opened].groupby('year'):
    print(y, 'R2(lin3~f3)=%.3f' % (1 - ((g.f3 - g.lin3) ** 2).sum() / ((g.f3 - g.f3.mean()) ** 2).sum()),
          ' corr=%.3f' % np.corrcoef(g.f3, g.lin3)[0, 1],
          ' sd(f3)=%.3f sd(lin3)=%.3f' % (g.f3.std(), g.lin3.std()))

print('\n=== 3. 逐场换人归因（Wf3 对 base）')
recs = []
for y in range(2022, 2028):
    for g in map(json.loads, gzip.open(os.path.join(HERE, f'roll{y}.jsonl.gz'))):
        b = g['sol']['base']; z = g['sol'].get('Wf3')
        if not b or not z:
            continue
        drop = [j for j in b[:5] if j not in z[:5]]
        add = [j for j in z[:5] if j not in b[:5]]
        if not drop and not add and b[-1] == z[-1]:
            continue
        meta = g['meta']
        act = M[M.gid == g['gid']].set_index('pid')
        d = act.loc[drop]; a = act.loc[add]
        recs.append(dict(year=y, gid=g['gid'], day=g['day'],
                         cap_changed=b[-1] != z[-1],
                         n_drop=len(drop), n_add=len(add),
                         drop_actual=d.actual_p.sum(), add_actual=a.actual_p.sum(),
                         drop_pred=d.e.sum(), add_pred=a.e.sum(),
                         drop_corr=d.f3.sum(), add_corr=a.f3.sum(),
                         drop_res=d.res.sum(), add_res=a.res.sum(),
                         drop_over=(d.res < 0).sum(), add_under=(a.res > 0).sum(),
                         drop_dnp=int((d.played == 0).sum()), add_dnp=int((a.played == 0).sum()),
                         reports=g['report'] and sum(bool(s) for s in g['report'].values()),
                         base_dnp=int((act.loc[b[:5]].played == 0).sum())))
S = pd.DataFrame(recs)
S['gain'] = S.add_actual - S.drop_actual
S.to_csv(os.path.join(HERE, 'swaps.csv'), index=False)
print('换人场次', len(S), ' 合计基础分差', round(S.gain.sum(), 1))
print('其中换队长场次', int(S.cap_changed.sum()))
print('\n按赛季：')
print(S.groupby('year').agg(场次=('gain', 'size'), 基础分差合计=('gain', 'sum'),
                            场均=('gain', 'mean'), 换队长=('cap_changed', 'sum'),
                            剔除高估人数=('drop_over', 'sum'), 选入低估人数=('add_under', 'sum'),
                            剔除者DNP=('drop_dnp', 'sum'), 选入者DNP=('add_dnp', 'sum')).round(2).to_string())

print('\n按机制分组（场均基础分差）：')
for name, mask in [('剔除者被高估', S.drop_over > 0), ('剔除者未被高估', S.drop_over == 0),
                   ('选入者被低估', S.add_under > 0), ('选入者未被低估', S.add_under == 0),
                   ('换队长', S.cap_changed), ('未换队长', ~S.cap_changed),
                   ('双方有伤报', S.reports == 2), ('伤报不全', S.reports < 2),
                   ('原阵容含DNP', S.base_dnp > 0), ('原阵容无DNP', S.base_dnp == 0)]:
    z = S[mask]
    print(f'{name:14s} n={len(z):5d} 场均={z.gain.mean():7.3f} 合计={z.gain.sum():9.1f}')

print('\n=== 4. 校正量的校准（按校正方向分桶，样本外）')
z = M[~M.opened].dropna(subset=['actual_p'])
print('残差为负的比例 %.3f' % (z.res < 0).mean())
for m in ['f2', 'f3', 'f5', 'sh', 'lin3']:
    out = []
    for lo, hi in [(-99, -3), (-3, -1), (-1, 1), (1, 3), (3, 99)]:
        s = z[(z[m] >= lo) & (z[m] < hi)]
        out.append('%s:n=%d 均值残差=%.2f' % (f'[{lo},{hi})', len(s), s.res.mean() if len(s) else float('nan')))
    print(m, ' | '.join(out))

print('\n=== 5. 收益是否集中在原阵容含 DNP 的场次')
print(S.groupby(['year', S.base_dnp > 0]).gain.agg(['size', 'mean', 'sum']).round(2).to_string())
