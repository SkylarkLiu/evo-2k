import json,gzip,collections
G={g['id']:g for g in map(json.loads,gzip.open('records.jsonl.gz'))}
D=list(map(json.loads,open('solutions.jsonl')))
assert len(D)==1305
ver=set(open('verified.txt').read().splitlines())
def value(m,i):
 p=G[m['id']]['ps'][i]
 return 0 if m['day']+' '+m['game']+' '+p['name'] in ver else p['a']
methods=['single','multi','forced','fixed','free']
if __name__=='__main__':
 u=collections.defaultdict(set)
 for m,b,R in D:
  if m['group']=='dev':continue
  for k,v in R.items():
   for a in methods:
    l=v[a]
    for i in set(b+l):
     if (b.count(i)!=l.count(i) or (i==b[-1])!=(i==l[-1])) and value(m,i)==None:
      u[m['day'],m['game'],G[m['id']]['ps'][i]['name']].add((k,a))
 for z,v in sorted(u.items()):print(*z,'*' if any(k=='injury' for k,a in v) else '',','.join(sorted(set(a for k,a in v))))
