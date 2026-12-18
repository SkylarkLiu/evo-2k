import json,csv,numpy as np
from collections import defaultdict
lines,pairs=zip(*map(json.loads,open('out.jsonl')))
pairs=sum(pairs,[])
assert len(lines)==1305
def save(name,rows):
 with open(name+'.csv','w',encoding='utf-8-sig') as f:
  w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
def mean(v):
 v=list(v)
 return round(float(np.mean(v)),4) if v else None
def ci(z):
 if not z:return [0,None,None,None]
 d=defaultdict(list)
 for day,x in z:d[day].append(x)
 a=np.array([[sum(v),len(v)] for v in d.values()])
 r=np.random.default_rng(123).multinomial(len(a),[1/len(a)]*len(a),5000)@a
 return [len(z),mean(x for day,x in z),*([None,None] if len(d)<5 else np.round(np.quantile(r[:,0]/r[:,1],[.025,.975]),4).tolist())]
save('lineups',lines);save('pairs',pairs)
rank=[];power=[]
for g in ['dev','val','cross']:
 L=[r for r in lines if r['group']==g]
 for scope in ['double','personal','alert','all']:
  P=[r for r in pairs if r['group']==g and scope in r['scope']]
  for f in ['m','e','s5','floor','ast','role']:
   V=[r for r in P if None not in (r['At'],r['Bt']) and r['A'+f]!=r['B'+f]]
   x=[]
   for r in V:
    i,j=('A','B') if r['A'+f]>r['B'+f] else ('B','A')
    t,u=r[i+'t'],r[j+'t']
    x.append((r['day'],t-u,t>=25,u>=25,r[i+'a']-r[j+'a'],r['Aplayed'] and r['Bplayed'],t<15,u<15))
   n,rate,lo,hi=ci([(v[0],int(v[1]>0)) for v in x if v[1]])
   rank.append(dict(group=g,scope=scope,feature=f,pairs=len(P),known=sum(None not in (r['At'],r['Bt']) for r in P),picks=len(x),n=n,accuracy=rate,lo=lo,hi=hi,minutes=mean(v[1] for v in x),pick25=mean(v[2] for v in x),other25=mean(v[3] for v in x),power=mean(v[4] for v in x),played_accuracy=mean(v[1]>0 for v in x if v[1] and v[5]),under15=mean(v[6] for v in x),otherunder15=mean(v[7] for v in x)))
  for f in ['s5','role']:
   k=scope+f
   B=[r for r in L if None not in (r[k],r['base'])]
   C=[r for r in B if r[k+'_change']]
   n,a,l,h=ci([(r['day'],r[k]-r['base']) for r in B])
   D=[r[k+'_delta'] for r in L if r[k+'_delta']!=None]
   power.append(dict(group=g,mode=k,eligible=len(set(r['id'] for r in P)),changes=sum(r[k+'_change'] for r in L),n=n,delta=a,lo=l,hi=h,changed=len(C),wins=sum(r[k]>r['base'] for r in C),losses=sum(r[k]<r['base'] for r in C),changed_delta=mean(r[k]-r['base'] for r in C),delta_n=len(D),delta_mean=mean(D)))
save('accuracy',rank);save('power',power)
