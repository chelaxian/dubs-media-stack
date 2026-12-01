"""Sandboxed ffmpeg runner for online-cinema streams.

The worker only writes small job files; this separate unit holds the relaxed
syscall policy ffmpeg needs, and has no access to any credentials.
"""
import json,logging,os,re,sys,time
from pathlib import Path
import runtime as rt
import online_sources

ROOT=rt.worker_root()/'fetch'
ALLOWED=re.compile(r'^/mnt/torrent/complete/tv/Panel/[0-9a-f]{32}/[^/\x00]{1,200}\.mkv$')

def atomic(path,data):
 tmp=path.with_name('.'+path.name+'.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False));os.chmod(tmp,0o640);os.replace(tmp,path)

def run_job(path):
 job=json.loads(path.read_text());jid=path.stem
 if not re.fullmatch(r'[0-9a-f]{32}',jid):raise ValueError('bad id')
 if not ALLOWED.match(job['dest']) or not job['urls'] or any(not re.match(r'^https://[A-Za-z0-9.-]+/',u) for u in job['urls']):raise ValueError('rejected job')
 cand={'provider':job['provider'],'urls':job['urls']}
 try:
  online_sources.download(cand,job['dest']);return {'ok':True,'size':os.path.getsize(job['dest'])}
 except Exception as exc:return {'ok':False,'error':str(exc)[:300]}

def main():
 logging.basicConfig(level=logging.INFO)
 for sub in ('queue','done'):(ROOT/sub).mkdir(parents=True,exist_ok=True)
 while True:
  for path in sorted((ROOT/'queue').glob('*.json')):
   try:result=run_job(path)
   except Exception as exc:result={'ok':False,'error':'invalid job: '+str(exc)[:100]}
   atomic(ROOT/'done'/path.name,result);path.unlink(missing_ok=True)
  for path in (ROOT/'done').glob('*.json'):
   if time.time()-path.stat().st_mtime>86400:path.unlink(missing_ok=True)
  time.sleep(2)

if __name__=='__main__':main()
