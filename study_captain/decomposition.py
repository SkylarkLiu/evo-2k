from score import *
changes=[]
for m,b,R in D:
 v=R['injury'];f,l=v['fixed'],v['free']
 if l[-1]==b[-1]:continue
 p=G[m['id']]['ps']
 assert b[-1]==f[-1] and b[-1] not in l
 assert value(m,b[-1])!=None and value(m,l[-1])!=None
 old=value(m,b[-1]);new=value(m,l[-1])
 x=next(x for x in parts if x['id']==m['id'] and x['signal']=='injury')
 changes.append({**x,'oldcapt':p[b[-1]]['name'],'oldvalue':old,'newvalue':new,'captain_total':(new-old)*1.5,'other_four':x['unlock']-(new-old)*1.5})
save('captains',changes)
for x in changes:print(x['game'],x['oldcapt'],x['newcapt'],x['oldvalue'],x['newvalue'],x['captain_total'],x['other_four'])
for g in ('val','cross'):
 H=[r for r in rows if r['group']==g and r['signal']=='injury']
 for t in methods:
  A=[x for x in H if x['method']==t and x['risk']]
  print(g,t,ci(A),sum(x['delta'] for x in A if not x['riskcapt']),sum(x['delta'] for x in A if x['changed'])-max(x['delta'] for x in A))
 for col in ['more_risk_slots','other_slots','unlock','unlocked_base','unlocked_bonus']:
  L=[dict(day=m['day'],d=next((x[col] for x in parts if x['id']==m['id'] and x['signal']=='injury'),0)) for m,*_ in D if m['group']==g]
  print(g,col,ci(L,'d'))
