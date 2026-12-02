"""Optional online-cinema fallback (HDrezka) used only after torrents found nothing.

Credentials are stored by the web role, read by the worker, never rendered.
Streams are resolved on demand (links are short lived) and downloaded by ffmpeg.
"""
import json,logging,os,re,stat,secrets,subprocess,time,urllib.parse
import requests
import runtime as rt

NAME='online-sources.json'
UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
KINOGO_UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
PROVIDERS={'hdrezka':{'title':'HDrezka','base':'https://hdrezka.sb'},'kinogo':{'title':'Kinogo','base':'https://kinogomy.net'}}
MIN_HEIGHT=720
BROWSER_PYTHON='/opt/dubs-browser-venv/bin/python'

def defaults():return {'enabled':False,'providers':{k:{'enabled':False,'login':'','password':'','proxy':''} for k in PROVIDERS}}

def _clean(value):
 out=defaults();out['enabled']=bool(value.get('enabled'))
 for k in PROVIDERS:
  v=(value.get('providers') or {}).get(k) or {}
  out['providers'][k]={'enabled':bool(v.get('enabled')),'login':str(v.get('login',''))[:200],'password':str(v.get('password',''))[:200],'proxy':str(v.get('proxy',''))[:200]}
 return out

def current():
 try:
  fd=os.open(rt.state_root()/NAME,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
  with os.fdopen(fd) as f:
   st=os.fstat(f.fileno())
   if not stat.S_ISREG(st.st_mode) or st.st_size>8192:raise ValueError('bad file')
   return _clean(json.load(f))
 except (OSError,ValueError):return defaults()

def public():
 c=current()
 return {'enabled':c['enabled'],'providers':{k:{'title':PROVIDERS[k]['title'],'enabled':v['enabled'],'login':v['login'],'hasPassword':bool(v['password'])} for k,v in c['providers'].items()}}

def save(update):
 """update: {'enabled':bool,'providers':{name:{'enabled','login','password'?}}}; empty password keeps the stored one."""
 old=current();new=_clean(update)
 for k in PROVIDERS:
  if not ((update.get('providers') or {}).get(k) or {}).get('password'):new['providers'][k]['password']=old['providers'][k]['password']
  # proxy is operator-configured on the host, never taken from the browser
  new['providers'][k]['proxy']=old['providers'][k]['proxy']
 path=rt.state_root()/NAME;tmp=path.with_name('.'+NAME+'.'+secrets.token_hex(8))
 fd=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o640)
 try:
  with os.fdopen(fd,'w') as f:os.fchmod(f.fileno(),0o640);json.dump(new,f);f.flush();os.fsync(f.fileno())
  os.replace(tmp,path)
 finally:tmp.unlink(missing_ok=True)
 return public()

def active():
 c=current();return c['enabled'] and any(v['enabled'] and v['login'] and v['password'] for v in c['providers'].values())

class Rezka:
 name='hdrezka'
 def __init__(self,cfg):
  self.base=PROVIDERS['hdrezka']['base'];self.cfg=cfg;self.s=requests.Session();self.s.headers['User-Agent']=UA
  if cfg.get('proxy'):self.s.proxies={'http':cfg['proxy'],'https':cfg['proxy']}
  self.logged=False
 def login(self):
  r=self.s.post(self.base+'/ajax/login/',data={'login_name':self.cfg['login'],'login_password':self.cfg['password'],'login_not_save':'0'},timeout=25)
  ok=r.ok and r.json().get('success') is True and 'dle_user_id' in self.s.cookies.get_dict()
  if not ok:raise PermissionError('HDrezka: вход не выполнен — проверьте логин и пароль')
  self.logged=True
 def ajax(self,data):
  r=self.s.post(self.base+'/ajax/get_cdn_series/?t=%d'%(time.time()*1000),data=data,headers={'X-Requested-With':'XMLHttpRequest','Referer':self.base+'/'},timeout=25)
  return r.json() if r.ok else {}
 def search(self,titles,year):
  seen={};
  for q in titles:
   try:h=self.s.get(self.base+'/search/',params={'do':'search','subaction':'search','q':q},timeout=25).text
   except requests.RequestException:continue
   for m in re.finditer(r'b-content__inline_item-link">\s*<a href="([^"]+)">([^<]*)</a>\s*<div>([^<]*)</div>',h):
    url,name,info=m.groups()
    if '/series/' not in url and '/cartoons/' not in url and '/animation/' not in url:continue
    seen.setdefault(url,(name,info))
  def norm(x):return re.sub(r'[^0-9a-zа-яё]+','',x.lower().replace('ё','е'))
  want={norm(t) for t in titles if t}
  best=[]
  for url,(name,info) in seen.items():
   names={norm(p) for p in re.split(r'\s*/\s*',name)}
   if not names&want:continue
   y=re.match(r'(\d{4})',info);yy=int(y.group(1)) if y else 0
   if year and yy and abs(yy-year)>1:continue
   best.append((0 if year and yy==year else 1,url))
  best.sort();return [u for _,u in best[:3]]
 def translators(self,url):
  h=self.s.get(url,timeout=25).text
  mid=re.search(r'initCDNSeriesEvents\((\d+)',h)
  if not mid:return None,[]
  items=re.findall(r'data-translator_id="(\d+)"[^>]*>([^<]*)',h)
  seen=[];
  for tid,name in items:
   if tid not in [x[0] for x in seen]:seen.append((tid,name.strip()))
  if not seen:
   t=re.search(r'initCDNSeriesEvents\(\d+,\s*(\d+)',h)
   if t:seen=[(t.group(1),'')]
  return mid.group(1),seen
 def streams(self,mid,tid,season,episode):
  j=self.ajax({'id':mid,'translator_id':tid,'season':season,'episode':episode,'favs':'','action':'get_stream'})
  if not j.get('success') or not j.get('url'):return []
  out=[]
  for part in re.split(r',(?=\[)',j['url']):
   m=re.match(r'\[(.*?)\](.*)$',part,re.S)
   if not m:continue
   label=re.sub(r'<[^>]+>','',m.group(1)).strip();h=re.search(r'(\d{3,4})p',label)
   if not h and re.search(r'4K|UHD',label,re.I):h=re.match(r'(2160)',  '2160')
   if not h:continue
   urls=[u.strip() for u in m.group(2).split(' or ') if u.strip().startswith('http')]
   urls.sort(key=lambda u:0 if u.endswith('.m3u8') else 1)
   if urls:out.append({'height':int(h.group(1)),'label':label,'urls':urls,'premium':'Ultra' in label})
  return out

class Kinogo:
 name='kinogo'
 def __init__(self,cfg):
  self.base=PROVIDERS['kinogo']['base'];self.cfg=cfg;self.s=requests.Session();self.s.headers['User-Agent']=KINOGO_UA
  if cfg.get('proxy'):self.s.proxies={'http':cfg['proxy'],'https':cfg['proxy']}
 def login(self):
  self.s.post(self.base+'/',data={'login_name':self.cfg['login'],'login_password':self.cfg['password'],'login':'submit'},timeout=30)
  if 'dle_user_id' not in self.s.cookies.get_dict():raise PermissionError('Kinogo: вход не выполнен — проверьте логин и пароль')
  self.hash=re.findall(r"dle_login_hash\s*=\s*'([^']+)'",self.s.get(self.base+'/',timeout=30).text)
 def search(self,titles,year):
  def norm(x):return re.sub(r'[^0-9a-zа-яё]+','',x.lower().replace('ё','е'))
  want={norm(t) for t in titles if t};urls={}
  for q in titles:
   try:
    j=self.s.post(self.base+'/engine/lazydev/dle_search/ajax.php',data={'story':q,'dle_hash':self.hash[0] if self.hash else '','thisUrl':'/'},headers={'X-Requested-With':'XMLHttpRequest'},timeout=30).json()
   except (requests.RequestException,ValueError):continue
   for m in re.finditer(r'href="(https://[^"]+\.html)"[^>]*>\s*(?:<[^>]+>\s*)*([^<]{2,120})',j.get('content','')):urls.setdefault(m.group(1),m.group(2).strip())
  out=[]
  for url,name in list(urls.items())[:12]:
   if '/films/' in url:continue
   try:page=self.s.get(url,timeout=30).text
   except requests.RequestException:continue
   title=re.search(r'<title>(.*?)</title>',page);title=title.group(1) if title else name
   base=re.sub(r'\s*\(\d{4}\).*$','',title);base=re.sub(r'\s*(смотреть|\d+ сезон).*$','',base,flags=re.I)
   y=re.search(r'\((\d{4})\)',title);yy=int(y.group(1)) if y else 0
   if norm(base) not in want and norm(name) not in want:continue
   if year and yy and abs(yy-year)>1:continue
   out.append(page)
  return out
 def streams(self,page,season,episode):
  m=re.search(r'data-src="(https://[^"]+)"\s+data-tab="0"',page)
  if not m:return []
  h=self.s.get(m.group(1),headers={'Referer':self.base+'/'},timeout=30).text
  i=h.find('seasons: [')
  if i<0:return []
  data,_=json.JSONDecoder().raw_decode(h[i+9:].lstrip())
  ep=next((e for s in data if s.get('season')==season for e in s.get('episodes',[]) if str(e.get('episode'))==str(episode)),None)
  if not ep or not ep.get('hls'):return []
  master=self.s.get(ep['hls'],headers={'User-Agent':UA,'Referer':'https://api.ortified.ws/'},timeout=30).text
  variants=[];audio={}
  for line in master.splitlines():
   if line.startswith('#EXT-X-MEDIA') and 'TYPE=AUDIO' in line:
    g=re.search(r'GROUP-ID="([^"]+)"',line);u=re.search(r'URI="([^"]+)"',line);n=re.search(r'NAME="([^"]*)"',line)
    if g and u:audio.setdefault(g.group(1),[]).append((n.group(1) if n else '',u.group(1)))
  lines=master.splitlines()
  for k,line in enumerate(lines):
   if line.startswith('#EXT-X-STREAM-INF'):
    r=re.search(r'RESOLUTION=(\d+)x(\d+)',line);g=re.search(r'AUDIO="([^"]+)"',line)
    if r and k+1<len(lines):variants.append((int(r.group(1)),int(r.group(2)),lines[k+1].strip(),g.group(1) if g else ''))
  if not variants:return []
  w,hh,vurl,grp=max(variants,key=lambda v:v[0])
  height=2160 if w>=3200 else 1080 if w>=1800 else 720 if w>=1200 else 480 if w>=800 else 360
  names=(ep.get('audio') or {}).get('names') or []
  tracks=audio.get(grp) or next(iter(audio.values()),[])
  tracks=[(names[i] if i<len(names) and len(names)==len(tracks) else n,u) for i,(n,u) in enumerate(tracks)]
  return [{'height':height,'label':str(height)+'p','urls':[ep['hls']],'video':vurl,'audio':tracks,'names':names or [n for n,_ in tracks],'premium':False}]


def _streams4k(self,page,season,episode):
  """Episode/voice list of the 4K tab from the player page itself (plain HTTP, no browser).

  Links are resolved later by the short-lived browser unit, because the player signs that request."""
  m=re.search(r'data-src="(https://[^"]+)"\s+data-tab="3"',page);c=re.search(r'rel="canonical"\s+href="(https://[^"]+)"',page)
  if not m or not c:return []
  h=self.s.get(m.group(1),headers={'Referer':c.group(1)},timeout=30).text
  f=re.search(r"const fileList = JSON.parse\('(.*?)'\);",h,re.S)
  if not f:return []
  try:data=json.loads(f.group(1).replace('\\/','/'))
  except ValueError:return []
  if data.get('type')!='serial':return []
  out=[]
  for e in ((data.get('all') or {}).get(str(season)) or {}).get(str(episode),{}).values():
   if e.get('id') and e.get('id_translation') and e.get('translation') and not e.get('directors_cut'):
    out.append({'tid':int(e['id_translation']),'name':str(e['translation']),'mid':int(e['id']),'uhd':bool(e.get('uhd')),'player':m.group(1),'host':c.group(1),'season':int(season),'episode':int(episode)})
  return out
Kinogo.streams4k=_streams4k

def browser_ready():
 if os.environ.get('DUBS_KINOGO_4K')!='1':return False  # experimental, opt-in
 return os.path.exists(os.environ.get('DUBS_BROWSER_PYTHON',BROWSER_PYTHON)) and os.path.exists(os.environ.get('DUBS_CHROME','/usr/bin/chromium'))

def voice_choice(m,sid,name):
 """Return rank (lower is better) of an online translator name, or None if unacceptable."""
 import studio_order
 prefs=m.load('preferences.json',{}).get(str(sid),{})
 low=name.lower()
 if re.search(r'украин|ukrain|ua\b',low):return None
 if prefs.get('studio')=='Оригинал':
  return 0 if re.search(r'оригинал|original|субтит|subtitl',low) else None
 order=studio_order.indices(m.STUDIOS);selected=rt.resolve_studio(m.STUDIOS,prefs.get('studio'))
 if selected is not None:order.remove(selected);order.insert(0,selected)
 other=next(i for i,s in enumerate(m.STUDIOS) if s['name']==studio_order.CATCHALL)
 if re.search(r'оригинал|original|субтит',low):
  # A per-series choice of subtitle-only original is explicit authorization.
  # The generic default still excludes untranslated originals.
  if selected is not None and m.STUDIOS[selected]['name']=='Оригинал (субтитры)' and re.search(m.STUDIOS[selected]['pattern'],name,re.I):return 0
  return None
 hits=[i for i in order if i!=other and (re.search(m.STUDIOS[i]['pattern'],name,re.I) or m.STUDIOS[i]['name'].lower() in low)]
 if not hits:hits=[other]
 if prefs.get('mode')=='strict' and selected is not None and selected not in hits:return None
 return min(order.index(i) for i in hits)

def find(m,series,e):
 """Candidates sorted best-first: higher resolution first, then voice priority."""
 c=current()
 if not c['enabled']:return [],[]
 titles=[];
 for t in (series.get('title'),e.get('seriesTitle'),series.get('originalTitle')):
  if t and t not in titles:titles.append(t)
 for a in series.get('alternateTitles') or []:
  if a.get('title') and a['title'] not in titles and len(titles)<5:titles.append(a['title'])
 year=int(series.get('year') or 0);notes=[];found=[]
 cfg=c['providers']['hdrezka']
 if cfg['enabled'] and cfg['login'] and cfg['password']:
  try:
   p=Rezka(cfg);p.login()
   for url in p.search(titles,year):
    mid,trs=p.translators(url)
    if not mid:continue
    for tid,name in trs:
     rank=voice_choice(m,e['seriesId'],name)
     if rank is None:continue
     for st in p.streams(mid,tid,e['season'],e['number']):
      if st['height']<MIN_HEIGHT:continue
      found.append({'provider':'hdrezka','voice':name,'voiceRank':rank,'height':st['height'],'label':st['label'],'urls':st['urls'],'page':url,'premium':st['premium']})
    if found:break
  except PermissionError as exc:notes.append(str(exc))
  except (requests.RequestException,ValueError):notes.append('HDrezka недоступен')

 kcfg=c['providers']['kinogo']
 if kcfg['enabled'] and kcfg['login'] and kcfg['password']:
  try:
   p=Kinogo(kcfg);p.login()
   for page in p.search(titles,year):
    for st in p.streams(page,e['season'],e['number']):
     if st['height']<MIN_HEIGHT:continue
     ranked=[(voice_choice(m,e['seriesId'],name),name,url) for name,url in st['audio']]
     ranked=sorted((r,n,u) for r,n,u in ranked if r is not None)
     if not ranked:continue
     rank,voice,_=ranked[0]
     audio=[(name,url) for _,name,url in ranked]
     found.append({'provider':'kinogo','voice':voice,'voiceRank':rank,'height':st['height'],'label':st['label'],'urls':st['urls'],'video':st['video'],'audio':audio,'proxy':kcfg['proxy'],'page':'','premium':False})
    if browser_ready():
     try:
      for st in p.streams4k(page,e['season'],e['number']):
       rank=voice_choice(m,e['seriesId'],st['name'])
       if rank is None:continue
       height=2160 if st['uhd'] else 1080
       found.append({'provider':'kinogo','voice':st['name'],'voiceRank':rank,'height':height,'label':str(height)+'p','proxy':kcfg['proxy'],'urls':[],'player':{k:st[k] for k in ('player','host','season','episode','mid','tid')},'page':'','premium':False})
     except (requests.RequestException,ValueError):notes.append('Kinogo 4K: список серий недоступен')
    if found and found[-1]['provider']=='kinogo':break
  except PermissionError as exc:notes.append(str(exc))
  except (requests.RequestException,ValueError):notes.append('Kinogo недоступен')
 found.sort(key=lambda x:(-x['height'],x['voiceRank'],x['premium']))
 return found,notes

def _opts(hdr,proxy):
 o=['-rw_timeout','20000000','-reconnect','1','-reconnect_streamed','1','-reconnect_delay_max','4','-user_agent',hdr.get('user-agent',UA),'-headers',''.join(k+': '+v+'\r\n' for k,v in hdr.items() if k!='user-agent')]
 return o+(['-http_proxy',proxy] if proxy else [])

def _duration(path_or_url,hdr=None,proxy=None):
 """Seconds from ffprobe, or 0 when unreachable. Remote probes cost one playlist request."""
 cmd=['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0']
 if hdr is not None:cmd+=_opts(hdr,proxy)
 try:
  out=subprocess.run(cmd+[path_or_url],capture_output=True,timeout=60,text=True).stdout.strip().splitlines()
  return float(out[0]) if out else 0.0
 except (subprocess.SubprocessError,ValueError):return 0.0

def download(cand,dest,progress=None,limit=6*3600):
 """ffmpeg stream copy into dest (.mkv).

 For every mirror it tries the direct route first, then the provider proxy (some links are
 geo-blocked), probes the playlist duration up front and rejects results shorter than the playlist
 so a half-served mirror is never imported as a finished episode."""
 hdr=cand.get('headers') or {'Referer':'https://api.ortified.ws/' if cand['provider']=='kinogo' else PROVIDERS[cand['provider']]['base']+'/'}
 routes=[None]+([cand['proxy']] if cand.get('proxy') else [])
 last='нет доступных зеркал'
 for url in cand['urls']:
  srcs=[cand['video']]+[u for _,u in cand['audio']] if cand.get('video') else [url]
  for proxy in routes:
   expected=_duration(srcs[0],hdr,proxy)
   if expected<60:last='поток недоступен через '+('прокси' if proxy else 'прямой маршрут');continue
   tmp=dest+'.part.mkv';cmd=['ffmpeg','-nostdin','-hide_banner','-loglevel','error']
   for u in srcs:cmd+=_opts(hdr,proxy)+['-i',u]
   if cand.get('video'):
    cmd+=['-map','0:v:0']
    for k,(name,_) in enumerate(cand['audio']):cmd+=['-map','%d:a:0'%(k+1),'-metadata:s:a:%d'%k,'title='+name[:60]]
   else:cmd+=['-map','0:v:0','-map','0:a']
   cmd+=['-c','copy',tmp]
   try:
    subprocess.run(cmd,check=True,timeout=limit,capture_output=True)
    got=_duration(tmp)
    if os.path.getsize(tmp)<20*1024*1024 or got<expected*0.97:
     last='получено %d из %d мин'%(got//60,expected//60);logging.warning('online download incomplete host=%s got=%.0f expected=%.0f',urllib.parse.urlsplit(url).netloc,got,expected);continue
    os.replace(tmp,dest);return dest
   except subprocess.CalledProcessError as exc:
    logging.warning('ffmpeg rc=%s host=%s stderr=%s',exc.returncode,urllib.parse.urlsplit(url).netloc,(exc.stderr or b'')[-200:])
    last=((exc.stderr or b'').decode('utf-8','replace').strip().splitlines() or [str(exc.returncode)])[-1]
   except Exception as exc:last=str(exc)
   finally:
    if os.path.exists(tmp):os.unlink(tmp)
 raise RuntimeError('ffmpeg: '+str(last)[:200])


def check_login():
 """Human readable result of live login tests; never raises."""
 out=[]
 for key,cls in (('hdrezka',Rezka),('kinogo',Kinogo)):
  cfg=current()['providers'][key]
  if not cfg['enabled'] or not cfg['login'] or not cfg['password']:continue
  try:cls(cfg).login();out.append(PROVIDERS[key]['title']+': вход выполнен.')
  except PermissionError as exc:out.append(str(exc)+'.')
  except Exception:out.append(PROVIDERS[key]['title']+': проверка входа сейчас недоступна; повторится при поиске.')
 return ' '.join(out)

def fetch(cand,dest,cancelled=None,limit=6*3600):
 """Queue the transfer for the sandboxed fetcher unit and wait for its result."""
 root=rt.worker_root()/'fetch';(root/'queue').mkdir(parents=True,exist_ok=True);(root/'done').mkdir(exist_ok=True)
 jid=secrets.token_hex(16);tmp=root/'queue'/('.'+jid+'.tmp')
 tmp.write_text(json.dumps({k:cand[k] for k in ('provider','urls','video','audio','player','proxy','height','voice') if k in cand}|{'dest':dest}));os.chmod(tmp,0o640);os.replace(tmp,root/'queue'/(jid+'.json'))
 done=root/'done'/(jid+'.json');end=time.time()+limit
 while time.time()<end:
  if done.exists():
   result=json.loads(done.read_text());done.unlink(missing_ok=True)
   if result.get('ok'):return dest
   raise RuntimeError(result.get('error') or 'fetcher failed')
  if cancelled:
   try:cancelled()
   except Exception:
    (root/'queue'/(jid+'.json')).unlink(missing_ok=True);raise
  time.sleep(3)
 raise RuntimeError('таймаут загрузки')
