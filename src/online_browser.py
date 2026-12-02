"""On-demand headless Chrome that downloads Kinogo «4K Качество» episodes through the real player.

The CDN rejected requests made outside the player's browser session in observed tests. The browser
opens the real player, selects the wanted quality, steps
through the episode like a viewer seeking forward, and saves every media segment the player itself
downloads. The fetcher role then joins the segments with ffmpeg.

Runs in its own unit (dubs-browser.service), started by a path unit only when a job file exists, and
exits when the queue is empty. Jobs carry public page URLs only; no credentials. Python here is the
venv interpreter with Playwright; no project imports.
"""
import json,os,re,shutil,sys,time
from pathlib import Path

ROOT=Path(os.environ.get('SERIES_CONTROL_WORKER_ROOT','/var/lib/series-control-worker'))/'browser'
CHROME=os.environ.get('DUBS_CHROME','/usr/bin/chromium')
HTTPS=re.compile(r'^https://[A-Za-z0-9.-]+/[^\s"<>\\]{0,3000}$')
ID=re.compile(r'^[0-9a-f]{32}$')
BNSI=re.compile(r'/bnsi/movies/(\d+)$')
MEDIA=re.compile(r'^(https://[A-Za-z0-9.-]+/\d+/[A-Za-z0-9_-]+)/(?:seg-(\d+)-f\d+-v\d+-a\d+\.m4s|init-c\d+-f\d+-v\d+-a\d+\.mp4|index-f\d+-v\d+-a\d+\.m3u8)$')
QUALITIES=(2160,1440,1080)  # tried in this order: the best quality the player offers for the episode
STEP=60.0                  # seconds of video buffered per seek, like the real player before it stalls
IDLE=5.0                   # no new segment for this long -> seek to the end of the buffer
LIMIT=3*3600
VIDEO="document.querySelector('#player video')||document.querySelector('video')"
STATE="(()=>{const v=%s;if(!v)return null;const b=v.buffered;return {ct:v.currentTime,end:b.length?b.end(b.length-1):0,dur:v.duration||0,paused:v.paused,err:v.error?v.error.code:0}})()"%VIDEO
SEEK="(t)=>{const v=%s;if(v)v.currentTime=t}"%VIDEO

def durations(path):
 """#EXTINF values of an HLS media playlist."""
 out=[]
 try:lines=path.read_text().splitlines()
 except OSError:return out
 for line in lines:
  if line.startswith('#EXTINF:'):
   try:out.append(float(line[8:].split(',')[0]))
   except ValueError:pass
 return out

class Harvest:
 """Saves what the player downloads; only files of the rendition whose playlist was seen last."""
 def __init__(self,out,mid):
  self.out=out;self.mid=mid;self.segs={};self.base=None;self.active=False;self.switched=False;self.changed=False;self.bytes=0
 def save(self,name,body):
  tmp=self.out/('.'+name+'.tmp');tmp.write_bytes(body);os.replace(tmp,self.out/name)
 def response(self,r):
  u=r.url.split('?')[0]
  m=BNSI.search(u)
  if m:
   if self.active and m.group(1)!=self.mid:self.switched=True  # the player moved on to another video
   return
  m=MEDIA.match(u)
  if not m or not self.active or self.switched:return
  base,n,kind=m.group(1),m.group(2),u.rsplit('/',1)[-1]
  if kind.startswith('index-'):
   if r.status!=200:return
   if self.base and self.base!=base and self.segs:
    self.changed=True;return
   try:body=r.body()
   except Exception:return
   self.base=base;self.save('index.m3u8',body);return
  if base!=self.base or r.status!=200:return
  try:body=r.body()
  except Exception:return
  if n:
   if int(n) in self.segs:return
   self.save('seg-%d.m4s'%int(n),body);self.segs[int(n)]=len(body);self.bytes+=len(body)
  else:self.save('init.mp4',body)

def click(frame,sel,prefix):
 return frame.evaluate("([sel,prefix])=>{const el=Array.from(document.querySelectorAll(sel)).find(e=>(e.innerText||'').trim().startsWith(prefix));if(!el)return '';el.click();return (el.innerText||'').trim().slice(0,40)}",[sel,prefix])

def select_quality(pg,frame,requested=None):
 """Open the gear menu and pick the best of QUALITIES the player offers; 0 when there is none."""
 click(frame,'[data-allplay="settings"]','Настройки');pg.wait_for_timeout(400)
 click(frame,'.allplay__control--forward','Качество');pg.wait_for_timeout(400)
 for h in ((int(requested),) if requested else QUALITIES):
  if h not in QUALITIES:continue
  if click(frame,'[data-allplay="quality"]','%dp'%h):return h
 return 0

def download(job,out,limit=LIMIT):
 """Download one episode into directory out (init.mp4, index.m3u8, seg-N.m4s); returns a summary."""
 from playwright.sync_api import sync_playwright
 for k in ('player','host'):
  if not HTTPS.match(job.get(k,'')):raise ValueError('bad '+k)
 out.mkdir(parents=True,exist_ok=True)
 mid=str(int(job['mid']));season=str(int(job['season']));episode=str(int(job['episode']));tid=str(int(job['tid']))
 seen=[];h=Harvest(out,mid)
 def on_response(r):
  m=BNSI.search(r.url.split('?')[0])
  if m:
   if h.active and m.group(1)!=mid:h.switched=True
   try:seen.append((m.group(1),r.text()))
   except Exception:pass
   return
  h.response(r)
 proxy=job.get('proxy') if job.get('use_proxy',bool(job.get('proxy'))) else None
 if proxy and not re.match(r'^(https?|socks5)://[A-Za-z0-9.\-:\[\]]+(/.*)?$',proxy):raise ValueError('bad proxy')
 with sync_playwright() as p:
  args=['--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--mute-audio','--no-first-run','--disable-extensions','--autoplay-policy=no-user-gesture-required']
  opts={'executable_path':CHROME,'args':args}
  if proxy:opts['proxy']={'server':proxy}
  browser=p.chromium.launch(**opts)
  try:
   # Use the installed browser version: the previously hard-coded version received HTTP 403 in testing.
   ua='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/%s.0.0.0 Safari/537.36'%browser.version.split('.')[0]
   ctx=browser.new_context(user_agent=ua,locale='ru-RU');pg=ctx.new_page();pg.set_default_timeout(8000)
   host=job['host'];player=job['player']
   pg.route(host,lambda r:r.fulfill(status=200,content_type='text/html',body='<html><body><iframe src="'+player+'" width="900" height="500" allow="autoplay; fullscreen"></iframe></body></html>'))
   pg.route('**/*',lambda r:r.abort() if r.request.resource_type in ('image','font') else r.fallback())
   pg.on('response',on_response)
   pg.goto(host,wait_until='domcontentloaded')
   frame=None;end=time.time()+25
   while time.time()<end and not seen:pg.wait_for_timeout(300)
   frame=next((f for f in pg.frames if f.url.startswith(player.split('?')[0])),None)
   def pick(name,value):
    sel=frame.locator('.select[data-select^="%s"] button.select__item'%name)
    if not sel.count():return
    sel.first.click(timeout=3000,force=True)
    item=frame.locator('.select[data-select^="%s"] .select__drop-item[data-id="%s"]'%(name,value))
    if item.count():item.first.click(timeout=3000,force=True)
    pg.wait_for_timeout(900)
   def data():
    c=[t for i,t in seen if i==mid]
    return json.loads(c[-1]) if c else None
   if frame and not data():
    pick('seasonType',season);pick('episodeType',episode);pick('translationType','t'+tid)
    end=time.time()+20
    while time.time()<end and not data():pg.wait_for_timeout(300)
   if not data():raise RuntimeError('плеер не вернул ссылки для серии')
   h.active=True
   height=select_quality(pg,frame,job.get('height'))
   if not height:raise RuntimeError('в плеере нет качества 1080p и выше')
   pg.wait_for_timeout(1500);deadline=time.time()+limit
   start_deadline=min(deadline,time.time()+90)
   while not h.segs and time.time()<start_deadline:
    try:frame.locator('video').first.click(force=True,timeout=2000)
    except Exception:pass
    pg.wait_for_timeout(2500)
   if not h.segs:raise RuntimeError('плеер не начал загружать поток')
   count=0;last=time.time();last_progress=last;seek_at=0;seeks=0
   while time.time()<deadline and not h.switched and not h.changed:
    s=frame.evaluate(STATE)
    if not s:raise RuntimeError('плеер без видео')
    if s['err']:raise RuntimeError('плеер: ошибка видео %d'%s['err'])
    if len(h.segs)>count:count=len(h.segs);last=last_progress=time.time()
    if time.time()-last_progress>120:raise RuntimeError('поток не отвечает более двух минут')
    if s['dur'] and s['end']>=s['dur']-1 and time.time()-last>4:break
    if not s['paused']:frame.evaluate("(()=>{const v=%s;if(v)v.pause()})()"%VIDEO)
    if s['dur'] and (s['end']-s['ct']>=STEP or time.time()-last>IDLE) and time.time()-seek_at>2:
     frame.evaluate(SEEK,s['end']+0.05);seeks+=1;seek_at=last=time.time()
    pg.wait_for_timeout(500)
   if h.switched or h.changed:raise RuntimeError('плеер переключил источник во время загрузки')
   durs=durations(out/'index.m3u8')
   if not durs:raise RuntimeError('плейлист серии не получен')
   starts=[];t=0.0
   for d in durs:starts.append(t);t+=d
   for rnd in range(3):  # seek to the start of every segment the player skipped
    missing=[i for i in range(1,len(durs)+1) if i not in h.segs]
    if not missing:break
    print('browser: repair round %d, %d missing of %d'%(rnd+1,len(missing),len(durs)),flush=True)
    for i in missing:
     if time.time()>deadline:break
     frame.evaluate(SEEK,starts[i-1]+0.01)
     end=time.time()+12
     while i not in h.segs and time.time()<end:pg.wait_for_timeout(250)
    pg.wait_for_timeout(1500)
   if len(h.segs)<len(durs):raise RuntimeError('получено %d из %d сегментов'%(len(h.segs),len(durs)))
   return {'height':height,'segments':len(h.segs),'seconds':round(sum(durs),1),'bytes':h.bytes,'seeks':seeks}
  finally:browser.close()

def main():
 for sub in ('queue','done','parts'):(ROOT/sub).mkdir(parents=True,exist_ok=True)
 idle=0
 while idle<2:
  jobs=sorted((ROOT/'queue').glob('*.json'))
  if not jobs:idle+=1;time.sleep(1.5);continue
  idle=0
  for path in jobs:
   out=None
   try:
    if not ID.match(path.stem):raise ValueError('bad id')
    job=json.loads(path.read_text());out=ROOT/'parts'/path.stem
    if job.get('out') and Path(job['out'])!=out:raise ValueError('bad out')
    result=download(job,out);result['ok']=True
   except Exception as exc:
    result={'ok':False,'error':str(exc)[:300]}
    if out is not None and out.is_dir():shutil.rmtree(out,ignore_errors=True)
   tmp=ROOT/'done'/('.'+path.name+'.tmp');tmp.write_text(json.dumps(result));os.chmod(tmp,0o640);os.replace(tmp,ROOT/'done'/path.name)
   path.unlink(missing_ok=True)
  for d in (ROOT/'parts').iterdir():
   if d.is_dir() and time.time()-d.stat().st_mtime>86400:shutil.rmtree(d,ignore_errors=True)
 for path in (ROOT/'done').glob('*.json'):
  if time.time()-path.stat().st_mtime>3600:path.unlink(missing_ok=True)

if __name__=='__main__':main()
