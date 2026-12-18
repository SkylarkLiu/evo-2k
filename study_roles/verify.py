import json,gzip,csv
from count import ci,save,mean
from collections import defaultdict
records={g['id']:g['ps'] for g in map(json.loads,gzip.open('records.jsonl.gz'))}
missing={'2026-03-29BOS@CHA':['Derrick White','Grant Williams'],'2026-11-17DET@SAS':['Taurean Prince'],'2026-11-23POR@PHI':['Joel Embiid'],'2026-11-27DEN@UTA':['Mo Bamba'],'2026-12-01IND@CLE':['Jalen Slawson','James Harden'],'2026-12-02TOR@SAS':['Collin Murray-Boyles']}
results=[];sources=[];scores=defaultdict(list)
for r,P in map(json.loads,open('out.jsonl')):
 if r['group']=='dev':continue
 key=r['day']+r['game']
 if key in missing:
  dt=r['day'].replace('-','');src='https://statsdmz.nba.com/pdfs/'+dt+'/'+dt+'_'+r['game'].replace('@','')+'_book.pdf'
  for name in missing[key]:sources.append(dict(game=key,inactive=name,source=src if dt!='20261202' else 'https://www.nba.com/game/tor-vs-sas-0022600339/box-score'))
 def total(k):
  a=0
  for z in r[k+'_names'].split(' / '):
   n=z.lstrip('*');v,=[p['a'] for p in records[r['id']].values() if p['name']==n]
   if v==None:
    if n not in missing.get(key,[]):return None
    v=0
   a+=v*(1.5 if z.startswith('*') else 1)
  return a
 for scope in ['double','personal','alert']:
  if not any(scope in p['scope'] for p in P):continue
  for f in ['s5','role']:
   k=scope+f;b=total('base');v=total(k)
   if r[k+'_change']:
    assert None not in (b,v)
    results.append(dict(group=r['group'],mode=k,game=key,base=b,adjusted=v,diff=v-b,baseline=r['base_names'],alternative=r[k+'_names'],verified=missing.get(key,[])))
   scores[r['group'],k].append((r['day'],v-b if r[k+'_change'] else 0))
save('changes',results);save('sources',sources)
for (g,k),v in scores.items():
 print(g,k,ci(v),sum(x>0 for _,x in v),sum(x<0 for _,x in v),sum(x for _,x in v), 'all',ci(v+[(r['day'],0) for r,p in map(json.loads,open('out.jsonl')) if r['group']==g and not any(k.replace('role','').replace('s5','') in a['scope'] for a in p)]))
