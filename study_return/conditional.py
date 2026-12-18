from analyze import *
for p in rows:
 z=G[p['id']]['ps'][p['pid']]
 p['prob']=z['prob'];p['conditional']=round(p['m']/z['prob'],1) if z['prob'] else None
save('recipients',rows)
def describe(H):
 B=[p for p in H if p['played']];C=[p for p in H if p['actual']!=None]
 def shrink(p):return .5*max(0,min(p['lift'],p['conditional']-p['normal']))
 return [len(H),len(C),ci([(p['day'],p['err']) for p in C]),ci([(p['day'],p['conditional']-p['actual']) for p in B]),mean(p['conditional']-p['actual']>5 for p in B),mean(abs(p['conditional']-p['actual']-shrink(p))-abs(p['conditional']-p['actual']) for p in B),mean(abs(p['err']-p['shrink'])-abs(p['err']) for p in C)]
for group in ['dev','val','cross']:
 print('conditional',group)
 A=[p for p in rows if p['group']==group and p['kind']=='injury' and p['target']]
 for k,H in dict(all=A,regular=[p for p in rows if p['group']==group and p['kind']=='injury' and not p['target']],role=[p for p in A if p['tactical']],same=[p for p in A if p['tactical'] and p['same']],guard=[p for p in A if p['tactical'] and p['same'] and p['ast']<4 and p['last']<p['peak']],long=[p for p in A if p['gap']>=2],strong=[p for p in A if p['pre_min']>=24 and p['pre_starts']>=.5],selected=[p for p in A if p['basepick']],first=[p for p in A if p['since']==1],late=[p for p in A if p['since']>1],high=[p for p in A if p['m']>=25]).items():print(k,describe(H))
 L=[r for r in lines if r['mode']=='injury' and r['group']==group and r['changed'] and r['delta']!=None]
 print('changes',[(r['day'],r['game'],r['delta']) for r in L])
