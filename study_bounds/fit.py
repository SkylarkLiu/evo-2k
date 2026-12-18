import pandas as pd,numpy as np,json,glob
from sklearn.ensemble import HistGradientBoostingRegressor
import joblib
D=pd.read_csv('complete.csv.gz')
assert all(pd.to_datetime(D.stamp.dropna(),utc=True)<pd.to_datetime(D.loc[D.stamp.notna(),'cut'],utc=True))
assert not D.duplicated(['gid','pid']).any()
P=D.loc[:,'salary':'ppm'].columns.tolist()
T=D.loc[:,'salary':'overlap'].columns.tolist()
A=T+D.loc[:,'stints':'first_run'].columns.tolist()
B=A+D.loc[:,'reported':'active_closers'].columns.tolist()
I=[k for k in P if k not in ('power','minutes','prob')]
V=D[D.year>=2024].copy()
models={}
for suf,target,tau in [('floor','actual_m',.2),('ceiling','actual_p',.8),('onfloor','actual_m',.2),('onceiling','actual_p',.8)]:
 H=D[(D.year<=2023)&(D.played==1 if suf.startswith('on') else D.played.notna())]
 for tag,F in [('personal',I),('base',P),('team',T),('rotation',A),('self',A+D.loc[:,'reported':'available'].columns.tolist()),('news',B)]:
  model=HistGradientBoostingRegressor(loss='quantile',quantile=tau,max_iter=110,max_leaf_nodes=15,min_samples_leaf=100,learning_rate=.07,l2_regularization=2,random_state=42,early_stopping=False)
  model.fit(H[F],H[target])
  models[tag+'_'+suf]=model
  V[tag+'_'+suf]=model.predict(V[F]).clip(0)
  print(tag,suf,len(H),flush=True)
joblib.dump(models,'models.joblib',compress=3)
V.to_csv('predictions.csv.gz',index=False,float_format='%.5f')
