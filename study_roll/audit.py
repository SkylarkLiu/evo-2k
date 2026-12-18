"""Boundary and integrity audit for the rolling study."""
import os, json, gzip, pickle, collections
from datetime import datetime as dt, timedelta
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
REOPT = os.path.join(HERE, '..', 'study_reopt')

F = pd.read_pickle(os.path.join(HERE, 'rollfit.pkl'))
feat = pd.read_pickle(os.path.join(HERE, 'features.pkl'))
cut = {}
for y in range(2021, 2028):
    for g in map(json.loads, gzip.open(os.path.join(REOPT, f'decisions{y}.jsonl.gz'))):
        cut[g['gid']] = (y, g['day'], dt.fromisoformat(g['cut']))

print('--- 1. 每个预测只使用截点前已可观测的标签')
bad = 0; rows = []
lab = feat[~feat.opened].dropna(subset=['actual_p'])
for (cad, gid), z in F.groupby(['cadence', 'gid']):
    y, day, c = cut[gid]
    anchor = z.anchor.iloc[0]
    assert anchor <= c, (gid, anchor, c)
    rows.append((cad, y, gid, anchor, c, int(z.train_rows.iloc[0])))
A = pd.DataFrame(rows, columns=['cadence', 'year', 'gid', 'anchor', 'cut', 'train_rows'])
for (cad, anchor), z in A.groupby(['cadence', 'anchor']):
    n = int((lab.avail <= anchor).sum())
    assert n == int(z.train_rows.iloc[0]), (cad, anchor, n, z.train_rows.iloc[0])
print('预测块数', len(A), '；每个锚点的训练行数与 avail<=anchor 的标签数逐块一致')
print('anchor 与 cut 的最大间隔(天):', round((A.cut - A.anchor).dt.total_seconds().max() / 86400, 2))
print(A.groupby(['cadence', 'year']).size().unstack(0).to_string())

print('\n--- 2. 训练集与目标场次不重叠')
avail = feat.groupby('gid').avail.first()
for cad in ('W', 'S'):
    z = F[F.cadence == cad]
    m = z.merge(avail.rename('avail_game'), left_on='gid', right_index=True)
    assert (m.avail_game > m.anchor).all()
print('OK：所有被预测场次自身的标签可用时间都晚于其模型锚点')

print('\n--- 3. 决策与阵容约束')
G = []
for y in range(2022, 2028):
    for g in map(json.loads, gzip.open(os.path.join(HERE, f'roll{y}.jsonl.gz'))):
        m = g['meta']; c = dt.fromisoformat(g['cut'])
        assert all(not s or dt.fromisoformat(s) < c for s in g['report'].values())
        assert dt.fromisoformat(g['anchor']) <= c
        for tag, z in g['sol'].items():
            if not z:
                continue
            assert len(set(z[:5])) == 5 and z[-1] in z[:5]
            assert sum(m[j]['salary'] for j in z[:5]) <= 100000
            assert all(m[j]['status'] not in ('Out', 'Doubtful') for j in z)
        G.append((y, g['gid'], bool(g['sol']['base']), sum(bool(s) for s in g['report'].values())))
G = pd.DataFrame(G, columns=['year', 'gid', 'feasible', 'reports'])
assert G.gid.nunique() == len(G)
print(G.groupby('year').agg(场次=('gid', 'size'), 基线可解=('feasible', 'sum'), 有伤报队场=('reports', 'sum')).to_string())
print('总场次', len(G), ' 基线可解', int(G.feasible.sum()))

print('\n--- 4. 评分覆盖')
d = pd.read_csv(os.path.join(HERE, 'results.csv.gz'))
print('评分场次', d.gid.nunique(), ' 规则数', d.rule.nunique())
print(d.groupby('rule').gid.nunique().to_string())
