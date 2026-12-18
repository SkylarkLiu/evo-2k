import pandas as pd,json,gzip
from datetime import datetime as dt
d=pd.read_csv('results.csv.gz')
G=[];N=[]
for y in range(2021,2028):
 path=('control' if y>=2024 else 'decisions')+str(y)+'.jsonl.gz'
 for g in map(json.loads,gzip.open(path)):
  b=g['sol']['base'];m=g['meta'];cut=dt.fromisoformat(g['cut'])
  assert all(not stamp or dt.fromisoformat(stamp)<cut for stamp in g['report'].values())
  for tag,z in g['sol'].items():
   if not z:continue
   assert len(set(z[:5]))==5 and z[-1] in z[:5] and sum(m[j]['salary'] for j in z[:5])<=100000
   assert all(m[j]['status'] not in ('Out','Doubtful') for j in z)
  G.append([y,int(g['gid']),bool(b),sum(bool(s) for s in g['report'].values()),sum(v['opened'] for v in m.values())])
  if y>=2024 and b and any(m[j]['opened'] for j in g['sol']['LU']):
   N.append({'gid':int(g['gid']),'day':g['day'],'game':g['game'],'new_player':','.join(m[j]['name'] for j in g['sol']['LU'][:5] if m[j]['opened'])})
a=pd.DataFrame(G,columns=['year','gid','feasible','reports','options'])
assert a.gid.nunique()==len(a)==6507
a['scored']=a.gid.isin(d[d.rule=='base'].gid)
a.groupby('year').agg(dict(gid='size',feasible='sum',scored='sum',reports='sum',options='sum')).to_csv('audit.csv')
print(a.sum())
n=pd.DataFrame(N)
for tag in ('base','U','LU'):
 n=n.merge(d[d.rule==tag][['gid','line','score','bonus','dnp','salary','new_p','new_dnp']].add_suffix('_'+tag),left_on='gid',right_on='gid_'+tag)
n['gain']=n.score_LU-n.score_U
n.to_csv('minimum.csv',index=False)
print(n.groupby('new_dnp_LU').gain.agg(['size','mean','sum']))
print(n.gain.sum(),n.new_p_LU.sum(),(n.bonus_LU-n.bonus_U).sum())
print(d[d.rule.isin(['base','LU','fixed','U'])&d.year.ge(2024)].groupby('rule').agg({'score':'mean','dnp':'sum'}))
