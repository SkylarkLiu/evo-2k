import pandas as pd,numpy as np,glob
D=pd.read_csv('predictions.csv.gz')
case=D.gid==401910132
D[case].to_csv('case_bounds.csv',index=False)
D=D[~case].copy()
sets={'all':D,'subs':D[D.alternative==1],'selected':D[D.slot.notna()],'no_out':D[D.out==0],'back':D[(D.with_diff>=4)&(D.returners>0)],'reported':D[D.reported==1],'both25':D[(D.minutes>=25)&(D.alternative==1)]}
metrics=[]
for group,H in sets.items():
 for suf,y,tau,bench in [('floor','actual_m',.2,'low'),('ceiling','actual_p',.8,'high'),('onfloor','actual_m',.2,'floor'),('onceiling','actual_p',.8,'top')]:
  A=H[H.played==1] if suf.startswith('on') else H[H.played.notna()]
  for yr,B in list(A.groupby('year'))+[('test',A)]:
   for tag in ['history','personal','base','team','rotation','self','news']:
    pred=B[bench if tag=='history' else tag+'_'+suf];err=B[y]-pred
    metrics.append(dict(group=group,year=yr,metric=suf,model=tag,n=len(B),loss=np.maximum(tau*err,(tau-1)*err).mean(),below=(err<0).mean(),above=(err>0).mean(),pred=pred.mean(),real=B[y].mean()))
R=pd.DataFrame(metrics)
R.to_csv('metrics.csv',index=False,float_format='%.5f')
print(R[(R.group=='subs')&(R.year=='test')].round(3).to_string(index=False))
# All decisions locked before scoring. One legal non-captain slot per game.
Z=pd.concat([pd.read_csv(f) for f in sorted(glob.glob('legal*.csv')) if int(f[5:9])>=2024],ignore_index=True)
cols=['gid','pid','name','power','minutes','status','prob','news_floor','news_ceiling','news_onfloor','news_onceiling','out','doubt','question','base_floor','base_ceiling','rotation_floor','rotation_ceiling','salary','stamp','with_diff','start5']
for s in ['out','in']:
 Z=Z.merge(D[cols].rename(columns={k:s+'_'+('id' if k=='pid' else k) for k in cols if k!='gid'}),on=['gid',s+'_id'],validate='many_to_one')
Z['cost']=(Z.out_power-Z.in_power).round(2)
Z['lower']=Z.in_news_floor-Z.out_news_floor
Z['upper']=Z.in_news_ceiling-Z.out_news_ceiling
Z['noout']=(Z.out_out==0)&(Z.in_out==0)
Z['clean']=Z.noout&(Z.out_doubt+Z.out_question+Z.in_doubt+Z.in_question==0)
Z['safe']=(Z.in_out+Z.in_doubt+Z.in_question==0)&(Z.in_prob>=.9)
Z['blend']=.5*Z.upper+.5*Z.lower-Z.cost
L=[]
def pick(tag,mask,rank):
 a=Z[mask].copy();a['rank']=rank[mask];a=a.sort_values(['gid','rank','cost','in_id'],ascending=[True,False,True,True]).drop_duplicates('gid')
 a['rule']=tag;L.append(a)
cost=Z.cost.between(.01,5)
ok=cost&Z.clean&Z.safe
pick('out_only',(Z.out_out==1)&Z.safe,Z.in_power)
pick('uncertain',cost&Z.noout&Z.safe&((Z.out_doubt+Z.out_question)>0)&(Z.lower>0)&(Z.upper>0),Z.blend)
pick('floor',ok&(Z.lower>=3),Z.lower-Z.cost)
pick('ceiling',ok&(Z.upper>=3),Z.upper-Z.cost)
pick('both',ok&(Z.lower>=3)&(Z.upper>=3),Z.blend)
pick('both_close',ok&(Z.lower>=3)&(Z.upper>=3)&(Z.cost<=2),Z.blend)
pick('both45',ok&(Z.lower>=3)&(Z.upper>=3)&(Z.cost>4),Z.blend)
pick('over_cost',ok&(Z.lower>0)&(Z.upper>Z.cost),Z.blend)
pick('returned',ok&(Z.out_with_diff>=4)&(Z.lower>0)&(Z.upper>0),Z.blend)
pick('both_reported',ok&Z.out_stamp.notna()&Z.in_stamp.notna()&(Z.lower>=3)&(Z.upper>=3),Z.blend)
pick('both_already25',ok&(Z.in_minutes>=25)&(Z.out_minutes>=25)&(Z.lower>=3)&(Z.upper>=3),Z.blend)
pick('base_both',ok&(Z.in_base_floor-Z.out_base_floor>=3)&(Z.in_base_ceiling-Z.out_base_ceiling>=3),.5*(Z.in_base_floor-Z.out_base_floor+Z.in_base_ceiling-Z.out_base_ceiling)-Z.cost)
pick('rotation_both',ok&(Z.in_rotation_floor-Z.out_rotation_floor>=3)&(Z.in_rotation_ceiling-Z.out_rotation_ceiling>=3),.5*(Z.in_rotation_floor-Z.out_rotation_floor+Z.in_rotation_ceiling-Z.out_rotation_ceiling)-Z.cost)
A=pd.concat(L,ignore_index=True)
assert not A.duplicated(['gid','rule']).any()
G=D[D.captain==1][['gid','year','day','game','name']].rename(columns={'name':'captain'})
A=A.merge(G,on='gid',validate='many_to_one')
for s in ['out','in']:
 A=A.merge(D[['gid','pid','actual_p','actual_m','inferred']].rename(columns={'pid':s+'_id','actual_p':s+'_p','actual_m':s+'_m','inferred':s+'_inferred'}),on=['gid',s+'_id'],validate='many_to_one')
A['delta']=A.in_p-A.out_p
A.to_csv('swaps.csv',index=False)
results=[]
for tag in [v['rule'].iloc[0] for v in L if len(v)]:
 for yr,H in list(G.groupby('year'))+[('test',G)]:
  x=H.merge(A[A.rule==tag][['gid','delta','cost','in_inferred','out_inferred']],on='gid',how='left')
  x.loc[x.cost.isna(),'delta']=0
  n=x.cost.notna().sum();x=x.dropna(subset='delta');v=x[x.cost.notna()]
  a=x.groupby('day').delta.agg(['sum','size']).to_numpy()
  u=np.random.default_rng(71).multinomial(len(a),[1/len(a)]*len(a),5000)@a
  low,high=np.quantile(u[:,0]/u[:,1],[.025,.975])
  results.append(dict(rule=tag,year=yr,total=len(H),scored=len(x),changed=n,win=(v.delta>0).sum(),loss=(v.delta<0).sum(),sum=x.delta.sum(),per_swap=v.delta.mean(),pergame=x.delta.mean(),lo=low,hi=high,without_inferred=v[(v.out_inferred+v.in_inferred)==0].delta.sum()))
B=pd.DataFrame(results);B.to_csv('strategies.csv',index=False,float_format='%.5f')
print(B[B.year=='test'].round(3).to_string(index=False))
