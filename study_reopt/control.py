from learn import *
def control(y):
 p=pd.read_csv('fitted.csv.gz',dtype={'gid':str,'pid':str}).set_index(['gid','pid']).to_dict('index')
 with gzip.open(f'control{y}.jsonl.gz','wt') as f:
  for g,raw in zip(map(json.loads,gzip.open(f'learn{y}.jsonl.gz')),stream(y),strict=True):
   i,_,_,_,_,cand,h,inj,status=raw
   by={x.player_id:x for x in cand};m=g['meta'];ss=g['sol']
   for code in ('fixed','cautious','norecent','penalty','fringe','fringeOnly'):
    pool=[]
    if code=='fixed' and not ss['base']:continue
    for j,a in m.items():
     v=p[i,j];x=by[j]
     if a['opened']:
      if code in ('fringe','fringeOnly') and x.avg_minutes>=6:continue
      if code=='norecent' and not x.recent_games_14d:continue
      if code=='penalty':x=replace(x,is_available=True,availability='ACTIVE',expected_power=0.,play_probability=0.)
      else:x=replace(x,is_available=True,availability='ACTIVE',expected_power=round(v['value'],2),play_probability=round(v['chance'],4))
     elif code=='fringeOnly':pass
     elif code=='cautious':x=replace(x,expected_power=round(max(0,x.expected_power+.5*v['U']),2))
     else:x=replace(x,expected_power=round(max(0,x.expected_power+v['U']),2))
     if code=='fixed' and j==ss['base'][-1]:x=replace(x,expected_power=x.expected_power+1000)
     pool.append(x)
    r=R._solve_exact_top_k(pool,top_k=3,max_questionable=1,punt_risk_lambda=1.,captain_mult=1. if code=='fixed' else 1.5)
    line=[]
    if r:
     z=r[0][1];assert not R.validate_lineup(z) and sum(x.availability=='QUESTIONABLE' for x in z.values())<=1
     line=[z[s].player_id for s in R.SLOTS]+[max((z[s] for s in R.SLOTS),key=lambda x:(x.expected_power,x.l10_avg_power)).player_id]
     if code=='fixed':assert line[-1]==ss['base'][-1]
    ss[code]=line
   print(json.dumps(g,separators=(',',':')),file=f)
if __name__=='__main__':
 with ProcessPoolExecutor(4) as pool:list(pool.map(control,range(2024,2028)))
