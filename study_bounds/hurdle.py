from sklearn.ensemble import HistGradientBoostingClassifier,HistGradientBoostingRegressor
import pandas as pd,numpy as np,joblib
D=pd.read_csv('complete.csv.gz')
V=pd.read_csv('predictions.csv.gz')
H=D[(D.year<=2023)&D.played.notna()]
B=H[H.played==1]
models=joblib.load('models.joblib')
for tag in ['personal','base','team','rotation','self','news']:
 F=list(models[tag+'_onfloor'].feature_names_in_)
 classifier=HistGradientBoostingClassifier(max_iter=90,max_leaf_nodes=15,min_samples_leaf=120,learning_rate=.06,l2_regularization=3,random_state=42,early_stopping=False)
 classifier.fit(H[F],H.played)
 p=classifier.predict_proba(V[F])[:,1]
 models[tag+'_attend']=classifier
 V[tag+'_play']=p
 targets=np.maximum(0,1-.8/p)
 grid=[0,.04,.10,.15,.2]
 Y=[np.zeros(len(V))]
 for a in grid[1:-1]:
  reg=HistGradientBoostingRegressor(loss='quantile',quantile=a,max_iter=90,max_leaf_nodes=15,min_samples_leaf=120,learning_rate=.07,l2_regularization=2,random_state=42,early_stopping=False)
  reg.fit(B[F],B.actual_m);Y.append(reg.predict(V[F]).clip(0));models[tag+'_'+str(a)]=reg
 Y.append(V[tag+'_onfloor'].values)
 V[tag+'_floor']=[np.interp(v,grid,row) for v,row in zip(targets,np.maximum.accumulate(np.stack(Y,axis=1),axis=1))]
 print(tag,V[tag+'_floor'].mean(),flush=True)
V.to_csv('predictions.csv.gz',index=False,float_format='%.5f')
joblib.dump(models,'models.joblib',compress=3)
