"""Replay archived two-season features at previous Beijing calendar day 10:00; no network, source DB read-only."""
from datetime import date,datetime,timedelta,time
from zoneinfo import ZoneInfo
from pathlib import Path
from collections import Counter,defaultdict
import argparse,gzip,inspect,json,re,sqlite3
from src import nba_history_replay as history
from src.nba_data import find_team
BJT=ZoneInfo('Asia/Shanghai'); ET=ZoneInfo('America/New_York')
LAG=timedelta(hours=6)
DEV='2026-03-16'
def dt(v):return datetime.fromisoformat(v.replace('Z','+00:00'))
def court(v):return '@'.join((find_team(x) or {'abbr':x})['abbr'] for x in v.split('@'))
def point(g):
 return min(dt(g['tipoff_utc']),datetime.combine(date.fromisoformat(g['slate_date_bjt'])-timedelta(days=1),time(10),BJT))
def report_stamp(r):
 s=re.sub(r'[^A-Z0-9]','',r['report_slot'].upper())
 m=re.fullmatch(r'(\d{1,2})(\d{2})?(AM|PM)',s)
 if not m:return None
 h,mi,ap=m.groups()
 try:
  naive=datetime.combine(date.fromisoformat(r['game_date_et']),time(int(h)%12+(12 if ap=='PM' else 0),int(mi or 0)))
 except ValueError:return None
 a,b=naive.replace(tzinfo=ET,fold=0),naive.replace(tzinfo=ET,fold=1)
 return a if a.utcoffset()==b.utcoffset() else None
class Source:
 def __init__(self,games,stats):self.games=games;self.stats=stats
 def list_nba_hist_games(self,season_year,season_type,completed_only):
  return [g for g in self.games if g['season_year']==season_year]
 def load_all_nba_hist_player_stats(self):return self.stats
def prep_replay():
 src=inspect.getsource(history.build_zero_leakage_replay_dataset)
 main='    for day_et in sorted(games_by_day.keys()):'
 post=src.index('        # 当天所有比赛处理完毕后')
 ingest=src.index('        for g in day_games:',post)
 end=src.index('    eval_only =',ingest)
 body=src[ingest:].split('\n',1)[1][:end-(ingest+len('        for g in day_games:\n'))]
 body='\n'.join(x[4:] if x.startswith('    ') else x for x in body.split('\n'))
 body=body.replace('            continue\n','            continue\n') # only top-level missing-box continue becomes return
 body=body.replace('        if not box_rows:\n            continue','        if not box_rows:\n            return',1)
 assert 'def _ingest' not in src and body.strip()
 pre='''    pending=sorted(all_games,key=lambda g: (dt(g["tipoff_utc"]),str(g["espn_event_id"])))
    head=0
    last_cut=None
    sched = {d:{t for g in gs for t in (g["away_team"],g["home_team"])} for d,gs in games_by_day.items()}
    def _ingest(g):
        day_et = str(g["game_date_et"])
'''+body+'\n'
 src=src[:post]+src[end:]
 src=src.replace(main,pre+main+'''
        cut = min(point(g) for g in games_by_day[day_et])
        assert last_cut is None or cut >= last_cut
        last_cut=cut
        while head < len(pending):
            old = pending[head]
            # No official completion timestamp in the archive; allow only older ET days plus 6h since scheduled tip.
            if str(old["game_date_et"])>=day_et or dt(old["tipoff_utc"])+LAG>cut:
                break
            _ingest(old)
            head+=1''',1)
 src=src.replace('is_b2b = team_last_date.get(side_team) == prev_day_str','is_b2b = side_team in sched.get(prev_day_str,set())')
 src=src.replace('"slate_date": str(g["slate_date_bjt"]),','"slate_date":str(g["slate_date_bjt"]), "cutoff":cut.isoformat(),')
 src=src.replace('g.get("vegas_" + key)','None')
 src=src.replace('if not box_rows:\n                continue','if not box_rows and ev_id!="401910132":\n                continue')
 scope={**vars(history),'dt':dt,'LAG':LAG,'point':point}
 exec(compile(src,'strict10_archived_features','exec'),scope)
 return scope['build_zero_leakage_replay_dataset']
def main():
 ap=argparse.ArgumentParser()
 ap.add_argument('db');ap.add_argument('out')
 o=ap.parse_args();base=Path(o.out);c=sqlite3.connect(Path(o.db).resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row
 games=[dict(r) for r in c.execute("SELECT * FROM nba_hist_games WHERE completed=1 AND season_type=2 ORDER BY game_date_et,tipoff_utc") if (r['game_date_et'],r['game_key'])!=('2025-12-16','SAS@NYK')]
 stats=defaultdict(list)
 for r in c.execute("SELECT * FROM nba_hist_player_stats"):stats[str(r['espn_event_id'])].append(dict(r))
 bykey={(g['game_date_et'],court(g['game_key'])):g for g in games}
 byid={str(g['espn_event_id']):g for g in games}
 qa={}
 for y in (2026,2027):
  count=Counter()
  for r in c.execute('SELECT * FROM nba_hist_injuries'):
   g=bykey.get((r['game_date_et'],court(r['game_key'])))
   if not g or g['season_year']!=y:continue
   rd=report_stamp(r)
   if rd is None:count['bad_report_stamp']+=1;continue
   count['injury_rows']+=1
   count['rows_at_10']+=rd<=point(g)
   if rd<=point(g): count['visible_at_10_'+r['status']]+=1
  out=prep_replay()(Source(games,stats),season_year=y)
  aa=history.verify_zero_leakage(out['games']); assert aa['passed']
  limit=Counter()
  for g in out['games']:
   g['year']=y; day=g['game_date_et']; cut=dt(g['cutoff']); g['partition']='season_dev' if y==2026 and day<DEV else 'season_val' if y==2026 else 'cross_seen' if day<'2026-12-15' else 'cross_recent'
   g['vegas_over_under']=g['vegas_home_spread']=None
   if cut!=point(byid[g['espn_event_id']]):limit['earlier_common_et_day_cut']+=1
   for p in g['pregame_players']:
    p['cutoff_bjt']=cut.isoformat()
    ids=set(p['team_last10_ids'])|{x['event_id'] for x in p['prior_log_14']}
    assert all(e!=g['espn_event_id'] and byid[e]['season_year']==y and dt(byid[e]['tipoff_utc'])+LAG<=cut and byid[e]['game_date_et']<day for e in ids)
  with gzip.open(base/f'{y}-early10_proxy.json.gz','wt',encoding='utf8',compresslevel=3) as f:json.dump(out.pop('games'),f,separators=(',',':'),ensure_ascii=False)
  qa[y]={**out,**aa,**count,**limit}
  print(y,qa[y],flush=True)
 (base/'audit_10.json').write_text(json.dumps(qa,ensure_ascii=False,indent=2))
if __name__=='__main__':main()
