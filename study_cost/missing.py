from policies import *
import os
ver=set(open('verified.txt').read().splitlines()+open('extra.txt').read().splitlines())
if os.path.exists('additional.txt'):ver.update(open('additional.txt').read().splitlines())
S=list(map(json.loads,open('selected.jsonl')))
def val(x,f):
 p=G[x['id']]['ps'][x[f+'_id']]
 key=x['day']+' '+x['game']+' '+p['name']
 return 0 if key in ver else p['a']
if __name__=='__main__':
 A=collections.defaultdict(set)
 for m,s in S:
  if m['group']=='dev':continue
  for k,x in s.items():
   for f in ['out','in']:
    if val(x,f)==None:A[m['day']+' '+m['game']+' '+x['out' if f=='out' else 'sub']].add(k)
 for name,t in sorted(A.items()):print(name,'|',*sorted(t))
 print(len(A))
