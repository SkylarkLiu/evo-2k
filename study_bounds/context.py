import pandas as pd,numpy as np
d=pd.read_csv('predictions.csv.gz')
d=d[(d.gid!=401910132)&d.alternative.eq(1)&d.played.notna()]
a=d[d.out.eq(0)&d.question.eq(0)&d.doubt.eq(0)&d.reported.eq(1)]
rows=[]
for group,h in [('all',d),('clear',a),('gap',a[a.outminutes>=25]),('same',a[a.sameout>=15]),('return',a[a.with_diff>=4]),('stable',a[a.start5>=4]),('bench',a[a.start5==0]),('complete',d[d.inferred==0])]:
 for key,y,q in [('floor','actual_m',.2),('ceiling','actual_p',.8),('onfloor','actual_m',.2),('onceiling','actual_p',.8)]:
  b=h[h.played==1] if key.startswith('on') else h
  e=b[y].values[:,None]-b[[k+'_'+key for k in ['base','rotation','self','news']]].values
  loss=np.maximum(e*q,(q-1)*e)
  t=pd.DataFrame({'day':b.day,'diff':loss[:,2]-loss[:,3]}).groupby('day').agg(['sum','size']).values
  u=np.random.default_rng(42).multinomial(len(t),[1/len(t)]*len(t),2000)@t
  rows.append([group,key,len(b),*loss.mean(0),*np.quantile(u[:,0]/u[:,1],[.025,.975]),(e[:,-1]<0 if q<.5 else e[:,-1]>0).mean()])
r=pd.DataFrame(rows,columns='group metric n base rotation self news gain_lo gain_hi tail'.split())
r.to_csv('context.csv',index=False,float_format='%.6f')
print(r.round(4).to_string(index=False))
