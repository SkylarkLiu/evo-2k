from count import *
import gzip
D={g['id']:g for g in map(json.loads,gzip.open('records.jsonl.gz'))}
S=defaultdict(list)
for r,P in map(json.loads,open('out.jsonl')):
 if r['group']=='dev':continue
 g=D[r['id']]
 for f in ('s5','role'):
  opts=[]
  for p in P:
   if 'alert' not in p['scope']:continue
   for i,j in ['AB','BA']:
    if [p[i+'id'],p[j+'id']] in g['swaps'] and p[i+f]<p[j+f] and p[i+'e']-p[j+'e']<=6:
     opts.append((p[i+'e']-p[j+'e'],p[i+'id'],p[j+'id']))
  if opts:
   _,a,b=min(opts);x,y=g['ps'][a],g['ps'][b]
   print(f,r['day'],x['name'],x['a'],y['name'],y['a'],a==r['baseids'][-1])
for grp in ('dev','val','cross'):
 for label in ('all','alert'):
  v=[p for p in pairs if p['group']==grp and label in p['scope'] and None not in (p['At'],p['Bt'])]
  for tag,rule in [('starters',lambda p:p['As5']-p['Bs5']>=4),('creator',lambda p:p['As5']-p['Bs5']>=4 and p['Aast']-p['Bast']>=2),('disagree',lambda p:p['As5']>p['Bs5'] and p['Ae']<p['Be'])]:
   a=[]
   for p in v:
    for i,j in ['AB','BA']:
     if rule({z+k:p[u+k] for u,z in [(i,'A'),(j,'B')] for k in ('s5','ast','e')}):a.append((p[i+'t']-p[j+'t'],p[i+'a']-p[j+'a']))
   print(grp,label,tag,len(a),mean(t for t,s in a),mean(s for t,s in a))
