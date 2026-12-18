import pandas as pd,duckdb as dd,unicodedata,re,collections
from functools import lru_cache
@lru_cache(None)
def name(x):return re.sub('(jr|sr|iii|ii|iv)$','',re.sub('[^a-z]','',unicodedata.normalize('NFKD',(x or '').lower())))
D=pd.read_csv('enriched.csv.gz')
M={r.gid:str(r.nba).zfill(10) for r in pd.read_csv('game_ids.csv').itertuples()}
names=collections.defaultdict(set)
for y,p,n in dd.sql("select season,player_id,name from 'raw/player_seasons_*.parquet'").fetchall():
 if n:names[y,name(n)].add(p)
active=collections.defaultdict(set);teams=collections.Counter()
for i,t,p in dd.sql("select game_id,team_id,player_id from 'raw/player_game_status_*.parquet' where played and game_id like '002%'").fetchall():
 active[i].add(p);teams[i,t]+=1
counts=collections.Counter(i for (i,t),n in teams.items() if n>=5)
fill=[];bad=0
for r in D.itertuples():
 if r.gid==401910132:continue
 p=names[r.year,name(r.name)];i=M[r.gid]
 if len(p)!=1 or counts[i]!=2:continue
 if r.played==1 and not active[i]&p:bad+=1
 if pd.isna(r.played) and not active[i]&p:fill.append(r.Index)
print('official negatives',len(fill),'known positives mismatch',bad)
D['inferred']=0
D.loc[fill,'inferred']=1
D.loc[fill,['played','actual_m','actual_p']]=0
print(D.groupby('year').agg({'inferred':'sum','played':'count','gid':'size'}))
D.to_csv('complete.csv.gz',index=False)
