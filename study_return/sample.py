import json,gzip,collections
G={g['id']:g for g in map(json.loads,gzip.open('records.jsonl.gz'))}
D=list(map(json.loads,open('decisions.jsonl')))
if __name__=='__main__':
 c=collections.Counter()
 for m,rows,e,s,fx in D:
  g=G[m['id']]; assert s['base']==g['sol']['base']
  for p in rows:
   if p['target'] and p['kind']=='injury':
    c[m['group'],p['same'],p['tactical']]+=1
    if m['group']!='dev' and p['pid'] in s['base'] and p['shrink'] and p['tactical']:print(m['day'],m['game'],p['returner'],p['back_day'],p['name'],p['lift'],p['shrink'])
 print(c)
