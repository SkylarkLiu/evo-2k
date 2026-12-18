import pandas as pd,numpy as np
d=pd.read_csv('results.csv.gz');p=pd.read_csv('players.csv.gz')
assert not d.duplicated(['rule','gid']).any()
g=d[d.rule=='base'];print(len(g),g.score.mean(),g.available.gt(0).sum(),g.reports.sum())
assert (d.salary<=100000).all()
rows=[]
for key,z in [('seven',d[~d.rule.isin(['C','T','U','L','LC','LT','LU','fixed','cautious','norecent','penalty','fringe','fringeOnly'])]),('early',d[d.year<=2023]),('test',d[d.year>=2024])]+list(d.groupby('year')):
 a=z.pivot(index='gid',columns='rule',values='score')
 assert not a.isna().any().any()
 b=z[z.rule=='base'].set_index('gid').loc[a.index]
 pairs=[(s,'base') for s in a if s!='base']+[v for v in [('MRD','RD'),('MRDB','RDB'),('MRDB','MRD'),('MRD','M'),('T','C'),('U','T'),('LU','U'),('LT','T'),('LU','LC'),('LU','LT'),('LU','L'),('LU','fixed'),('fringe','U'),('LU','norecent'),('LU','penalty')] if v[0] in a]
 delta=pd.DataFrame({s+'-'+t:a[s]-a[t] for s,t in pairs})
 if len(a):
  days=delta.groupby(b.day).sum();sz=b.groupby('day').size().values
  w=np.random.default_rng(137).multinomial(len(days),np.full(len(days),1/len(days)),5000)
  ci=np.quantile((w@days.values)/(w@sz)[:,None],[.025,.975],axis=0)
 else:ci=np.full((2,len(pairs)),np.nan)
 lookup={k:v.set_index('gid').loc[a.index] for k,v in z.groupby('rule')}
 for n,(s,t) in enumerate(pairs):
  y=lookup[s];x=lookup[t];v=delta.iloc[:,n]
  change=y.changed if t=='base' else (y.line.map(lambda l:sorted(l.split('|')[:5])+[l.split('|')[-1]])!=x.line.map(lambda l:sorted(l.split('|')[:5])+[l.split('|')[-1]]))
  rows.append(dict(period=key,rule=s,ref=t,n=len(v),changed=change.sum(),win=(v>0).sum(),loss=(v<0).sum(),mean=v.mean(),lo=ci[0,n],hi=ci[1,n],perswap=v[change].mean(),score=y.score.mean(),bonus=(y.bonus-x.bonus).mean(),captain=y.captain.sum(),dnp=(y.dnp-x.dnp).sum(),added=y.open.sum(),zero=y.new_dnp.sum(),added_score=y.new_p.sum(),no_inference=v[(y.imp+x.imp)==0].mean(),full_reports=v[y.reports==2].mean()))
r=pd.DataFrame(rows);r.to_csv('summary.csv',index=False,float_format='%.6f')
print(r[(r.period=='test')|((r.period=='seven')&r.rule.isin(['B','D','M','Z','MRD','MRDB','R']))]['period rule ref n changed win loss mean lo hi perswap bonus added zero no_inference'.split()].round(3).to_string(index=False))
rows=[]
for period,h in [('seven',p),('test',p[p.year>=2024])]+list(p.groupby('year')):
 for tag,c in [('any',h.injury.eq(True)),('carry4',h.injury.eq(True)&h.carry.ge(4)),('long',h.injury.eq(True)&h.carry.ge(4)&h.absence.ge(2)),('return1',h.injury.eq(True)&h.carry.ge(4)&h.k.eq(1)),('return2',h.injury.eq(True)&h.carry.ge(4)&h.k.eq(2)),('decay',h.decay.lt(0)),('roleup',h.role.gt(0)),('roledown',h.role.lt(0))]:
  for group,k in [('all',c),('played',c&h.played.eq(1)),('picked',c&h.selected)]:
   a=h[k].dropna(subset=['actual_m'])
   e=a.minutes-a.actual_m;v=a.e-a.actual_p
   rows.append(dict(period=period,tag=tag,group=group,n=len(a),proj=a.minutes.mean(),actual=a.actual_m.mean(),bias=e.mean(),mae=e.abs().mean(),half_mae=(e-.5*a.carry).abs().mean(),power_bias=v.mean(),pmae=v.abs().mean(),adjusted=(v+(a.decay if tag=='decay' else a.role if tag.startswith('role') else a.ret)).abs().mean()))
pd.DataFrame(rows).to_csv('signals.csv',index=False,float_format='%.4f')
