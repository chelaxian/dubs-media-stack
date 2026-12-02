"""Sandboxed ffmpeg runner for online-cinema streams.

The worker only writes small job files; this separate unit holds the relaxed
syscall policy ffmpeg needs, and has no access to any credentials.
Kinogo «4K Качество» media is only served to the player's own browser session, so those jobs are
downloaded segment by segment by the on-demand browser unit (online_browser.py) into a parts
directory; this unit then joins the parts with ffmpeg (stream copy) and verifies the result.
"""
import json,logging,os,re,secrets,shutil,subprocess,sys,time
from pathlib import Path
import runtime as rt
import online_sources

ROOT=rt.worker_root()/'fetch'
BROWSER=rt.worker_root()/'browser'
BROWSER_LIMIT=3*3600
ALLOWED=re.compile(r'^/mnt/torrent/complete/tv/Panel/[0-9a-f]{32}/[^/\x00]{1,200}\.mkv$')
HTTPS=re.compile(r'^https://[A-Za-z0-9.-]+/')
PLAYER_KEYS=('player','host','season','episode','mid','tid')

def atomic(path,data):
 tmp=path.with_name('.'+path.name+'.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False));os.chmod(tmp,0o640);os.replace(tmp,path)

def browser_download(player,proxy,use_proxy=None,wait=BROWSER_LIMIT+600,height=None):
 """Queue a download job for the on-demand browser unit (started by its path unit) and wait for the parts."""
 for sub in ('queue','done'):(BROWSER/sub).mkdir(parents=True,exist_ok=True)
 jid=secrets.token_hex(16);job={k:player[k] for k in PLAYER_KEYS};job['proxy']=proxy or ''
 parts=BROWSER/'parts'/jid;job['out']=str(parts)
 if height is not None:job['height']=int(height)
 if use_proxy is not None:job['use_proxy']=bool(use_proxy)
 atomic(BROWSER/'queue'/(jid+'.json'),job)
 done=BROWSER/'done'/(jid+'.json');end=time.time()+wait
 try:
  while time.time()<end:
   if done.exists():
    try:result=json.loads(done.read_text())
    finally:done.unlink(missing_ok=True)
    if not result.get('ok'):raise RuntimeError('браузер: '+str(result.get('error'))[:200])
    result['parts']=parts;return result
   time.sleep(2)
  raise RuntimeError('браузер не завершил загрузку вовремя')
 except Exception:
  (BROWSER/'queue'/(jid+'.json')).unlink(missing_ok=True);shutil.rmtree(parts,ignore_errors=True);raise

def durations(path):
 """#EXTINF values of the browser-saved HLS media playlist."""
 out=[]
 try:lines=path.read_text().splitlines()
 except OSError:return out
 for line in lines:
  if line.startswith('#EXTINF:'):
   try:out.append(float(line[8:].split(',')[0]))
   except ValueError:pass
 return out

def _duration(path):
 try:
  out=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',path],capture_output=True,text=True,timeout=120).stdout.split()
  return float(out[0]) if out else 0.0
 except (subprocess.SubprocessError,ValueError):return 0.0

def _media_resolution(path):
 try:
  p=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height','-of','json',path],capture_output=True,text=True,timeout=120,check=True)
  stream=json.loads(p.stdout)['streams'][0];return int(stream['width']),int(stream['height'])
 except (subprocess.SubprocessError,ValueError,KeyError,IndexError):return 0,0

def assemble(parts,dest,limit=3600,height=None,voice=None):
 """Join init + segments (fragmented MP4) into dest with ffmpeg stream copy and verify the duration.

 Raises RuntimeError unless the finished file covers at least 97% of the playlist duration."""
 parts=Path(parts);init=parts/'init.mp4';durs=durations(parts/'index.m3u8');expected=sum(durs)
 if not init.exists() or not durs:raise RuntimeError('сегменты серии не получены')
 missing=[i for i in range(1,len(durs)+1) if not (parts/('seg-%d.m4s'%i)).exists()]
 if missing:raise RuntimeError('не получено %d из %d сегментов'%(len(missing),len(durs)))
 tmp=dest+'.part.mkv';proc=None
 try:
  cmd=['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-f','mp4','-i','pipe:0','-map','0','-c','copy']
  if voice:cmd+=['-metadata:s:a:0','title='+str(voice)[:100]]
  proc=subprocess.Popen(cmd+[tmp],stdin=subprocess.PIPE,stderr=subprocess.PIPE)
  with open(init,'rb') as f:shutil.copyfileobj(f,proc.stdin,1024*1024)
  for i in range(1,len(durs)+1):
   with open(parts/('seg-%d.m4s'%i),'rb') as f:shutil.copyfileobj(f,proc.stdin,1024*1024)
  proc.stdin.close()
  err=proc.stderr.read().decode('utf-8','replace');rc=proc.wait(timeout=limit)
  if rc!=0:raise RuntimeError('ffmpeg: '+(err.strip().splitlines() or [str(rc)])[-1][:200])
  got=_duration(tmp)
  if os.path.getsize(tmp)<20*1024*1024 or got<expected*0.97:raise RuntimeError('получено %d из %d мин'%(got//60,expected//60))
  if height:
   width,actual_height=_media_resolution(tmp)
   if width<height*16/9*0.95 and actual_height<height*0.95:raise RuntimeError('качество файла не соответствует выбранному')
  os.replace(tmp,dest);return dest
 except BrokenPipeError:
  raise RuntimeError('ffmpeg завершился раньше времени')
 finally:
  if proc is not None and proc.poll() is None:proc.kill()
  if os.path.exists(tmp):os.unlink(tmp)

def player_job(job,proxy):
 """Kinogo 4K: the browser downloads the episode (direct route first, then the proxy), ffmpeg joins it."""
 pl=job['player']
 for route in ((False,True) if proxy else (False,)):
  parts=None
  try:
   res=browser_download(pl,proxy,use_proxy=route,height=job.get('height'));parts=res['parts']
   if job.get('height') and res.get('height')!=int(job['height']):raise RuntimeError('качество потока отличается от выбранного')
   assemble(parts,job['dest'],height=res['height'],voice=job.get('voice'));return {'ok':True,'size':os.path.getsize(job['dest']),'height':res['height'],'segments':res['segments']}
  except RuntimeError as exc:
   logging.warning('online 4k: route=%s failed: %s','proxy' if route else 'direct',exc);last=exc
  finally:
   if parts is not None:shutil.rmtree(parts,ignore_errors=True)
 raise last

def run_job(path):
 job=json.loads(path.read_text());jid=path.stem
 if not re.fullmatch(r'[0-9a-f]{32}',jid):raise ValueError('bad id')
 if not ALLOWED.match(job['dest']) or job['provider'] not in online_sources.PROVIDERS:raise ValueError('rejected job')
 cand={'provider':job['provider'],'urls':job.get('urls') or [],'proxy':job.get('proxy') or ''}
 try:
  if job.get('player'):
   pl=job['player']
   if job['provider']!='kinogo' or not str(pl.get('host','')).startswith(online_sources.PROVIDERS['kinogo']['base']+'/') or not HTTPS.match(str(pl.get('player',''))):raise ValueError('rejected player job')
   player_job(job,cand['proxy']);return {'ok':True,'size':os.path.getsize(job['dest'])}
  if not cand['urls'] or any(not HTTPS.match(u) for u in cand['urls']):raise ValueError('rejected job')
  if job.get('video'):
   if not HTTPS.match(job['video']) or any(not HTTPS.match(u) for _,u in job.get('audio') or []):raise ValueError('rejected job')
   cand['video']=job['video'];cand['audio']=[(str(n)[:60],u) for n,u in job.get('audio') or []]
  online_sources.download(cand,job['dest']);return {'ok':True,'size':os.path.getsize(job['dest'])}
 except Exception as exc:return {'ok':False,'error':str(exc)[:300]}
 finally:
  if os.path.exists(job.get('dest','')+'.part.mkv'):os.unlink(job['dest']+'.part.mkv')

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
