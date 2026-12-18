from pre import *
from dataclasses import replace
def stream(y):
 with open(f'p{y}.pkl','rb') as f:
  while True:
   try:yield pickle.load(f)
   except EOFError:return
def rate(a,k):return mean(v[k] for v in a)
def run(y):
 with gzip.open(f'decisions{y}.jsonl.gz','wt',compresslevel=3) as f:
  for i,day,cut,game,stamps,cand,h,inj,status in stream(y):
   active={x.player_id:x for x in cand if x.is_available}
   extra={x.player_id:replace(x,is_available=True,availability='ACTIVE',expected_power=0.,play_probability=0.) for x in cand if x.salary==3000 and x.availability=='DNP_RECENT' and status[x.player_id] not in ('Out','Doubtful','Questionable')}
   players=active|extra
   assert all(status[j] not in ('Out','Doubtful') for j in players)
   meta={};back=[]
   for j,x in active.items():
    t=h[j]
    if status[j] in ('Questionable',):continue
    for k in (0,1,2):
     if k==0 and status[j]!='Available':continue
     if not all(t[:k]) or t[k]:continue
     b=next((z for z in range(k,10) if t[z]),10)
     prev=[a for a in t[b:] if a]
     if len(prev)<2 or rate(prev,'minutes')<25 or rate(prev,'starter')<.5:continue
     back.append((j,k,b,any(inj[j][k:b]),rate(prev,'minutes')))
   for j,x in players.items():
    t=h[j];new=[v for v in t[:5] if v];old=[v for v in t[5:] if v]
    role=decay=0.;rec={}
    if len(new)>=3 and len(old)>=3 and min(rate(new,'minutes'),rate(old,'minutes'))>=12:
     def per(a,k):return 36*sum(v[k] for v in a)/sum(v['minutes'] for v in a)
     def load(a):return per(a,'fga')+.44*per(a,'fta')+1.5*per(a,'ast')
     r=load(new)-load(old);s=rate(new,'starter')-rate(old,'starter')
     m=rate(new,'minutes');d=rate(new,'actual_power')-rate(old,'actual_power')
     rec=dict(load=round(r,3),shift=round(s,3),recent=m,prior=rate(old,'minutes'),powerdiff=d)
     if abs(r)>=3 and r*s>=0 and m>=18:role=max(-3,min(3,.30*r+.75*s))*x.play_probability
     if min(m,rate(old,'minutes'))>=24 and abs(m-rate(old,'minutes'))<=3 and d<=-6 and per(new,'actual_power')<.85*per(old,'actual_power'):
      decay=max(-4,.25*d)*x.play_probability
    cases=[]
    if j in active and x.projected_minutes>=8:
     for l,k,b,verified,main in back:
      if j==l or x.team!=players[l].team:continue
      common=[a for a,w in zip(t[b:],h[l][b:]) if a and w];alone=[a for a in t[k:b] if a]
      if len(common)<2 or not alone or rate(common,'starter')>.5:continue
      m0=rate(common,'minutes');gain=rate(alone,'minutes')-m0
      if gain<4:continue
      lift=max(0,min(gain,x.projected_minutes-m0))
      cases.append(dict(star=players[l].name,prior_min=m0,extra_min=gain,carry=lift,injury=verified,k=k,absence=b-k,main=main))
    info=max(cases,key=lambda a:(a['injury'],a['carry'],a['extra_min']),default={})
    ret=-.5*info.get('carry',0)*x.expected_power/max(1,x.projected_minutes)
    meta[j]=dict(name=x.name,team=x.team,salary=x.salary,minutes=x.projected_minutes,e=x.expected_power,prob=x.play_probability,status=status[j],opened=j in extra,role=round(role,2),decay=round(decay,2),ret=round(ret,2),**info,**rec)
   cache={};sol={}
   def solve(code,op=0):
    pool=[];key=[]
    for j,p in players.items():
     a=meta[j]
     if j in extra:
      if not op or (op==3 and not p.recent_games_14d):continue
      if op==2:p=replace(p,play_probability=.6)
     adj=(a['role'] if 'R' in code else 0)+(a['decay'] if 'D' in code else 0)
     if 'B' in code and a.get('injury'):adj+=a['ret']
     if 'A' in code:adj+=a['ret']
     e=round(max(0,p.expected_power+max(-5,min(5,adj))),2)
     pool.append(replace(p,expected_power=e) if e!=p.expected_power else p)
     key.append((j,e,p.play_probability))
    key=tuple(key)
    if key in cache:return cache[key]
    result=R._solve_exact_top_k(pool,top_k=3,max_questionable=1,punt_risk_lambda=1.)
    line=[]
    if result:
     z=result[0][1];assert not R.validate_lineup(z) and sum(a.availability=='QUESTIONABLE' for a in z.values())<=1
     line=[z[s].player_id for s in R.SLOTS]+[max((z[s] for s in R.SLOTS),key=lambda a:(a.expected_power,a.l10_avg_power)).player_id]
    cache[key]=line
    return line
   for code in ('','R','D','RD','B','A','RDB','RDA'):
    sol[code or 'base']=solve(code)
    sol['M'+code]=solve(code,1)
    if code in ('','RD','RDB'):sol['Z'+code]=solve(code,2)
   sol['recent']=solve('',3)
   print(json.dumps(dict(gid=i,day=day,year=y,cut=cut,game=game,report=stamps,meta=meta,sol=sol),separators=(',',':')),file=f)
 print(y,flush=True)
if __name__=='__main__':
 with ProcessPoolExecutor(6) as pool:list(pool.map(run,range(2021,2028)))
