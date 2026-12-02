"""Sandboxed ffmpeg runner for online-cinema streams.

The worker only writes small job files; this separate unit holds the relaxed
syscall policy ffmpeg needs, and has no access to any credentials.
Kinogo 4K links are signed by the player, so those jobs first ask the short-lived
browser unit (online_browser.py) for fresh links, then ffmpeg downloads them.
"""
import json,logging,os,re,secrets,sys,time
from pathlib import Path
import runtime as rt
import online_sources,online_hls

ROOT=rt.worker_root()/'fetch'
BROWSER=rt.worker_root()/'browser'
ALLOWED=re.compile(r'^/mnt/torrent/complete/tv/Panel/[0-9a-f]{32}/[^/\x00]{1,200}\.mkv$')
HTTPS=re.compile(r'^https://[A-Za-z0-9.-]+/')
MIN_4K_FALLBACK=1080

def atomic(path,data):
 tmp=path.with_name('.'+path.name+'.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False));os.chmod(tmp,0o640);os.replace(tmp,path)

def browser_links(player,proxy,wait=180,use_proxy=None):
 """Queue a job for the on-demand browser unit (started by its path unit) and wait for the result."""
 for sub in ('queue','done'):(BROWSER/sub).mkdir(parents=True,exist_ok=True)
 jid=secrets.token_hex(16);job=dict(player);job['proxy']=proxy or ''
 if use_proxy is not None:job['use_proxy']=use_proxy
 atomic(BROWSER/'queue'/(jid+'.json'),job)
 done=BROWSER/'done'/(jid+'.json');end=time.time()+wait
 while time.time()<end:
  if done.exists():
   try:result=json.loads(done.read_text())
   finally:done.unlink(missing_ok=True)
   if not result.get('ok'):raise RuntimeError('браузер: '+str(result.get('error'))[:200])
   return result
  time.sleep(1)
 (BROWSER/'queue'/(jid+'.json')).unlink(missing_ok=True)
 raise RuntimeError('браузер не ответил вовремя')

def run_job(path):
 job=json.loads(path.read_text());jid=path.stem
 if not re.fullmatch(r'[0-9a-f]{32}',jid):raise ValueError('bad id')
 if not ALLOWED.match(job['dest']) or job['provider'] not in online_sources.PROVIDERS:raise ValueError('rejected job')
 cand={'provider':job['provider'],'urls':job.get('urls') or [],'proxy':job.get('proxy') or ''}
 try:
  if job.get('player'):
   pl=job['player']
   if job['provider']!='kinogo' or not str(pl.get('host','')).startswith(online_sources.PROVIDERS['kinogo']['base']+'/') or not HTTPS.match(str(pl.get('player',''))):raise ValueError('rejected player job')
   def resolve(use_proxy=False):
    res=browser_links({k:pl[k] for k in ('player','host','season','episode','mid','tid')},cand['proxy'],use_proxy=use_proxy)
    levels=sorted((int(h) for h in res['quality'] if int(h)>=MIN_4K_FALLBACK),reverse=True)
    if not levels:raise RuntimeError('в плеере нет качества 1080p и выше')
    flat=[]
    for h in levels:
     v=res['quality'][str(h)]
     flat+=[(h,u) for u in (v if isinstance(v,list) else str(v).split(' or ')) if HTTPS.match(u)]
    if not flat:raise RuntimeError('нет подходящих ссылок на поток')
    return {'candidates':flat,'headers':res['headers'],'route':cand['proxy'] if res.get('use_proxy') else None}
   online_hls.run(resolve,job['dest'],cand['proxy']);return {'ok':True,'size':os.path.getsize(job['dest'])}
  else:
   if not cand['urls'] or any(not HTTPS.match(u) for u in cand['urls']):raise ValueError('rejected job')
   if job.get('video'):
    if not HTTPS.match(job['video']) or any(not HTTPS.match(u) for _,u in job.get('audio') or []):raise ValueError('rejected job')
    cand['video']=job['video'];cand['audio']=[(str(n)[:60],u) for n,u in job.get('audio') or []]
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

