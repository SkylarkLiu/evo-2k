import gzip,json,csv,collections
import numpy as np
D=list(map(json.loads,gzip.open('frozen_pairs.jsonl.gz')))
G={g['id']:g for g in map(json.loads,gzip.open('records.jsonl.gz'))}
assert len(D)==1305
for m,b,L in D:
 g=G[m['id']]
 assert b==g['sol']['base'] and set((x['out_id'],x['in_id']) for x in L)=={(i,j) for i,j in g['swaps'] if i!=b[-1]}
def annotate(x):
 x['near']=abs(x['saving'])<=2000
 x['starter']=x['ins']>=4 and x['os']<=1 and x['seen5']==5
 x['creator']=min(x['in_known'],x['out_known'])>=6 and x['ia']-x['oa']>=2
 x['floor']=x['ifloor']-x['ofloor']>=3
 x['safe']=not x['inrisk'] and x['ip']>=.9
 x['both25']=min(x['om'],x['im'])>=25
 x['signal']=x['starter'] and x['creator'] and x['floor'] and x['both25']
def features(x):
 return [1,x['cost'],x['saving']/1000,x['same'],x['im']-x['om'],x['ip']-x['op'],x['ins']-x['os'],x['ia']-x['oa'],x['ifloor']-x['ofloor'],x['discount'],x['recovery'],x['inrisk'],x['starter'],x['creator'],x['starter'] and x['creator']]
for m,b,L in D:
 for x in L:annotate(x)
# Only earlier development scores, missing labels excluded. No outside DNP supplements for fitting.
X=[];Y=[]
for m,b,L in D:
 if m['group']!='dev' or m['day']>'2026-03-13':continue
 for x in L:
  if not 0<x['cost']<=8:continue
  p=G[m['id']]['ps'];a=p[x['out_id']]['a'];c=p[x['in_id']]['a']
  if None not in (a,c):X.append(features(x));Y.append(c-a)
X=np.array(X,float);mu=X.mean(0);sd=X.std(0);mu[0]=0;sd[sd==0]=1;Z=(X-mu)/sd
w=np.linalg.solve(Z.T@Z+np.diag([0]+[200]*(X.shape[1]-1)),Z.T@Y)
def predict(x):return round(float(((np.array(features(x))-mu)/sd)@w),4)
def picks(L,dev):
 opts=collections.defaultdict(list)
 for x in L:
  c=x['cost']
  if not 0<c<=8 or x['inrisk']:continue
  gain=x['discount']-c
  if x['injury'] and gain>0:opts['half'].append((gain,x))
  if not dev:
   y=predict(x)
   if y>0:opts['model'].append((y,x))
   if y>0 and x['injury']:opts['model_risk'].append((y,x))
  if not x['safe']:continue
  for tag,z in [('injury',x['injury']),('recover',x['recovery']),('start',x['starter']),('create',x['creator'] and x['starter']),('strong',x['signal']),('combo',x['signal'] and x['recovery']),('near_recover',x['near'] and x['recovery'])]:
   if not z:continue
   for lim in [1,3,4,5,6,8]:
    if c<=lim:opts[tag+str(lim)].append((-c,x))
 return {k:max(v,key=lambda z:(z[0],z[1]['role'],z[1]['saving'],z[1]['in_id']))[1] for k,v in opts.items()}
if __name__=='__main__':
 with open('selected.jsonl','w') as out:
  for m,b,L in D:print(json.dumps([m,picks(L,m['group']=='dev')]),file=out)
 for n in ['card','case10']:
  L=json.load(open(n+'.json'))[-1]
  for x in L:annotate(x)
  print(n,[(k,x['out'],x['sub']) for k,x in picks(L,False).items() if k in ('half','model','model_risk','recover5','combo5','combo6','strong6','near_recover5')],[(x['cost'],predict(x)) for x in L if 'Flemings' in x['sub']])
 print(len(Y),w)
