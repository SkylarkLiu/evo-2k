from solve import stream
from pre import *
from dataclasses import replace
import pandas as pd,numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor as H
def features():
 rows=[]
 for y in range(2021,2028):
  for g,raw in zip(map(json.loads,gzip.open(f'decisions{y}.jsonl.gz')),stream(y),strict=True):
   i,_,_,_,_,cand,h,inj,status=raw
   assert i==g['gid']
   by={x.player_id:x for x in cand}
   for j,a in g['meta'].items():
    t=h[j];x=by[j]
    v=dict(year=y,gid=i,pid=j,opened=a['opened'],salary=x.salary,e=x.expected_power,minutes=x.projected_minutes,prob=x.play_probability,l10=x.l10_avg_power,avgmin=x.avg_minutes,appear=sum(bool(z) for z in t),recent=x.recent_games_14d,g='G' in x.eligible_positions,c='C' in x.eligible_positions,question=status[j]=='Questionable',reported=bool(g['report'][x.team]))
    for suffix,T in [('new',t[:5]),('old',t[5:])]:
     u=[z for z in T if z];m=max(1,sum(z['minutes'] for z in u))
     v.update({suffix+k:sum(z[k] for z in u)/max(1,len(u)) for k in ['starter','minutes','actual_power']})
     v.update({suffix+k:36*sum(z[k] for z in u)/m for k in ['ast','fga','fta','tov','reb','stl','blk','actual_power'] if k!='actual_power'})
     v[suffix+'ppm']=sum(z['actual_power'] for z in u)/m
    v.update({k:a.get(k,0) for k in ['load','shift','powerdiff','role','decay','newest']})
    v['newest']=t[0]['minutes'] if t[0] else 0
    v.update({k:a.get(k,0) for k in ['carry','prior_min','extra_min','injury','k','absence','main']})
    rows.append(v)
 return pd.DataFrame(rows)
def fit(export=None):
 d=features()
 obs=pd.read_csv(B+'complete.csv.gz',usecols=['gid','pid','actual_p','year'],dtype={'gid':str,'pid':str})
 obs=obs[obs.year<=2023]
 train=d[(d.year<=2023)&~d.opened].merge(obs,on=['year','gid','pid'],validate='one_to_one').dropna(subset=['actual_p'])
 test=d[(d.year>=2024)&~d.opened].copy()
 for col in ('injury',):
  train[col]=train[col].astype(float);test[col]=test[col].astype(float)
 for code,end in [('C','reported'),('T','newest'),('U','main')]:
  X=train.loc[:,'salary':end]
  mdl=H(max_iter=90,max_leaf_nodes=12,min_samples_leaf=180,learning_rate=.065,l2_regularization=10,random_state=3,early_stopping=False)
  mdl.fit(X,train.actual_p-train.e)
  if export:export(code,mdl)
  test[code]=mdl.predict(test[X.columns]).clip(-6,6)
  print(code,len(train),len(test),flush=True)
 # Learn only from prior seasons' excluded players
 low=pd.read_csv('players.csv.gz',dtype={'gid':str,'pid':str})
 low=low[(low.year<=2023)&low.opened].dropna(subset=['played'])
 tr=d[d.opened&(d.year<=2023)].merge(low[['gid','pid','played','actual_p']],on=['gid','pid'],validate='one_to_one')
 te=d[d.opened&(d.year>=2024)].copy()
 for key,target in [('value','actual_p'),('chance','played')]:
  mdl=H(max_iter=40,max_leaf_nodes=5,min_samples_leaf=100,learning_rate=.06,random_state=3,early_stopping=False)
  X=tr.loc[:,'salary':'newest'];mdl.fit(X,tr[target])
  if export:export(key,mdl)
  te[key]=mdl.predict(te[X.columns]).clip(0,1 if key=='chance' else 6)
 if export:return
 pred=pd.concat([test,te]);pred[['gid','pid','C','T','U','value','chance']].to_csv('fitted.csv.gz',index=False)
def run(y):
 p=pd.read_csv('fitted.csv.gz',dtype={'gid':str,'pid':str}).set_index(['gid','pid']).to_dict('index')
 with gzip.open(f'learn{y}.jsonl.gz','wt') as f:
  for g,raw in zip(map(json.loads,gzip.open(f'decisions{y}.jsonl.gz')),stream(y),strict=True):
   i,_,_,_,_,cand,h,inj,status=raw
   by={x.player_id:x for x in cand};m=g['meta'];ss=g['sol'];cache={}
   for code in ('','C','T','U'):
    for add in (False,True):
     if not code and not add:continue
     pool=[]
     for j,a in m.items():
      v=p[i,j];x=by[j]
      if a['opened']:
       if not add:continue
       x=replace(x,is_available=True,availability='ACTIVE',expected_power=round(v['value'],2),play_probability=round(v['chance'],4))
      elif code:x=replace(x,expected_power=round(max(0,x.expected_power+v[code]),2))
      pool.append(x)
     key=tuple((x.player_id,x.expected_power) for x in pool)
     if key not in cache:
      r=R._solve_exact_top_k(pool,top_k=3,max_questionable=1,punt_risk_lambda=1.)
      line=[]
      if r:
       z=r[0][1];assert not R.validate_lineup(z) and sum(x.availability=='QUESTIONABLE' for x in z.values())<=1
       line=[z[s].player_id for s in R.SLOTS]+[max((z[s] for s in R.SLOTS),key=lambda x:(x.expected_power,x.l10_avg_power)).player_id]
      cache[key]=line
     ss[('L' if add else '')+code]=cache[key]
   print(json.dumps(g,separators=(',',':')),file=f)
 print(y,flush=True)
if __name__=='__main__':
 fit()
 with ProcessPoolExecutor(4) as pool:list(pool.map(run,range(2024,2028)))
