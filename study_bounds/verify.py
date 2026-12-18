import json,hashlib,sqlite3,pathlib,pandas as pd
db=sqlite3.connect('file:seven.db?mode=ro',uri=True)
assert db.execute('pragma integrity_check').fetchone()[0]=='ok'
assert db.execute('select count(*) from nba_hist_games').fetchone()[0]==7625
a=json.load(open('data_audit.json'))
for y,row in a.items():assert row['sha256']==hashlib.sha256(pathlib.Path('../datasets/nba_hist_'+y+'.jsonl.gz').read_bytes()).hexdigest()
print(sum(row['rows'] for row in a.values()))
u=json.load(open('audit_10.json'))
print({k:sum(v[k] for v in u.values()) for k in ('checked_games','checked_player_records','violations')})
d=pd.read_csv('predictions.csv.gz')
assert d[d.gid==401910132].actual_p.isna().all()
assert (pd.to_datetime(d.stamp.dropna(),utc=True)<pd.to_datetime(d[d.stamp.notna()].cut,utc=True)).all()
d=d[d.gid.ne(401910132)]
a=d[d.alternative.eq(1)&d.played.notna()]
b=a[a.news_floor>0]
print(len(b),(b.actual_m<b.news_floor).mean(),len(a),len(d[d.alternative.eq(1)]))
s=pd.read_csv('swaps.csv')
assert not s.duplicated(['rule','gid']).any() and s.delta.notna().all()
for side in ['in','out']:
 x=s.merge(d[['gid','pid','captain','slot']],left_on=['gid',side+'_id'],right_on=['gid','pid'],validate='many_to_one')
 assert len(x)==len(s) and x.captain_y.eq(0).all() and x.slot.notna().eq(side=='out').all()
print('ok')
