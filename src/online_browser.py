"""One-shot headless Chrome step: obtain Kinogo 4K stream links, then exit.

Runs in its own short-lived unit (series-control-browser), started by a path unit only
when a job file appears. It sees no credentials: jobs carry only public page URLs.
Python here is the venv interpreter with Playwright; no project imports.
"""
import json,os,re,sys,time
from pathlib import Path

ROOT=Path(os.environ.get('SERIES_CONTROL_WORKER_ROOT','/var/lib/series-control-worker'))/'browser'
CHROME=os.environ.get('DUBS_CHROME','/usr/bin/chromium')
UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
HTTPS=re.compile(r'^https://[A-Za-z0-9.-]+/[^\s"<>\\]{0,3000}$')
SKIP={'host','cookie','connection','content-length','accept-encoding','range','if-range'}

def resolve(job):
 """Direct route first, then the configured proxy."""
 if 'use_proxy' in job:
  proxy=job.get('proxy') if job['use_proxy'] else None
  if job['use_proxy'] and not proxy:raise ValueError('proxy is not configured')
  result=_resolve(job,proxy);result['use_proxy']=bool(proxy);return result
 last=None
 for proxy in (None,job.get('proxy') or None):
  if proxy is None and last is not None:continue
  try:
   result=_resolve(job,proxy);result['use_proxy']=bool(proxy);return result
  except Exception as exc:last=exc
 raise last

def _resolve(job,proxy):
 from playwright.sync_api import sync_playwright
 for k in ('player','host'):
  if not HTTPS.match(job.get(k,'')):raise ValueError('bad '+k)
 mid=str(int(job['mid']));season=str(int(job['season']));episode=str(int(job['episode']));tid=str(int(job['tid']))
 got={};seen=[];by_url={}
 with sync_playwright() as p:
  args=['--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--mute-audio','--no-first-run','--disable-extensions','--autoplay-policy=no-user-gesture-required']
  opts={'executable_path':CHROME,'args':args}
  if proxy:opts['proxy']={'server':proxy}
  browser=p.chromium.launch(**opts)
  try:
   ctx=browser.new_context(user_agent=UA,locale='ru-RU');pg=ctx.new_page();pg.set_default_timeout(8000)
   host=job['host'];player=job['player']
   pg.route(host,lambda r:r.fulfill(status=200,content_type='text/html',body='<html><body><iframe src="'+player+'" width="900" height="500" allow="autoplay; fullscreen"></iframe></body></html>'))
   pg.route('**/*',lambda r:r.abort() if r.request.resource_type in ('image','font','media') else r.fallback())
   def on_response(r):
    m=re.search(r'/bnsi/movies/(\d+)$',r.url.split('?')[0])
    if m:
     try:seen.append((m.group(1),r.text()))
     except Exception:pass
   def on_request(r):
    if r.url.split('?')[0].endswith('/master.m3u8'):
     h={k:v for k,v in r.headers.items() if k not in SKIP}
     if 'authorizations' in h:by_url[r.url.split('?')[0]]=h
   pg.on('response',on_response);pg.on('request',on_request)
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
   def done():
    c=[t for i,t in seen if i==mid]
    return json.loads(c[-1]) if c else None
   if frame and not done():
    pick('seasonType',season);pick('episodeType',episode);pick('translationType','t'+tid)
    end=time.time()+20
    while time.time()<end and not done():pg.wait_for_timeout(300)
   data=done()
   if not data:raise RuntimeError('player did not return links for the episode')
   def build(d):
    q={}
    for src in d.get('hlsSource') or []:
     for h,u in (src.get('quality') or {}).items():
      urls=[x.strip() for x in str(u).split(' or ') if HTTPS.match(x.strip())]
      if str(h).isdigit() and urls:q.setdefault(int(h),urls)
    return q
   def match(q):
    wanted={u.split('?')[0] for urls in q.values() for u in urls}
    return next((by_url[u] for u in by_url if u in wanted),None)
   # The stream header is constant for a real browser fingerprint; wait for the player's own first
   # master playlist request to read it. Playback is NOT started: the links stay unused.
   quality=build(done());headers=None
   end=time.time()+10
   while not headers and time.time()<end:
    headers=next(iter(by_url.values()),None)
    if not headers:pg.wait_for_timeout(300)
   if not quality:raise RuntimeError('no stream qualities')
   if not headers:raise RuntimeError('player did not request the stream')
   return {'ok':True,'quality':{str(k):v for k,v in quality.items()},'headers':headers}
  finally:
   browser.close()

def main():
 for sub in ('queue','done'):(ROOT/sub).mkdir(parents=True,exist_ok=True)
 idle=0
 while idle<2:
  jobs=sorted((ROOT/'queue').glob('*.json'))
  if not jobs:idle+=1;time.sleep(1.5);continue
  idle=0
  for path in jobs:
   try:
    if not re.fullmatch(r'[0-9a-f]{32}',path.stem):raise ValueError('bad id')
    result=resolve(json.loads(path.read_text()))
   except Exception as exc:result={'ok':False,'error':str(exc)[:300]}
   tmp=ROOT/'done'/('.'+path.name+'.tmp');tmp.write_text(json.dumps(result));os.chmod(tmp,0o640);os.replace(tmp,ROOT/'done'/path.name)
   path.unlink(missing_ok=True)
 for path in (ROOT/'done').glob('*.json'):
  if time.time()-path.stat().st_mtime>3600:path.unlink(missing_ok=True)

if __name__=='__main__':main()

