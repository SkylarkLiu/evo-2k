import csv,gzip,json,itertools,math,numpy as np
from replay import overlap
from collections import defaultdict
games=[json.loads(x) for x in gzip.open('records.jsonl.gz')]
assert len(games)==len(set(g['id'] for g in games))==1305
def save(name,rows):
 with open(name+'.csv','w',encoding='utf-8-sig') as f:
  w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
def avg(v):
 v=list(v);return round(sum(v)/len(v),4) if v else None
def ci(rows):
 by=defaultdict(list)
 for d,v in rows:by[d].append(v)
 a=np.array([[sum(x),len(x)] for x in by.values()])
 r=np.random.default_rng(426).multinomial(len(a),[1/len(a)]*len(a),5000)@a
 return [len(rows),avg(v for d,v in rows),*np.round(np.quantile(r[:,0]/r[:,1],[.025,.975]),3).tolist()]
def tail(a):return avg(sorted(a)[:math.ceil(len(a)*.2)])
detail=[];players=[];swaps=[];summary={}
for group in ['dev','val','cross']:
 print(group);pair=defaultdict(list);high=[];rivals=[];line=[]
 for g in games:
  if g['group']!=group:continue
  ps=g['ps'];s=g['sol'];b=s['base'];day=g['day'];meta={k:g[k] for k in ('group','day','game','cut','id')}
  def score(l):
   if all(ps[i]['a']!=None for i in l):return sum(ps[i]['a'] for i in l[:5])+.5*ps[l[-1]]['a']
  row={**meta,**{k:score(l) for k,l in s.items()},**{k+'_names':' / '.join(('*' if i==l[-1] else '')+ps[i]['name'] for i in l[:5]) for k,l in s.items()}}
  for k,l in s.items():row[k+'_change']=set(l)!=set(b) or l[-1]!=b[-1]
  gains=[]
  # One ex ante swap at most. Keeper slots fixed. Do not fall through to another player if box is missing.
  opts=[((ps[i]['e']-ps[j]['e'])*(1.5 if i==b[-1] else 1),i,j) for i,j in g['swaps'] if ps[i]['risk'] and not ps[j]['risk'] and abs(ps[i]['s']-ps[j]['s'])<=2000 and ps[j]['m']>=25 and ps[i]['e']-ps[j]['e']<=5]
  _,oi,oj=min(opts,default=(0,None,None))
  row.update(single=score([oj if k==oi else k for k in b]),single_change=bool(opts),single_out=ps[oi]['name'] if oi else '',single_in=ps[oj]['name'] if oj else '')
  for i,j in g['swaps']:
   p,q=ps[i],ps[j];gain=None if None in (p['a'],q['a']) else (q['a']-p['a'])*(1.5 if i==b[-1] else 1)
   swaps.append({**meta,'out':p['name'],'in':q['name'],'captain':i==b[-1],'gain':gain,'diff_salary':q['s']-p['s'],'diff_expected':round(q['e']-p['e'],3)})
   if gain!=None:gains.append((gain,i,j))
  best,i,j=max(gains+[(0,'','')])
  row.update(nlegal=len(g['swaps']),known=len(gains),loss=best if row['base']!=None else None,best_out=ps[i]['name'] if i else '',best_in=ps[j]['name'] if j else '')
  detail.append(row);line.append(row)
  for p in ps.values():
   p['pick']=p['id'] in b
   players.append({**meta,**{'player_'+k:v for k,v in p.items() if k!='hist'}})
   if p['t']==None or p['m']<25:continue
   high.append(p)
   q=ps.get(p['rival'])
   if q and p['played'] and q['played']:
    rivals.append((p['comp'],p['t']<15,q['t']-q['m'],q['a']-q['e']))
  for p,q in itertools.combinations(ps.values(),2):
   if not overlap(p,q) or abs(p['s']-q['s'])>2000 or None in (p['a'],q['a']) or p['a']==q['a'] or p['e']==q['e']:continue
   win=int((p['e']-q['e'])*(p['a']-q['a'])>0)
   pair['all'].append((day,win))
   if min(p['m'],q['m'])>=25:pair['high'].append((day,win))
   if min(p['m'],q['m'])>=25 and abs(p['e']-q['e'])<=5:
    pair['like'].append((day,win))
    if p['team']==q['team']:pair['likeTeam'].append((day,win))
   if p['pick']!=q['pick'] and ([p['id'],q['id']] in g['swaps'] or [q['id'],p['id']] in g['swaps']):pair['legal'].append((day,win))
   if p['team']==q['team']:pair['team'].append((day,win))
   pair['close' if abs(p['e']-q['e'])<=5 else 'far'].append((day,win))
 res=summary[group]={}
 def out(k,v):res[k]=v;print(k,v)
 out('pairs',{k:ci(v) for k,v in pair.items()})
 for label,H in [('all',high),('selected',[p for p in high if p['pick']])]:
  P=[p for p in H if p['played']]
  out(label,[len(H),len(P),sum(p['t']<15 for p in P),avg(p['t']<15 for p in P)])
  for k in ['up8','risk','comp']:
   a=[p for p in P if p[k]];c=[p for p in P if not p[k]]
   out(label+k,[len(a),sum(p['t']<15 for p in a),avg(p['t']<15 for p in a),avg(p['t']<15 for p in c),avg(p[k] for p in P if p['t']<15),avg(not p['played'] for p in H if p[k])])
 for comp,fail in itertools.product([True,False],repeat=2):
  a=[(t,v) for c,f,t,v in rivals if c==comp and f==fail]
  out('rival'+str((comp,fail)),[len(a),avg(t for t,v in a),avg(v for t,v in a),avg(t>0 for t,v in a)])
 L=[r for r in line if r['base']!=None];C=[r for r in L if r['known']==r['nlegal']]
 out('loss',[len(line),len(L),len(C),avg(r['loss'] for r in L),avg(r['loss'] for r in C),avg(r['loss']>=28.5 for r in L),avg(r['base'] for r in L)])
 common=[r for r in L if all(r[k]!=None for k in ['rank','risk','comp','both','single'])]
 out('common',{k:ci([(r['day'],r[k]-r['base']) for r in common]) for k in ['rank','risk','comp','both','single']})
 for k in ['rank','risk','comp','both','single']:
  if k!='single':
   def delta(g):
    a,b=g['sol'][k],g['sol']['base']
    weights={i:a[:5].count(i)-b[:5].count(i)+.5*((a[-1]==i)-(b[-1]==i)) for i in set(a+b)}
    if all(g['ps'][i]['a']!=None for i,w in weights.items() if w):return sum(w*g['ps'][i]['a'] for i,w in weights.items() if w)
   out(k+'Delta',ci([(g['day'],delta(g)) for g in games if g['group']==group and delta(g)!=None]))
  a=[r for r in L if r[k]!=None];c=[r for r in a if r[k+'_change']]
  out(k,[*ci([(r['day'],r[k]-r['base']) for r in a]),len(c),sum(r[k]>r['base'] for r in c),sum(r[k]<r['base'] for r in c),avg(r[k]-r['base'] for r in c),round(tail([r[k] for r in a])-tail([r['base'] for r in a]),3),sum(r[k+'_change'] for r in line)])
save('players',players);save('lineups',detail);save('swaps',swaps)
json.dump(summary,open('summary.json','w'),indent=2)
