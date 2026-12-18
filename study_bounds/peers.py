import pandas as pd,glob,numpy as np
D=pd.read_csv('predictions.csv.gz')
z=pd.concat([pd.read_csv(f) for f in sorted(glob.glob('legal*.csv')) if int(f[5:9])>=2024])
for s in ['a','b']:
 z=z.merge(D.add_prefix(s),left_on=['gid','out_id' if s=='a' else 'in_id'],right_on=[s+'gid',s+'pid'],validate='many_to_one')
z=z[(z.ateam==z.bteam)&(z.aguard==z.bguard)&(z.acenter==z.bcenter)&(z.asalary-z.bsalary).abs().le(4000)&(z.apower-z.bpower).round(2).between(.01,6)&((z.aout+z.bout+z.aquestion+z.bquestion+z.adoubt+z.bdoubt)==0)]
z['cost']=(z.apower-z.bpower).round(2)
z['dm']=z.bnews_floor-z.anews_floor
z['du']=z.bnews_ceiling-z.anews_ceiling
for label,b in [('all',z),('floor_only',z[(z.dm>=2)&(z.du<0)]),('case',z[(z.dm>=2)&(z.du<0)&(z.cost>=4)&(z.bstart5>=4)&(z.astart5<=1)]),('start',z[(z.bstart5>=4)&(z.astart5<=1)]),('both',z[(z.dm>=2)&(z.du>=0)])]:
 x=b.sort_values(['gid','dm','cost','in_id'],ascending=[True,False,True,True]).drop_duplicates('gid').copy()
 x['delta']=x.bactual_p-x.aactual_p
 x['time']=x.bactual_m-x.aactual_m
 print(label,len(x),x.delta.count(),x.delta.mean(),x.time.mean(),(x.delta>0).sum(),(x.delta<0).sum())
 x[['gid','ayear','aday','aname','bname','cost','dm','du','astart5','bstart5','time','delta']].to_csv('pairs_'+label+'.csv',index=False)
rows=[]
for file in sorted(glob.glob('pairs_*.csv')):
 a=pd.read_csv(file)
 for y,b in list(a.groupby('ayear'))+[('test',a)]:
  t=b.groupby('aday').delta.agg(['sum','size']).values
  u=np.random.default_rng(73).multinomial(len(t),[1/len(t)]*len(t),5000)@t
  rows.append([file,y,len(b),b.time.mean(),b.delta.mean(),*np.quantile(u[:,0]/u[:,1],[.025,.975])])
pd.DataFrame(rows,columns='file year n minutes delta lo hi'.split()).to_csv('peer_results.csv',float_format='%.3f',index=False)
g=D[(D.captain==1)&(D.gid!=401910132)][['gid','day']]
p=pd.read_csv('pairs_both.csv')
x=g.merge(p[['gid','delta']],how='left').fillna(0)
t=x.groupby('day').delta.agg(['sum','size']).values
u=np.random.default_rng(71).multinomial(len(t),[1/len(t)]*len(t),20000)@t
print('all games',len(x),x.delta.mean(),np.quantile(u[:,0]/u[:,1],[.025,.975]))
print('cost >4',p[p.cost>4].delta.agg(['size','mean']))
