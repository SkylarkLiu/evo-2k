import subprocess,json,glob,hashlib,concurrent.futures,pathlib
def get(a):
 p=pathlib.Path('raw',a['name'])
 if not p.exists():subprocess.run(['curl','-sfL','--retry','2','--max-time','80',a['browser_download_url'],'-o',str(p)])
 print(p,p.stat().st_size if p.exists() else None,a['size'],flush=True)
 if p.exists():
  assert p.stat().st_size==a['size']
  if a.get('digest'):assert 'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()==a['digest']
with concurrent.futures.ThreadPoolExecutor(5) as ex:list(ex.map(get,[a for n in glob.glob('espn*.json') for a in json.load(open(n))['assets'] if a['name'].endswith(tuple(str(y)+'.csv' for y in range(2021,2026)))]))
