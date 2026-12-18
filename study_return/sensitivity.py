from sample import *
from collections import defaultdict
from statistics import mean
import csv
Z=set(open('verified.txt').read().splitlines())
pools=defaultdict(list)
for m,r,e,s,f in D:
 if m['group']=='dev':continue
 g=G[m['id']];ps=g['ps'];b=s['base']
 def val(i):
  return 0 if m['day']+' '+m['game']+' '+ps[i]['name'] in Z else ps[i]['a']
 for k in ['injury','role']:
  l=s[k]
  if l==b:continue
  w={i:l[:5].count(i)-b[:5].count(i)+.5*((l[-1]==i)-(b[-1]==i)) for i in set(l+b)}
  impacted=[i for i,v in w.items() if v]
  if not impacted:continue
  delta=sum(val(i)*w[i] for i in impacted)
  pools[m['group'],k].append((delta,l[-1]!=b[-1],any(not ps[i]['played'] for i in impacted),sum(val(i)*w[i] for i in impacted if i in f[k]),m['game']))
for key,L in pools.items():
 print(key,len(L),sum(z[0] for z in L),sum(z[1] for z in L),sum(z[0] for z in L if z[1]),sum(z[2] for z in L),sum(z[0] for z in L if not z[2]),sum(z[3] for z in L))
for group in ['dev','val','cross']:
 H=[r for r in csv.DictReader(open('recipients.csv',encoding='utf-8-sig')) if r['group']==group and r['kind']=='injury' and r['target']=='True' and r['played']=='True']
 E=defaultdict(list)
 for r in H:E[r['team'],r['returner'],r['back_day']].append(float(r['conditional'])-float(r['actual']))
 print(group,'episodes',len(E),mean(mean(v) for v in E.values()))
 for label,f in [('strict',lambda r:r['gap']=='1' or r['stamps'].count('T11:')==int(r['gap'])),('before April',lambda r:r['day']<'2026-04-01'),('full probability',lambda r:float(r['prob'])==1),('returned starter',lambda r:r['back_start']=='1' and r['bench']=='True' and r['same']=='True')]:
  v=[float(r['conditional'])-float(r['actual']) for r in H if f(r)]
  if v:print(label,len(v),mean(v))
