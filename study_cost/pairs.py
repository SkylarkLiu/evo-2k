from test_return import *
from roles import history,stats
from case_clock import Source,prep_replay
def pairs(raw,cand,meta):
 b=solve(cand,{})
 d={p['player_id']:p for p in raw}
 rows,_=flags(raw,cand,dt(meta['cut']),meta['day'],meta['year'])
 inj={p['pid']:p for p in rows if p['kind']=='injury' and p['target'] and p['remaining']>0}
 C={p.player_id:p for p in cand};H={}
 for i,p in C.items():
  ids=d[i]['team_last10_ids']
  z=dict(id=i,team=p.team,m=p.projected_minutes)
  history(z,ids,meta['cut'],meta['day'])
  z['seen5']=sum((e,i,p.team) in stats for e in ids[:5])
  H[i]=z
 result=[]
 for j,i in enumerate(b[:5]):
  if i==b[-1]:continue
  x=C[i];u=H[i];rec=inj.get(i,{})
  for t,y in C.items():
   if t in b:continue
   alt=b.copy();alt[j]=t
   if R.validate_lineup(dict(zip(R.SLOTS,[C[a] for a in alt[:5]]))) or sum(C[a].availability=='QUESTIONABLE' for a in alt[:5])>1:continue
   assert alt[-1]==b[-1] and len(set(alt)&set(b))==4
   v=H[t];cost=round(x.expected_power-y.expected_power,2)
   data=dict(**meta,slot=R.SLOTS[j],captain=C[b[-1]].name,original=' / '.join(C[a].name for a in b[:5]),out_id=i,in_id=t,out=x.name,sub=y.name,cost=cost,band=next(s for n,s in [(0,'nonpositive'),(1,'0-1'),(3,'1-3'),(4,'3-4'),(5,'4-5'),(8,'5-8'),(1000,'8+')] if cost<=n),out_e=x.expected_power,in_e=y.expected_power,saving=x.salary-y.salary,out_s=x.salary,in_s=y.salary,same=x.team==y.team,om=u['m'],im=v['m'],op=x.play_probability,ip=y.play_probability,os=u['s5'],ins=v['s5'],oa=u['ast'],ia=v['ast'],ofloor=u['floor'],ifloor=v['floor'],out_known=u['known'],in_known=v['known'],seen5=u['seen5'],injury=i in inj,inrisk=t in inj,returner=rec.get('returner',''),recovery=bool(rec.get('tactical')),left=rec.get('remaining',0),role=round(v['role']-u['role'],3),discount=round(rec.get('shrink',0)*max(0,x.expected_power)/max(1,u['m']),2))
   result.append(data)
 return b,result
def run(g):
 raw=g['pregame_players']
 assert all(not p.get('injury_status') and not p.get('vegas_over_under') for p in raw)
 cand=[x for x in R.build_strategy_candidates(raw,cfg=cfg,use_static_position_catalog=False,history_proxy_mode=True) if x.is_available]
 meta=dict(id=g['espn_event_id'],day=g['game_date_et'],game=g['game_key'],cut=g['cutoff'],year=g['year'],group={'season_dev':'dev','season_val':'val','case':'case'}.get(g['partition'],'cross'))
 return meta,*pairs(raw,cand,meta)
def demo():
 gs=[dict(r) for r in db.execute('select * from nba_hist_games where season_year=2027 and completed=1 and season_type=2 order by game_date_et,tipoff_utc')]
 gs.append(dict(season_year=2027,game_date_et='2026-12-17',slate_date_bjt='2026-12-18',tipoff_utc='2026-12-18T02:00:00Z',game_key='ATL@DEN',away_team='ATL',home_team='DEN',espn_event_id='401910132'))
 stt=defaultdict(list)
 for r in db.execute('select * from nba_hist_player_stats'):stt[r['espn_event_id']].append(dict(r))
 g=prep_replay()(Source(gs,stt),season_year=2027)['games'][-1]
 assert g['espn_event_id']=='401910132' and not g['actual_boxscore']['players']
 g.update(year=2027,partition='case')
 for p in g['pregame_players']:p['cutoff_bjt']=g['cutoff']
 return run(g)
if __name__=='__main__':
 with ProcessPoolExecutor(5) as ex,gzip.open('frozen_pairs.jsonl.gz','wt') as out:
  for y in [2026,2027]:
   for r in ex.map(run,json.load(gzip.open(str(y)+'-early10_proxy.json.gz')),chunksize=6):print(json.dumps(r),file=out)
 json.dump(demo(),open('case10.json','w'))
