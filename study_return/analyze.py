import json,csv,numpy as np
from collections import defaultdict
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
from sample import G,D
from pathlib import Path
assert len(D)==1305
verified=set(Path('verified.txt').read_text().splitlines()) if Path('verified.txt').exists() else set()
rows=[];lines=[];events=[];miss=set()
for m,r,e,s,fx in D:
 ps=G[m['id']]['ps'];b=s['base'];assert b==G[m['id']]['sol']['base']
 for a in e:events.append({**m,**a})
 for p in r:
  z=ps[p['pid']];rows.append({**m,**p,'actual':z['t'],'played':z['played'],'basepick':p['pid'] in b,'err':round(p['m']-z['t'],3) if z['t']!=None else None})
 def value(i):
  z=ps[i]
  return 0 if m['day']+' '+m['game']+' '+z['name'] in verified else z['a']
 def grade(l):return sum(value(i) for i in l[:5])+.5*value(l[-1]) if all(value(i)!=None for i in l) else None
 def names(l):return ' / '.join(('*' if i==l[-1] else '')+ps[i]['name'] for i in l[:5])
 for k,l in s.items():
  if k=='base':continue
  w={i:l[:5].count(i)-b[:5].count(i)+.5*((l[-1]==i)-(b[-1]==i)) for i in set(l+b)}
  unknown=[ps[i]['name'] for i,v in w.items() if v and value(i)==None]
  delta=None if unknown else sum(value(i)*v for i,v in w.items() if v)
  lines.append(dict(**m,mode=k,affected=bool(fx[k]),picked=any(i in b for i in fx[k]),changed=any(w.values()),base=grade(b),new=grade(l),delta=delta,unknown=unknown,before=names(b),after=names(l),discount=fx[k]))
save('recipients',rows);save('events',events);save('lineups',lines)
for group in ['dev','val','cross']:
 print(group)
 H=[p for p in rows if p['group']==group and p['kind']=='injury']
 A=[p for p in H if p['target']]
 for k,V in dict(target=A,regular=[p for p in H if not p['target']],first=[p for p in A if p['since']==1],late=[p for p in A if p['since']>1],strong=[p for p in A if p['pre_min']>=24 and p['pre_starts']>=.5],tac=[p for p in A if p['tactical']],rest=[p for p in A if not p['tactical']],adjust=[p for p in A if p['shrink']],guard=[p for p in A if p['tactical'] and p['same'] and p['ast']<4 and p['last']<p['peak']],selected=[p for p in A if p['basepick']],longgap=[p for p in A if p['gap']>=2]).items():
  B=[p for p in V if p['played']];C=[p for p in V if p['actual']!=None]
  print(k,len(V),len(C),ci([(p['day'],p['err']) for p in B]),*[mean(p[a] for p in B) for a in ['normal','peak','last','m','actual']],mean(p['err']>5 for p in B),mean(abs(p['err']-p['shrink'])-abs(p['err']) for p in B),mean(p['err'] for p in C))
 for k in fx:
  L=[x for x in lines if x['group']==group and x['mode']==k]
  C=[x for x in L if x['delta']!=None]
  B=[x for x in C if x['base']!=None and x['new']!=None]
  print(k,*[sum(x[a] for x in L) for a in ['affected','picked','changed']],ci([(x['day'],x['delta']) for x in C]),sum(x['delta']>0 for x in C),sum(x['delta']<0 for x in C),len(B),mean(x['delta'] for x in B))
