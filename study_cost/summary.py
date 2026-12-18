from missing import *
def save(name,L):
 with open(name+'.csv','w',encoding='utf-8-sig') as f:
  w=csv.DictWriter(f,fieldnames=L[0]);w.writeheader();w.writerows(L)
def grade(x):
 a,b=val(x,'out'),val(x,'in')
 return dict(**x,before=a,after=b,delta=b-a if None not in (a,b) else None)
def ci(L):
 if not L:return None,None,None
 d=collections.defaultdict(list)
 for x in L:d[x['day']].append(x['delta'])
 a=np.array([[sum(x),len(x)] for x in d.values()])
 m=round(float(a[:,0].sum()/a[:,1].sum()),4)
 if len(d)<5:return m,None,None
 u=np.random.default_rng(71).multinomial(len(a),[1/len(a)]*len(a),5000)@a
 return m,*np.round(np.quantile(u[:,0]/u[:,1],[.025,.975]),4)
def report(L):
 H=[x for x in L if x['delta']!=None]
 mean,lo,hi=ci(H)
 return dict(n=len(L),games=len(set(x['id'] for x in L)),known=len(H),wins=sum(x['delta']>0 for x in H),losses=sum(x['delta']<0 for x in H),total=sum(x['delta'] for x in H),mean=mean,lo=lo,hi=hi)
P=[grade(x) for m,b,L in D for x in L]
save('pairs',P)
desc=[];pol=[];picked=[]
groups=['dev','val','cross','verify']
for group in groups:
 def use(x):return x['group']==group or group=='verify' and x['group']!='dev'
 H=[x for x in P if use(x)]
 for band in ['nonpositive','0-1','1-3','3-4','4-5','5-8','8+','0-5','4-6']:
  B=[x for x in H if (0<x['cost']<=5 if band=='0-5' else 4<x['cost']<=6 if band=='4-6' else x['band']==band)]
  for key,rule in dict(all=lambda x:True,same=lambda x:x['same'],near=lambda x:x['near'],save=lambda x:0<=x['saving']<=2000,pay=lambda x:-2000<=x['saving']<0,cheap=lambda x:x['saving']>2000,injury=lambda x:x['injury'],recover=lambda x:x['recovery'],starter=lambda x:x['starter'],creator=lambda x:x['creator'],floor=lambda x:x['floor'],start_create=lambda x:x['starter'] and x['creator'],strong=lambda x:x['signal'],combo=lambda x:x['signal'] and x['recovery'],like=lambda x:x['same'] and x['near'] and x['signal'] and x['recovery'],high=lambda x:x['both25'],comparable=lambda x:x['same'] and x['near'] and x['both25'],strong_any=lambda x:x['starter'] and x['creator'] and x['floor']).items():
   desc.append(dict(group=group,band=band,signal=key,**report([x for x in B if rule(x)])))
 M=[(m,s) for m,s in S if use(m)]
 for k in ['half','model','model_risk']+[t+str(l) for t in ['injury','recover','start','create','strong','combo','near_recover'] for l in [1,3,4,5,6,8]]:
  if group=='dev' and k.startswith('model'):continue
  L=[grade(s[k]) for m,s in M if k in s]
  if group!='verify':picked.extend(dict(policy=k,**x) for x in L)
  z=[dict(day=m['day'],delta=0) for m,s in M if k not in s]+[x for x in L if x['delta']!=None]
  mean,lo,hi=ci(z)
  pol.append(dict(group=group,rule=k,**report(L),valid=len(z),pergame=mean,low=lo,high=hi))
save('bands',desc);save('policies',pol);save('picks',picked)
specific=[]
for group in ['val','cross','verify']:
 for k in ['least','role','model','recover','same_high_near','salary','starter','creator','healthy_role']:
  out=[]
  for m,b,L in D:
   if m['group']=='dev' or group!='verify' and group!=m['group']:continue
   A=[x for x in L if x['band']=='4-5']
   if k=='same_high_near':A=[x for x in A if x['both25'] and x['near'] and x['same']]
   if k=='recover':A=[x for x in A if x['recovery'] and x['safe']]
   if k=='salary':A=[x for x in A if 0<=x['saving']<=2000]
   if k=='starter':A=[x for x in A if x['starter']]
   if k=='creator':A=[x for x in A if x['creator']]
   if k=='healthy_role':A=[x for x in A if x['role']>0 and x['safe']]
   if k=='model':A=[x for x in A if predict(x)>0 and not x['inrisk']]
   if A:
    a=max(A,key=lambda x:(predict(x) if k=='model' else x['role'] if k in ('role','healthy_role') else -x['cost'],-x['cost'],x['in_id']))
    out.append(grade(a))
  specific.append(dict(group=group,rule=k,**report(out)))
save('focus',specific)
