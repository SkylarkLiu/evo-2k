from missing import *
import csv,numpy as np,os
if os.path.exists('extra.txt'):ver.update(open('extra.txt').read().splitlines())
def save(name,L):
 with open(name+'.csv','w',encoding='utf-8-sig') as f:
  w=csv.DictWriter(f,fieldnames=L[0]);w.writeheader();w.writerows(L)
def ci(L,col='delta'):
 d=collections.defaultdict(list)
 for x in L:
  if x[col]!=None:d[x['day']].append(x[col])
 if not d:return [0,None,None,None]
 a=np.array([[sum(x),len(x)] for x in d.values()])
 u=np.random.default_rng(427).multinomial(len(a),[1/len(a)]*len(a),5000)@a
 return [int(sum(a[:,1])),round(sum(a[:,0])/sum(a[:,1]),4),*np.round(np.quantile(u[:,0]/u[:,1],[.025,.975]),4)]
rows=[];parts=[]
for m,b,R in D:
 p=G[m['id']]['ps']
 def names(l):return ' / '.join(('*' if i==l[-1] else '')+p[i]['name'] for i in l[:5])
 def score(l):
  if all(value(m,i)!=None for i in l):return sum(value(m,i) for i in l[:5])+.5*value(m,l[-1])
 def diff(l,b):
  def sub(A,B):
   if any(value(m,i)==None for i in A^B):return None
   return sum(value(m,i) for i in A-B)-sum(value(m,i) for i in B-A)
  a=sub(set(l),set(b));c=sub({l[-1]},{b[-1]})
  return a,c*.5 if c!=None else None,a+c*.5 if None not in (a,c) else None
 for k,v in R.items():
  h=dict(**m,signal=k,risk=' / '.join(p[i]['name'] for i in v['risk']),riskcapt=b[-1] in v['risk'],available=v['available'],baseline=names(b),before=score(b))
  for t in methods:
   l=v[t];a,c,d=diff(l,b)
   if score(l)!=None and score(b)!=None:assert d==score(l)-score(b)
   rows.append(dict(**h,method=t,lineup=names(l),after=score(l),changed=set(b)!=set(l) or l[-1]!=b[-1],capt=l[-1]!=b[-1],removed=len(set(v['risk'])-set(l)),raw=a,bonus=c,delta=d))
  if v['risk']:
   a,c,d=diff(v['free'],v['fixed'])
   parts.append(dict(**h,single=diff(v['single'],b)[2],more_risk_slots=diff(v['multi'],v['single'])[2],other_slots=diff(v['fixed'],v['multi'])[2],fixed=diff(v['fixed'],b)[2],unlocked_base=a,unlocked_bonus=c,unlock=d,free=diff(v['free'],b)[2],newcapt=p[v['free'][-1]]['name'],captchange=b[-1]!=v['free'][-1],fixed_names=names(v['fixed']),free_names=names(v['free'])))
save('outcomes',rows);save('attribution',parts)
summary=[]
for group in ['dev','val','cross']:
 for k in R:
  for t in methods:
   H=[r for r in rows if r['signal']==k and r['group']==group and r['method']==t]
   C=[x for x in H if x['changed'] and x['delta']!=None]
   n,avg,lo,hi=ci(H)
   summary.append(dict(group=group,signal=k,method=t,total=len(H),valid=n,exposed=sum(bool(r['risk']) for r in H),changed=sum(x['changed'] for x in H),scored=len(C),wins=sum(x['delta']>0 for x in C),losses=sum(x['delta']<0 for x in C),total_delta=sum(x['delta'] for x in C),avg=avg,lo=lo,hi=hi,raw=sum(x['raw'] for x in C),bonus=sum(x['bonus'] for x in C),removed=sum(x['removed'] for x in C),min_delta=min([x['delta'] for x in C]+[0]),max_delta=max([x['delta'] for x in C]+[0])))
 for k in ['injury','role']:
  H=[x for x in parts if x['signal']==k and x['group']==group]
  print(group,k,'sums',[(c,sum(x[c] for x in H if x[c]!=None)) for c in ['single','more_risk_slots','other_slots','fixed','unlocked_base','unlocked_bonus','unlock','free']])
  for x in H:
   if k=='injury' and x['captchange']:print(x['game'],x['riskcapt'],x['fixed'],x['unlocked_base'],x['unlocked_bonus'],x['free'])
save('summary',summary)
