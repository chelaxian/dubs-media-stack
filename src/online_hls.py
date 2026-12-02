"""Segment-wise HLS download for Kinogo 4K streams.

The player signs segment requests with a short-lived stream token (about five minutes), so a single
ffmpeg run with static headers stops half way. Here segments are fetched by this module; when the
server answers 403 the caller-supplied resolver asks the on-demand browser for a fresh token and the
download continues from the first missing segment. The bytes are piped into ffmpeg, which remuxes
the fragmented MP4 into the final .mkv without re-encoding."""
import logging,os,re,subprocess,time
import urllib.parse as up
from concurrent.futures import ThreadPoolExecutor

import requests

BATCH=8

class Expired(Exception):
 """The server refused the request token (HTTP 401/403)."""

def _proxies(proxy):
 return {'http':proxy,'https':proxy} if proxy else None

def _get(sess,url,hdr,proxy,timeout=40):
 r=sess.get(url,headers=hdr,proxies=_proxies(proxy),timeout=timeout)
 if r.status_code in (401,403):raise Expired(url)
 r.raise_for_status()
 return r

def _segment(sess,url,hdr,proxy,attempts=4):
 """Retry transient segment failures without accepting a truncated response."""
 for attempt in range(attempts):
  try:
   response=_get(sess,url,hdr,proxy,timeout=60)
   data=response.content
   # Content-Length refers to the encoded representation, before requests decoding.
   length=response.headers.get('Content-Length')
   if length and not response.headers.get('Content-Encoding') and len(data)!=int(length):
    raise requests.exceptions.ChunkedEncodingError('incomplete HLS segment')
   if not data:raise requests.exceptions.ChunkedEncodingError('empty HLS segment')
   return data
  except Expired:
   raise
  except (requests.RequestException,ValueError):
   if attempt+1==attempts:raise
   time.sleep(min(2**attempt,4))

def parse_playlist(text,base):
 """Return (init_url_or_None, [(segment_url, seconds)]) for a media playlist."""
 init=None;segs=[];dur=0.0
 for line in text.splitlines():
  line=line.strip()
  if line.startswith('#EXT-X-MAP:'):
   m=re.search(r'URI="([^"]+)"',line)
   if m:init=up.urljoin(base,m.group(1))
  elif line.startswith('#EXTINF:'):
   try:dur=float(line[8:].split(',')[0])
   except ValueError:dur=0.0
  elif line and not line.startswith('#'):
   segs.append((up.urljoin(base,line),dur));dur=0.0
 return init,segs

def load_playlist(sess,url,hdr,proxy):
 m=_get(sess,url,hdr,proxy).text
 if '#EXTINF' in m:return parse_playlist(m,url)
 lines=[l.strip() for l in m.splitlines() if l.strip() and not l.startswith('#')]
 if not lines:raise RuntimeError('пустой плейлист')
 index=up.urljoin(url,lines[-1] if len(lines)==1 else lines[0])
 return parse_playlist(_get(sess,index,hdr,proxy).text,index)

def _pick(sess,candidates,hdr,proxy,level,route_only=False):
 """First (url, route) whose playlist loads; routes: direct first, then the provider proxy."""
 last='нет доступных зеркал'
 for lv,url in candidates:
  if level is not None and lv!=level:continue
  for route in ((proxy,) if route_only else ((None,proxy) if proxy else (None,))):
   try:
    init,segs=load_playlist(sess,url,hdr,route)
    if segs:return lv,route,init,segs
   except Expired:last='токен потока отклонён'
   except (requests.RequestException,RuntimeError) as exc:last=str(exc)[:120]
 raise RuntimeError(last)

def _ffprobe_duration(path):
 try:
  out=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',path],capture_output=True,text=True,timeout=60).stdout.split()
  return float(out[0]) if out else 0.0
 except (subprocess.SubprocessError,ValueError):return 0.0

def run(resolve,dest,proxy='',limit=6*3600,workers=4,max_refresh=15):
 """resolve() -> {'candidates':[(level,url),...], 'headers':{...}} (called again for a fresh token).

 Raises RuntimeError unless the finished file covers at least 97% of the playlist duration."""
 deadline=time.time()+limit;tmp=dest+'.part.mkv'
 sess=requests.Session();sess.trust_env=False;pool=ThreadPoolExecutor(workers)
 use_proxy=False;level=None;segs=None;k=0;refreshes=0;stalled=0;proc=None
 def resolve_route(preferred):
  # Retain partial data during transient browser failures, with bounded retries.
  routes=(preferred,not preferred) if proxy else (False,)
  for attempt in range(3):
   for route in routes:
    try:return route,resolve(route)
    except RuntimeError as exc:last=exc
   if attempt==2 or time.time()>=deadline:raise last
   delay=min(10*(2**attempt),max(0,deadline-time.time()))
   logging.info('online hls: browser unavailable; retry in %d seconds',delay)
   time.sleep(delay)
 try:
  use_proxy,res=resolve_route(use_proxy)
  while True:
   hdr=res['headers']
   for attempt in range(7):
    try:
     level,route,init,cur=_pick(sess,res['candidates'],hdr,res['route'],level,route_only=True);break
    except RuntimeError as exc:
     # the player hands out a random subset of mirrors per request; ask again for another set
     if attempt==6:raise
     delay=min(10*(2**attempt),120)
     logging.info('online hls: no usable mirror (%s); retry in %d seconds',exc,delay);time.sleep(delay);use_proxy=bool(proxy) and not use_proxy;use_proxy,res=resolve_route(use_proxy);hdr=res['headers']
   if segs is None:
    segs=cur;expected=sum(d for _,d in segs)
    proc=subprocess.Popen(['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-f','mp4','-i','pipe:0','-map','0','-c','copy',tmp],stdin=subprocess.PIPE,stderr=subprocess.PIPE)
    if init:proc.stdin.write(_get(sess,init,hdr,route).content)
   elif len(cur)!=len(segs):raise RuntimeError('плейлист изменился во время загрузки')
   else:segs=cur
   before=k
   try:
    while k<len(segs):
     if time.time()>deadline:raise RuntimeError('превышено время загрузки')
     batch=segs[k:k+BATCH]
     futs=[pool.submit(_segment,sess,u,hdr,route) for u,_ in batch]
     failed=None
     for f in futs:
      try:data=f.result()
      except Expired as exc:failed=exc;break
      proc.stdin.write(data);k+=1
     if failed:raise failed
    break
   except Expired:
    stalled=stalled+1 if k==before else 0
    refreshes+=1
    if refreshes>max_refresh or stalled>=2:raise RuntimeError('сервер отклоняет токен потока (сегмент %d из %d)'%(k,len(segs)))
    logging.info('online hls token refresh at segment %d/%d',k,len(segs))
    use_proxy,res=resolve_route(use_proxy)
  proc.stdin.close();err=proc.stderr.read().decode('utf-8','replace');rc=proc.wait()
  if rc!=0:raise RuntimeError('ffmpeg: '+(err.strip().splitlines() or [str(rc)])[-1][:200])
  got=_ffprobe_duration(tmp)
  if os.path.getsize(tmp)<20*1024*1024 or got<expected*0.97:raise RuntimeError('получено %d из %d мин'%(got//60,expected//60))
  os.replace(tmp,dest);return dest
 except BrokenPipeError:
  raise RuntimeError('ffmpeg завершился раньше времени')
 finally:
  pool.shutdown(wait=False,cancel_futures=True)
  if proc and proc.poll() is None:proc.kill()
  if os.path.exists(tmp):os.unlink(tmp)
