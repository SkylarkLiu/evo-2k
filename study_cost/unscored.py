from missing import *
a=set()
for m,b,L in D:
 for x in L:
  if m['group']=='dev' or x['band']!='4-5':continue
  for f in ['out','in']:
   if val(x,f)==None:a.add(x['day']+' '+x['game']+' '+x['out' if f=='out' else 'sub'])
for z in sorted(a):print(z)
