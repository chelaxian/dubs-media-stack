"""MyShows episode views and bounded, owner-only episode operations."""
import base64,concurrent.futures,datetime,hashlib,ipaddress,json,logging,os,re,secrets,subprocess,tempfile,threading,time,urllib.parse,xml.etree.ElementTree as ET
from pathlib import Path
import requests
import sys
import jellyfin_links
import studio_order
import duplicate_guard
import runtime as rt
import upgrades
import schedule_settings
import recovery_settings
import notifications
import tracker_merge
import release_details
import online_sources
POOL=concurrent.futures.ThreadPoolExecutor(max_workers=2);SYNC_LOCK=threading.Lock();DOWNLOAD_LOCK=threading.Lock();CACHE_LOCK=threading.RLock()
INDEXER_SLOTS=threading.BoundedSemaphore(8)
STALL_OBSERVATIONS={}
VIDEO={'.mkv','.mp4','.avi','.m4v','.ts','.mov','.webm'};AUX={'.srt','.ass','.ssa','.sub','.vtt','.mka','.ac3','.aac'}
class UserError(Exception):pass
ONLINE_POOL=concurrent.futures.ThreadPoolExecutor(max_workers=2);ONLINE_ACTIVE={}

def atomic(path,data,mode=0o640):
 # Worker state is deliberately shared with the read-only web role. Keep
 # every JSON snapshot group-readable so a private-mode caller cannot make
 # the panel return a generic service-unavailable response after a restart.
 try:
  if path.is_relative_to(rt.worker_root()):mode=max(mode,0o640)
 except (OSError,TypeError,ValueError):pass
 tmp=path.parent/('.'+path.name+'.'+secrets.token_hex(8));fd=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,mode);os.fchmod(fd,mode)
 with os.fdopen(fd,'w') as f:json.dump(data,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
 os.replace(tmp,path)
def read(path,default):
 try:
  fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
  with os.fdopen(fd) as f:
   if os.fstat(f.fileno()).st_size>12*1024*1024:raise UserError('Слишком большой ответ')
   return json.load(f)
 except FileNotFoundError:return default

def v3(m,method,params):
 token=m.load('myshows-auth.json',{}).get('token')
 if not token:raise UserError('Подключите аккаунт MyShows в настройках')
 allowed={'lists.EpisodesUnwatched','entity.Calendar','manage.CheckEpisode','shows.Episode'}
 if method not in allowed:raise ValueError('RPC method rejected')
 headers='Content-Type: application/json\nAuthorization2: Bearer '+token+'\nAccept-Language: ru\n'
 cmd=['curl','--fail','-sS','--max-time','35']
 if m.CFG['proxy']:cmd+=['--socks5-hostname',m.CFG['proxy']]
 r=subprocess.run(cmd+['-H','@-','--data',json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params}),'https://myshows.me/v3/rpc/'],input=headers,text=True,capture_output=True,timeout=40)
 if r.returncode:raise UserError('MyShows временно недоступен. Попробуйте ещё раз')
 try:j=json.loads(r.stdout)
 except ValueError:raise UserError('MyShows вернул неожиданный ответ')
 if j.get('error'):raise UserError('MyShows не выполнил запрос; проверьте подключение аккаунта')
 return j.get('result')
def utcdate(raw):
 try:return datetime.datetime.fromisoformat(raw.replace('Z','+00:00')).timestamp()
 except (ValueError,AttributeError,TypeError):return None

def refresh_cached_library(m):
 """Refresh file facts independently while retaining the last MyShows episode list."""
 old=read(m.WORKER_STATE/'myshows-episodes.json',{})
 if not old.get('episodes'):return
 started=time.time();library=jellyfin_links.get_library(m)
 series={x['series']['id']:x['series']['tvdbId'] for x in m.watching()}
 def update(item):
  tvdb=series.get(item.get('seriesId'))
  if tvdb is None:return
  entry=library.get(f"{tvdb}:{item.get('season')}:{item.get('number')}")
  if entry is not None:
   item['jellyfinUrl']=entry.get('jellyfinUrl');item['localMedia']=entry.get('localMedia')
   if entry.get('jellyfinUrl'):item['hasFile']=True
 for item in old['episodes'].values():update(item)
 for group in old.get('released',[])+old.get('upcoming',[]):
  for item in group.get('episodes',[]):update(item)
 old['metadataUpdated']=started
 old['error']='Не удалось обновить MyShows. Показаны последние полученные данные'
 atomic(m.WORKER_STATE/'myshows-episodes.json',old)

def refresh(m,wait=False):
 if not SYNC_LOCK.acquire(blocking=wait):return
 try:
  # Re-verify token owner before using authenticated endpoints.
  m.verify_token(m.load('myshows-auth.json',{}).get('token'))
  watching={x['myshowsId']:x for x in m.watching()}
  # get_library (when the media module provides it) is the single
  # whole-library fetch and already carries the exact episode URLs, so
  # get_links must not run a second full scan. The old flat links cache is
  # still maintained for the players flow; a failed lookup degrades to the
  # last cached snapshot and never blocks the refresh.
  metadata_started=time.time();jf_links={};library={}
  if hasattr(jellyfin_links,'get_library'):
   try:
    for key,entry in (jellyfin_links.get_library(m) or {}).items():
     if not isinstance(entry,dict):continue
     if entry.get('jellyfinUrl'):jf_links[key]=entry['jellyfinUrl']
     library[key]=entry.get('localMedia')
   except Exception as exc:logging.warning('Jellyfin library metadata: %s',type(exc).__name__)
  else:
   try:jf_links=jellyfin_links.get_links(m)
   except Exception as exc:logging.warning('Jellyfin link lookup: %s',type(exc).__name__)
  if not jf_links:jf_links=read(m.WORKER_STATE/'jellyfin-links.json',{})
  if jf_links:atomic(m.WORKER_STATE/'jellyfin-links.json',jf_links)
  unwatched=v3(m,'lists.EpisodesUnwatched',{}) or []
  today=datetime.date.today();month=today.replace(day=1);days=[]
  for offset in range(6):
   next_month=(month.replace(day=28)+datetime.timedelta(days=4)).replace(day=1)
   received=v3(m,'entity.Calendar',{'startDate':month.isoformat(),'endDate':(next_month-datetime.timedelta(days=1)).isoformat()}) or {}
   days.extend(received.get('days',[]));month=next_month
  calendar={'days':days}
  sonarr={};released=[];upcoming=[];byid={}
  def convert(group,view,day=None):
   show=group.get('show',{});entry=watching.get(show.get('id'))
   if not entry:return
   sid=entry['series']['id']
   if sid not in sonarr:
    records=m.api('episode?seriesId='+str(sid));lookup={}
    for e in records:lookup.setdefault((e['seasonNumber'],e['episodeNumber']),[]).append(e)
    sonarr[sid]=lookup
   eps=[]
   for e in group.get('episodes',[]):
    if not isinstance(e.get('id'),int):continue
    season=e.get('seasonNumber');number=e.get('episodeNumber');matches=sonarr[sid].get((season,number),[]);matched=matches[0] if len(matches)==1 else None
    stamp=utcdate(e.get('airDate'));future=stamp is not None and stamp>time.time()
    if view=='upcoming' and not future:continue
    jf_url=jf_links.get(str(entry['series']['tvdbId'])+':'+str(season)+':'+str(number))
    item={'jellyfinUrl':jf_url,'localMedia':library.get(str(entry['series']['tvdbId'])+':'+str(season)+':'+str(number)),'id':e['id'],'showId':show['id'],'seriesId':sid,'seriesTitle':entry['title'],'title':e.get('title') or 'Без названия','season':season,'number':number,'airDate':e.get('airDate'),'calendarDate':day or (e.get('airDate') or '')[:10],'rating':e.get('rating'),'comments':e.get('commentsCount'),'runtime':e.get('runtime'),'future':future,'sonarrId':matched['id'] if matched else None,'hasFile':bool(jf_url or matched and matched.get('hasFile'))}
    if view=='released' and future:continue
    eps.append(item);byid[str(e['id'])]=item
   if eps:
    eps.sort(key=lambda x:(x.get('season') or 0,x.get('number') or 0));result={'id':show['id'],'seriesId':sid,'title':entry['title'],'status':show.get('status'),'episodes':eps};(released if view=='released' else upcoming).append(result)
  for group in unwatched:convert(group,'released')
  # MyShows occasionally omits aired, unwatched episodes from its list.
  # Recover only explicit scheduled orders and confirm watched state directly.
  pending=read(m.WORKER_STATE/'scheduled-downloads.json',{})
  watched_by_show={}
  for eid,order in pending.items():
   saved=order.get('episode',{});show_id=saved.get('showId')
   if str(eid) in byid or show_id not in watching:continue
   try:
    if show_id not in watched_by_show:
     token=m.load('myshows-auth.json',{}).get('token')
     records=m.myrpc('profile.Episodes',{'showId':int(show_id)},token)
     if not isinstance(records,list):raise ValueError('Invalid watched list')
     watched_by_show[show_id]={str(x['id']) for x in records}
    if str(eid) in watched_by_show[show_id]:continue
    item=v3(m,'shows.Episode',{'id':int(eid)})
    if not isinstance(item,dict) or item.get('showId')!=show_id or str(item.get('id'))!=str(eid):continue
    stamp=utcdate(item.get('airDate'))
    if stamp is None or stamp>time.time():continue
    existing=next((group for group in released if group['id']==show_id),None)
    before=len(released)
    convert({'show':{'id':show_id},'episodes':[item]},'released')
    if existing is not None and len(released)>before:
     existing['episodes'].extend(released.pop()['episodes'])
     existing['episodes'].sort(key=lambda x:(x.get('season') or 0,x.get('number') or 0))
   except Exception:
    logging.warning('Could not verify missing scheduled MyShows episode')
  for day in calendar.get('days',[]):
   for group in day.get('shows',[]):convert(group,'upcoming',day.get('date'))
  result={'updated':time.time(),'metadataUpdated':metadata_started,'released':released,'upcoming':upcoming,'episodes':byid,'source':'MyShows lists.EpisodesUnwatched / entity.Calendar','error':None}
  atomic(m.WORKER_STATE/'myshows-episodes.json',result)
  # Journal newly aired episodes only after the snapshot itself succeeded;
  # the pass owns the per-show baseline (first sync stays silent) and never
  # raises into the media refresh.
  notifications.new_episode_pass(m,[x for group in released+upcoming for x in group['episodes']])
  return True
 except Exception as exc:
  logging.warning('Episode snapshot failed: %s',type(exc).__name__)
  try:refresh_cached_library(m)
  except Exception as library_exc:logging.warning('Cached library refresh failed: %s',type(library_exc).__name__)
  old=read(m.WORKER_STATE/'myshows-episodes.json',{});old['error']='Не удалось обновить MyShows. Показаны последние полученные данные';atomic(m.WORKER_STATE/'myshows-episodes.json',old);return False
 finally:SYNC_LOCK.release()

def snapshot(m):
 data=read(m.WORKER_STATE/'myshows-episodes.json',{'released':[],'upcoming':[],'updated':None,'error':'Загружаем данные MyShows…'})
 data.pop('episodes',None)
 scheduled=read(m.WORKER_STATE/'scheduled-public.json',{})
 data['scheduled']=scheduled
 actions={}
 for path in (m.STATE/'requests').glob('*.json'):
  req=read(path,{})
  if req.get('op')!='download':continue
  eid=str(req.get('episode'));old=actions.get(eid,{})
  if req.get('created',0)<old.get('created',0):continue
  status=result(m,path.stem)
  actions[eid]={'job':path.stem,'created':req.get('created',0),**status}
 data['actions']=actions
 # Serve-time honesty: after a confirmed import/replacement the previous
 # localMedia facts are hidden until a fresh refresh re-verifies them; the
 # invalidation entries expire, so a missed refresh self-heals.
 stale=notifications.stale_local_media(data.get('metadataUpdated',0))
 if stale:
  for group in data.get('released',[])+data.get('upcoming',[]):
   for item in group.get('episodes',[]):
    if 'sonarr:%s:%s:%s'%(item.get('seriesId'),item.get('season'),item.get('number')) in stale:item['localMedia']=None
 return data

def episode(m,eid):
 data=read(m.WORKER_STATE/'myshows-episodes.json',{});e=data.get('episodes',{}).get(str(eid))
 if not e:raise UserError('Эпизод отсутствует в актуальном списке MyShows; обновите вкладку')
 if not any(x['myshowsId']==e['showId'] and x['series']['id']==e['seriesId'] for x in m.watching()):raise UserError('Сериал больше не находится в списке «смотрю»')
 e['future']=bool(utcdate(e.get('airDate')) and utcdate(e['airDate'])>time.time())
 if 'sonarr:%s:%s:%s'%(e.get('seriesId'),e.get('season'),e.get('number')) in notifications.stale_local_media(data.get('metadataUpdated',0)):e['localMedia']=None
 return e

QUICK_OPS=('refresh','watch','watch_all','watch_season','cancel')

def sweep_state(m,now=None):
 # Temp files left by interrupted writes, and job statuses nobody can still be polling.
 now=now or time.time()
 for folder in (m.WORKER_STATE,m.WORKER_STATE/'jobs',m.WORKER_STATE/'release-cache',m.WORKER_STATE/'upgrade-requests'):
  for path in folder.glob('.*'):
   try:
    if re.fullmatch(r'\..+\.[0-9a-f]{16}',path.name) and now-path.lstat().st_mtime>3600:path.unlink()
   except OSError:pass
 for path in (m.WORKER_STATE/'jobs').glob('*.json'):
  try:
   if now-path.stat().st_mtime>14*86400 and not (m.STATE/'requests'/path.name).exists():path.unlink()
  except OSError:pass

def submit(m,op,eid,selection):
 if op not in ('refresh','watch','search','download','cancel','watch_all','search_all','watch_season','search_season'):raise ValueError('Unknown operation')
 if not re.fullmatch(r'[0-9]{1,10}',eid) or int(eid)<=0 and op!='refresh':raise ValueError('Invalid episode')
 if selection and not re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{20}',selection):raise ValueError('Invalid selection')
 queue=m.STATE/'requests';files=list(queue.glob('*.json'))
 for f in files:
  if time.time()-f.stat().st_mtime>7*86400:f.unlink(missing_ok=True)
 files=list(queue.glob('*.json'))
 # Quick actions never wait behind downloads, and a bulk order does not use up the limit.
 quick=op in QUICK_OPS
 pending=[read(f,{}) for f in files if not (m.WORKER_STATE/'jobs'/f.name).exists()]
 if sum((x.get('op') in QUICK_OPS)==quick and not x.get('batch') for x in pending)>=(60 if quick else 12):raise UserError('Очередь занята; попробуйте чуть позже')
 key=secrets.token_hex(16);atomic(queue/(key+'.json'),{'op':op,'episode':int(eid),'selection':selection,'created':time.time()});return key

def released_group(m,anchor):
 if not re.fullmatch(r'[1-9][0-9]{0,9}',str(anchor)):raise ValueError('Invalid episode')
 e=episode(m,int(anchor))
 group=next((g for g in snapshot(m).get('released',[]) if g.get('seriesId')==e['seriesId']),None)
 if not group:raise UserError('Нет вышедших непросмотренных серий')
 return group

def selected_bulk_ids(m,selection,series_id):
 try:cachekey,tag=selection.split(':')
 except ValueError:raise ValueError('Invalid selection')
 if not re.fullmatch(r'[0-9a-f]{32}',cachekey) or not re.fullmatch(r'[0-9a-f]{20}',tag):raise ValueError('Invalid selection')
 cache=read(m.WORKER_STATE/'release-cache'/(cachekey+'.json'),{})
 scope=cache.get('episode',{})
 if scope.get('seriesId')!=series_id or not scope.get('bulkIds') or time.time()-cache.get('created',0)>1800:raise UserError('Результаты поиска устарели; выполните поиск снова')
 item=next((x for x in cache.get('items',[]) if x.get('tag')==tag),None)
 if not item:raise UserError('Раздача не найдена; повторите поиск')
 numbers=item['row'].get('episodeNumbers') or []
 return {eid for eid,number in scope['bulkIds'].items() if not numbers or number in numbers}

def submit_all(m,anchor,selection='',season_only=False):
 if not re.fullmatch(r'[1-9][0-9]{0,9}',anchor):raise ValueError('Invalid episode')
 e=episode(m,int(anchor))
 groups=snapshot(m).get('released',[])
 group=next((g for g in groups if g.get('seriesId')==e['seriesId']),None)
 if not group:raise UserError('Нет вышедших непросмотренных серий')
 eps=[x for x in group['episodes'] if not x.get('future') and (selection or not x.get('hasFile')) and (not season_only or x.get('season')==e.get('season'))]
 if selection:
  allowed=selected_bulk_ids(m,selection,e['seriesId']);eps=[x for x in eps if str(x['id']) in allowed]
  if not eps:raise UserError('В этой раздаче нет нужных непросмотренных серий')
 with m.LOCK:
  requests_by_episode={}
  for path in (m.STATE/'requests').glob('*.json'):
   req=read(path,{})
   if req.get('op')!='download':continue
   if result(m,path.stem).get('state') not in ('error','cancelled','done'):
    requests_by_episode[req.get('episode')]=path.stem
  jobs=[];batch=secrets.token_hex(16)
  for item in eps:
   if item['id'] in requests_by_episode:continue
   key=secrets.token_hex(16)
   atomic(m.STATE/'requests'/(key+'.json'),{'op':'download','episode':item['id'],'selection':selection,'created':time.time(),**({} if selection else {'batch':batch+'-'+str(item.get('season',0))})})
   requests_by_episode[item['id']]=key;jobs.append({'episode':item['id'],'job':key})
  if jobs:atomic(m.STATE/'requests'/(batch+'.ready'),{'count':len(jobs)})
 return {'jobs':jobs,'skipped':len(group['episodes'])-len(jobs)}

def cancel_all(m,anchor,season_only=False):
 if not re.fullmatch(r'[1-9][0-9]{0,9}',anchor):raise ValueError('Invalid episode')
 e=episode(m,int(anchor));view=snapshot(m)
 group=next((g for g in view.get('released',[]) if g['seriesId']==e['seriesId']),None)
 if not group:raise UserError('Сериал отсутствует в текущем списке')
 jobs=[]
 with m.LOCK:
  for item in group['episodes']:
   if season_only and item.get('season')!=e.get('season'):continue
   task=view.get('actions',{}).get(str(item['id']),{})
   if task.get('state') not in ('queued','running','waiting','downloading','importing','paused'):continue
   key=secrets.token_hex(16);atomic(m.STATE/'requests'/(key+'.json'),{'op':'cancel','episode':item['id'],'selection':'','created':time.time()});jobs.append({'episode':item['id'],'job':key})
 return {'jobs':jobs}

def result(m,key):
 if not re.fullmatch(r'[0-9a-f]{32}',key):raise ValueError('Bad job')
 return read(m.WORKER_STATE/'jobs'/(key+'.json'),{'state':'queued','message':'Задание в очереди'})
def report(m,key,state,message,**extra):atomic(m.WORKER_STATE/'jobs'/(key+'.json'),{'state':state,'message':message,'time':time.time(),**extra})

def indexer_api(m,path):
 cfg=rt.connection('prowlarr')
 for attempt in range(2):
  try:
   r=requests.get(cfg['base_url']+'/api/v1/'+path,headers={'X-Api-Key':cfg['key']},timeout=(5,45) if path.startswith('search?') else (5,35))
   if r.status_code in (502,503,504) and not attempt:time.sleep(1);continue
   r.raise_for_status();return r.json()
  except (requests.exceptions.ConnectionError,requests.exceptions.Timeout):
   if attempt:raise
   time.sleep(1)

def limited_indexer_search(m,path,deadline):
 remaining=max(0,deadline-time.time())
 if not INDEXER_SLOTS.acquire(timeout=remaining):raise requests.exceptions.Timeout('Search queue deadline reached')
 try:
  if time.time()>=deadline:raise requests.exceptions.Timeout('Search queue deadline reached')
  return indexer_api(m,path)
 finally:INDEXER_SLOTS.release()

def jackett_source(indexer):
 """Return a validated local Jackett route, or None for normal Prowlarr."""
 try:
  fields={x.get('name'):x.get('value') for x in indexer.get('fields',[])}
  configured=urllib.parse.urlsplit(fields.get('baseUrl') or '')
  match=re.fullmatch(r'/api/v2\.0/indexers/([a-zA-Z0-9_-]+)/results/torznab/?',configured.path)
  if not match:return None
  cfg=rt.connection('jackett');base=urllib.parse.urlsplit(cfg['base_url'])
  if base.scheme!='http' or base.hostname not in ('127.0.0.1','localhost') or base.username or base.password or base.path not in ('','/') or not cfg.get('key'):return None
  return cfg,match.group(1)
 except (OSError,ValueError,KeyError):return None

def jackett_search(m,indexer,query,route,deadline):
 cfg,slug=route;url=cfg['base_url']+'/api/v2.0/indexers/'+slug+'/results/torznab/api'
 validate_endpoint(url)
 remaining=max(0,deadline-time.time())
 if not INDEXER_SLOTS.acquire(timeout=remaining):raise requests.exceptions.Timeout('Search queue deadline reached')
 try:
  if time.time()>=deadline:raise requests.exceptions.Timeout('Search queue deadline reached')
  r=requests.get(url,params={'t':'search','q':query,'apikey':cfg['key']},timeout=(5,35),allow_redirects=False);r.raise_for_status()
  if r.status_code!=200:raise ValueError('Unexpected indexer response')
  if len(r.content)>12*1024*1024:raise ValueError('Indexer response too large')
  root=ET.fromstring(r.content)
  if root.tag=='error' or root.find('.//error') is not None:raise ValueError('Indexer error')
  rows=[]
  for item in root.findall('.//item')[:700]:
   attrs={x.get('name'):x.get('value') for x in item if x.tag.endswith('}attr')}
   enclosure=item.find('enclosure');url=(enclosure.get('url') if enclosure is not None else None) or item.findtext('link') or ''
   def number(value):
    try:return max(0,int(value))
    except (ValueError,TypeError):return 0
   seed=number(attrs.get('seeders'));peers=number(attrs.get('peers'))
   rows.append({'title':item.findtext('title') or '', 'guid':item.findtext('guid') or '', 'infoUrl':item.findtext('comments') or '', 'indexerId':indexer['id'], 'indexer':indexer.get('name','Jackett'), 'downloadUrl':url, 'size':number(item.findtext('size')), 'seeders':seed, 'leechers':max(0,peers-seed), 'publishDate':item.findtext('pubDate')})
  return rows
 finally:INDEXER_SLOTS.release()

def recheck_disabled_indexer(m):
 """Bounded Prowlarr health test; successful tests clear its cooldown."""
 cfg=rt.connection('prowlarr');base=cfg['base_url']+'/api/v1/';headers={'X-Api-Key':cfg['key']}
 statuses=indexer_api(m,'indexerstatus');path=m.WORKER_STATE/'indexer-health-rechecks.json';history=read(path,{})
 now=time.time()
 for status in statuses:
  idx=status.get('indexerId')
  if not isinstance(idx,int) or idx<1 or not status.get('disabledTill'):continue
  prior=history.get(str(idx),{})
  delay=43200 if prior.get('cooldown',0)>=43200 else recovery_settings.current()['indexer_recheck_min']*60
  if now-prior.get('last',0)<delay:continue
  # Persist before calling upstream: even a process crash cannot create a
  # rapid authentication loop on a protected tracker.
  history[str(idx)]={'last':now,'cooldown':3600,'result':'testing'};atomic(path,history,0o640)
  try:
   indexer=indexer_api(m,'indexer/'+str(idx))
   response=requests.post(base+'indexer/test',headers=headers,json=indexer,timeout=(5,60))
   if response.status_code==200:history[str(idx)]['result']='ok'
   else:
    # Avoid repeated logins if an account or challenge needs human attention.
    text=response.text[:10000].lower()
    if any(x in text for x in ('password','credentials','unauthorized','captcha','login failed','invalid login')):history[str(idx)]['cooldown']=43200
    history[str(idx)]['result']='failed'
  except (requests.RequestException,ValueError,KeyError):history[str(idx)]['result']='unavailable'
  atomic(path,history,0o640)
  return
def sonarr_search(m,e):
 r=requests.get(m.BASE+'/release',params=({'seriesId':e['seriesId'],'seasonNumber':e['season']} if e.get('seasonSearch') else {'episodeId':e['sonarrId']}),headers=m.HEAD,timeout=(5,45));r.raise_for_status();return r.json()

def quality_id_allowed(profile,qid):
 def walk(items):
  for x in items:
   if x.get('allowed') and x.get('quality',{}).get('id')==qid:return True
   if x.get('allowed') and walk(x.get('items',[])):return True
  return False
 return walk(profile['items'])
def season_hints(title):
 found=set(int(x) for x in re.findall(r'(?i)(?:\bS|season[\s._-]*|сезон[ыа]?[\s:._-]*)(\d{1,2})(?!\d)',title))
 for a,b in re.findall(r'(?i)(?:season|сезон[ыа]?)[\s:._-]*(\d{1,2})\s*[-–]\s*(\d{1,2})',title):found.update(range(int(a),min(int(b),int(a)+30)+1))
 return sorted(found)
def title_queries(series,localized):
 # Sonarr's TVDB-linked aliases and MyShows localized title are trusted metadata.
 # Strip only a trailing release-year disambiguator for search, never for identity.
 values=[re.sub(r'\s*[\[(](?:19|20)\d{2}[\])]\s*$','',series.get('title','')),localized]
 values += [x.get('title','') for x in series.get('alternateTitles',[]) if isinstance(x,dict)]
 result=[];seen=set()
 for name in values:
  name=re.sub(r'\s+',' ',name or '').strip()
  if len(name)<2 or len(name)>160 or name.casefold() in seen:continue
  seen.add(name.casefold());result.append(name)
  if len(result)>=4:break
 return result

def indexer_queries(sources,queries):
 # Visit every source with the primary title before additional aliases. This
 # prevents a slow source's aliases from occupying the entire first wave.
 def priority(source):
  name=source.get('name','').casefold()
  return next((i for i,marker in enumerate(('rutracker','kinozal','lostfilm','noname','nnm','rutor')) if marker in name),6)
 return [(source,query) for query in queries for source in sorted(sources,key=priority)]

def series_match(parsed,title,expected,identifiers=None):
 if not expected:return True
 mapped=(parsed.get('series') or {}).get('id')
 if mapped is not None:return mapped==expected['id']
 # Only compare provider IDs of the same type; a conflict is authoritative.
 identifiers=identifiers or {}
 compared=[]
 for key in ('tvdbId','tmdbId','imdbId'):
  actual=identifiers.get(key);want=expected.get(key)
  if actual and str(actual) not in ('0','tt0000000') and want and str(want) not in ('0','tt0000000'):
   def canonical_id(x):return str(x).lower().removeprefix('tt').lstrip('0') or '0'
   compared.append(canonical_id(actual)==canonical_id(want))
 if compared:return all(compared)
 info=parsed.get('parsedEpisodeInfo') or {};candidate=info.get('seriesTitle') or ''
 def slug(value):return re.sub(r'[^a-zа-яё0-9]','',re.sub(r'\s*[\[(](?:19|20)\d{2}[\])]','',value).casefold())
 aliases=[expected['title'],expected.get('_myshowsTitle','')]+[x.get('title','') for x in expected.get('alternateTitles',[]) if isinstance(x,dict)]
 known={slug(x) for x in aliases if x};joined={a+b for a in known for b in known if a!=b}
 parts=[slug(x.strip()) for x in re.split(r'\s*/\s*',candidate) if x.strip()]
 exact=bool(candidate) and (slug(candidate) in known|joined or parts and all(x in known for x in parts))
 # Extra release-name wording is accepted only with two independently sourced,
 # distinct script aliases (MyShows + Sonarr) and bounded title-word matches.
 # This does not turn a substring of one title into an identity match.
 original=re.sub(r'\s*[\[(](?:19|20)\d{2}[\])]\s*$','',expected.get('title','')).strip()
 localized=(expected.get('_myshowsTitle') or '').strip()
 def phrase(value):
  words=re.findall(r'[a-zа-яё0-9]+',value.casefold())
  return r'(?<![a-zа-яё0-9])'+r'[^a-zа-яё0-9]+'.join(map(re.escape,words))+r'(?![a-zа-яё0-9])' if words else r'(?!)'
 distinct_scripts=bool(re.search(r'[a-z]',original,re.I) and re.search(r'[а-яё]',localized,re.I))
 dual=bool(candidate and distinct_scripts and len(slug(original))>=4 and len(slug(localized))>=4 and re.search(phrase(original),candidate.casefold()) and re.search(phrase(localized),candidate.casefold()))
 if not exact and not dual:return False
 # A later season may carry its air year rather than the first season's year.
 # Accept that year only with BOTH independently sourced title variants.
 if re.search(r'[\[(](?:19|20)\d{2}[\])]',expected['title']):
  years=set(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)',title))
  if str(expected.get('year')) in years:return True
  return bool(dual and expected.get('_airYear') and str(expected['_airYear']) in years)
 return True

def normalize(m,row,profile,source,expected=None):
 matches_series=True
 title=row.get('title','');scores={x['format']:x['score'] for x in profile.get('formatItems',[])};cfs=row.get('customFormats',[]);score=sum(scores.get(x['id'],0) for x in cfs)
 q=row.get('quality',{});qinfo=q.get('quality',{})
 veto=any(x.get('name')==rt.settings()['veto_format'] for x in cfs)
 voices=[m.STUDIOS[i]['name'] for i in studio_order.indices(m.STUDIOS) if m.STUDIOS[i]['name']!=studio_order.CATCHALL and re.search(m.STUDIOS[i]['pattern'],title)]
 reasons=list(row.get('rejections',[]))
 # Prowlarr results are parsed locally by Sonarr to apply the exact same rules.
 if source=='prowlarr':
  parsed=m.api('parse?title='+urllib.parse.quote(title));info=parsed.get('parsedEpisodeInfo') or {};q=info.get('quality',{});qinfo=q.get('quality',{});cfs=parsed.get('customFormats',[]);score=sum(scores.get(x['id'],0) for x in cfs);veto=any(x.get('name')==rt.settings()['veto_format'] for x in cfs)
  if expected and not series_match(parsed,title,expected,row):matches_series=False;reasons.append('Sonarr не подтвердил соответствие этому сериалу')
  numbers=info.get('episodeNumbers',[])
  span=re.search(r'(?i)\bS(\d{1,2})E(\d{1,3})\s*[-–]\s*(?:E)?(\d{1,3})(?!\d)',title)
  if span and int(span[1])==info.get('seasonNumber') and 0<int(span[2])<=int(span[3])<=100:numbers=list(range(int(span[2]),int(span[3])+1))
  row={**row,'seasonNumber':info.get('seasonNumber'),'episodeNumbers':numbers,'fullSeason':info.get('fullSeason',False),'quality':q,'languages':info.get('languages',[])}
  # A tracker description is optional: schedule asynchronously and use only
  # already available evidence from trusted, bounded detail-page fetches.
  if row.get('infoUrl') and (veto or score<profile['minFormatScore'] or not voices):
   evidence=release_details.get_or_schedule(row.get('infoUrl'),m.STUDIOS,title,m.BASE,m.HEAD)
   if evidence and (evidence.get('russian') or evidence.get('voices')):
    try:
     formats=evidence['formats']
     score=sum(scores.get(x['id'],0) for x in formats);veto=any(x.get('name')==rt.settings()['veto_format'] for x in formats)
     for voice in evidence.get('voices',[]):
      if voice not in voices:voices.append(voice)
    except Exception:pass
 original=bool(re.fullmatch(r'Сериал / база [0-9]+ / Оригинал',profile.get('name','')))
 allowed=quality_id_allowed(profile,qinfo.get('id')) and score>=profile['minFormatScore'] and (original or not veto)
 if not allowed:reasons.append('Не соответствует качеству, русскому языку или выбранной озвучке')
 known_ignorable=('episode is not monitored','season is not monitored','series is not monitored','full season','season pack','one or more episodes','episode was not requested')
 blocked=[r for r in reasons if not r.lower().startswith(known_ignorable)]
 seed=row.get('seeders');seed=seed if isinstance(seed,int) else 0
 if seed<1:allowed=False;reasons.append('Нет подтверждённых сидов')
 if blocked:allowed=False
 rank=0
 for index,quality in enumerate(profile['items']):
  if quality.get('quality',{}).get('id')==qinfo.get('id') or any(x.get('quality',{}).get('id')==qinfo.get('id') for x in quality.get('items',[])):rank=index
 res={'matchesSeries':matches_series,'qualityRank':rank,'title':title,'indexer':row.get('indexer') or row.get('indexerName') or 'Трекер','seeders':seed,'leechers':row.get('leechers'),'downloads':row.get('downloadCount'),'published':row.get('publishDate'),'size':row.get('size',0),'quality':qinfo.get('name') or 'Не определено','resolution':qinfo.get('resolution') or 0,'voices':voices or (['Язык не ограничен'] if original else (['Язык не подтверждён'] if veto else ['Другая русская озвучка'])),'seasons':season_hints(title) or ([row['seasonNumber']] if row.get('seasonNumber') else []),'score':score,'allowed':allowed,'rejections':reasons}
 return res,row

def supports_tv(indexer):
 categories=(indexer.get('capabilities') or {}).get('categories')
 if categories is None:return True
 def walk(items):
  return any(5000<=x.get('id',0)<6000 or walk(x.get('subCategories',[])) for x in items)
 return walk(categories)

def disabled_indexer_ids(statuses,now):
 return {x['indexerId'] for x in statuses if (utcdate(x.get('disabledTill')) or 0)>now and isinstance(x.get('indexerId'),int)}

def sonarr_sources_covered(m,sources):
 """Skip the Sonarr search only if every active Sonarr source is in Prowlarr."""
 try:
  all_sources=m.api('indexer')
  if not isinstance(all_sources,list):return False
  active=[x for x in all_sources if x.get('enableInteractiveSearch')]
  if not active:return False
  known={int(x['id']) for x in sources}
  for x in active:
   if not x.get('name','').endswith(' (Prowlarr)'):return False
   fields={f.get('name'):f.get('value') for f in x.get('fields',[])}
   url=urllib.parse.urlsplit(fields.get('baseUrl') or '')
   match=re.fullmatch(r'/([0-9]+)/?',url.path)
   if url.scheme not in ('http','https') or not match or int(match.group(1)) not in known:return False
  return True
 except (ValueError,TypeError,KeyError,requests.RequestException):return False

def waiting_summary(items,errors):
 reasons=list(dict.fromkeys(reason for item in items for reason in item['display'].get('rejections',[])))
 detail='; '.join(reasons[:2]) if reasons else 'раздач нужного сериала и сезона среди ответивших источников не найдено'
 examples=list(dict.fromkeys(errors))[:4]
 return ('Ожидаем раздачу: найдено '+str(len(items))+' вариантов, подходящих 0. '+detail+
         ('. Поиск неполный: ошибок или незавершённых запросов '+str(len(errors))+'; '+ '; '.join(examples)+'; наличие подходящих раздач на затронутых источниках неизвестно' if errors else '')+
         '. Повторная проверка через '+str(recovery_settings.current()['search_retry_min'])+' мин; в Transmission ничего не передано')

def transfer_message(t):
 if t.get('status')==0:return 'Загрузка на паузе в Transmission; автоматическое возобновление не подтверждено'
 if t.get('status') in (1,2):return 'Transmission проверяет файлы перед загрузкой'
 if t.get('status')==3:return 'Загрузка ожидает свободного места в очереди Transmission'
 if t.get('rateDownload',0)>0:return 'Загрузка серии'
 peers=t.get('peersConnected',0);sending=t.get('peersSendingToUs',0)
 return ('Раздача найдена и запущена, но передачи данных пока нет: подключено пиров '+str(peers)+', передают '+str(sending)+'. Ожидаем доступных пиров или ответа трекера')

def search(m,key,e,on_progress=None):
 if not e.get('sonarrId'):raise UserError('Нумерация MyShows и Sonarr не сопоставлена однозначно')
 series=m.api('series/'+str(e['seriesId']));series['_myshowsTitle']=e['seriesTitle'];series['_airYear']=(e.get('airDate') or '')[:4];profile=m.api('qualityprofile/'+str(series['qualityProfileId']));errors=[];seen=set();private=[];public=[]
 started=time.time();search_seconds=recovery_settings.current()['search_deadline_sec'];deadline=started+search_seconds;sources=[];disabled=set()
 try:
  sources=[x for x in indexer_api(m,'indexer') if x.get('enable',True) and supports_tv(x)][:40]
  disabled=disabled_indexer_ids(indexer_api(m,'indexerstatus'),time.time())
 except Exception:pass
 pool=concurrent.futures.ThreadPoolExecutor(max_workers=16)
 tasks={}
 if not sources or not sonarr_sources_covered(m,sources):tasks[pool.submit(sonarr_search,m,e)]=('sonarr','Sonarr')
 if sources:
  for indexer in sources:
   if indexer.get('id') in disabled:errors.append('Источник '+str(indexer.get('name','Трекер'))[:100]+': временно исключён Prowlarr после ошибок')
  for indexer,query in indexer_queries(sources,title_queries(series,e['seriesTitle'])):
   if indexer.get('id') in disabled:continue
   route=jackett_source(indexer)
   if route:future=pool.submit(jackett_search,m,indexer,query,route,deadline)
   else:future=pool.submit(limited_indexer_search,m,'search?type=search&indexerIds='+str(int(indexer['id']))+'&query='+urllib.parse.quote(query),deadline)
   tasks[future]=('prowlarr',str(indexer.get('name','Трекер'))[:100])
 else:tasks[pool.submit(limited_indexer_search,m,'search?type=search&query='+urllib.parse.quote(series['title']),deadline)]=('prowlarr','Prowlarr')
 total=len(tasks);completed=0;last_publish=0
 def publish():
  nonlocal last_publish
  req=read(m.STATE/'requests'/(key+'.json'),{})
  progress_key=key
  if e.get('batchJobs'):
   alive=False
   for child,eid in e['batchJobs']:
    try:check_cancelled(m,child,eid);alive=True;progress_key=child
    except UserError:pass
   if not alive:raise UserError('Заказ отменён')
  elif req.get('op')=='download':check_cancelled(m,key,e['id'])
  elapsed=time.time()-started;estimate=max(0,elapsed/max(1,completed)*(total-completed)) if completed else None
  atomic(m.WORKER_STATE/'release-cache'/(key+'.json'),{'episode':e,'created':time.time(),'items':private},0o640)
  report(m,progress_key,'running','Поиск: завершено '+str(completed)+' из '+str(total)+' запросов · найдено '+str(len(public))+', подходят '+str(sum(bool(x.get('allowed')) for x in public)),rows=public,warnings=errors,episode=e,search={'completed':completed,'total':total,'elapsed':round(elapsed),'eta':round(estimate) if estimate is not None else None,'active':[v[1] for v in tasks.values()][:6]})
  for child,eid in e.get('batchJobs',[]):
   if child==progress_key:continue
   try:check_cancelled(m,child,eid)
   except UserError:continue
   report(m,child,'running','Общий поиск раздачи сезона: завершено '+str(completed)+' из '+str(total)+' запросов')
  if on_progress:on_progress(public,errors,{'completed':completed,'total':total,'eta':round(estimate) if estimate is not None else None})
  last_publish=time.time()
 try:
  publish()
  while tasks:
   if time.time()>=deadline:
    for future,(_,name) in tasks.items():
     errors.append('Источник '+name+(': запрос ещё ожидал очереди' if not future.running() and not future.done() else ': запрос не обработан за '+str(search_seconds)+' секунд'))
    break
   done,_=concurrent.futures.wait(tasks,timeout=1,return_when=concurrent.futures.FIRST_COMPLETED)
   if not done:
    publish();continue
   for future in done:
    source,name=tasks.pop(future);completed+=1
    try:raw=future.result()
    except Exception as exc:
     status=getattr(getattr(exc,'response',None),'status_code',None)
     detail=('ошибка HTTP '+str(status)) if status else ('тайм-аут' if isinstance(exc,requests.exceptions.Timeout) else ('некорректный ответ индексатора' if isinstance(exc,(ET.ParseError,ValueError)) else 'ошибка соединения'))
     errors.append('Источник '+name+': '+detail);publish();continue
    for row in raw[:700]:
     if len(private)>=700 or time.time()>=deadline:break
     hints=season_hints(row.get('title',''))
     if hints and e['season'] not in hints:continue
     if not row.get('downloadUrl') and not row.get('magnetUrl'):continue
     identity=(row.get('guid'),row.get('indexerId'),row.get('title'))
     if identity in seen:continue
     seen.add(identity)
     try:
      display,item=normalize(m,row,profile,source,series)
      if not display['matchesSeries']:continue
      numbers=item.get('episodeNumbers') or []
      if numbers and not e.get('seasonSearch') and e['number'] not in numbers:continue
      if numbers and item.get('seasonNumber') not in (None,0,e['season']):continue
      if display['seasons'] and e['season'] not in display['seasons']:continue
      tag=hashlib.sha256((str(row.get('guid',''))+'|'+str(row.get('indexerId',''))+'|'+str(row.get('downloadUrl',''))+'|'+row.get('title','')).encode()).hexdigest()[:20];display['key']=key+':'+tag;private.append({'tag':tag,'row':item,'display':display});public.append(display)
      if time.time()-last_publish>.5:publish()
     except Exception:continue
    publish()
  # Re-evaluate only evidence which has already arrived. Do not wait for
  # optional lookups: an unfinished or failed tracker page never blocks search.
  for idx,entry in enumerate(private):
   if entry['display'].get('allowed'):continue
   if not entry['row'].get('infoUrl') or not release_details.get_or_schedule(entry['row'].get('infoUrl'),m.STUDIOS,entry['row'].get('title',''),m.BASE,m.HEAD):continue
   try:
    revised,parsed=normalize(m,entry['row'],profile,'prowlarr',series)
    revised['key']=entry['display']['key'];entry.update(row=parsed,display=revised);public[idx]=revised
   except Exception:continue
  publish()
 finally:pool.shutdown(wait=False,cancel_futures=True)
 return public,errors

def safe_name(text):return re.sub(r'[\\/:*?"<>|\x00-\x1f]+',' ',text or '').strip(' .')[:120] or 'Episode'

def online_fallback(m,key,e):
 """Start a stream download when torrents found nothing. True: started/already running; list: notes; None: unavailable."""
 try:
  if not online_sources.active() or e.get('future') or not e.get('sonarrId'):return None
  with CACHE_LOCK:
   if e['id'] in ONLINE_ACTIVE:return True
  series=m.api('series/'+str(e['seriesId']))
  cands,notes=online_sources.find(m,series,e)
  if not cands:return notes or ['подходящей серии не найдено']
  with CACHE_LOCK:ONLINE_ACTIVE[e['id']]=time.time()
  report(m,key,'downloading','Торренты не найдены: скачиваем серию из '+cands[0]['provider']+' · '+cands[0]['label']+' · '+cands[0]['voice'],episode=e)
  ONLINE_POOL.submit(online_run,m,key,e,series,cands[:6])
  return True
 except Exception as exc:
  logging.warning('Online fallback failed: %s',type(exc).__name__);return None

def _online_import_confirmed(state,before,after):
 """Require a successful command and a newly imported episode file."""
 if state!='completed' or not after.get('hasFile'):return False
 if not before.get('hasFile'):return True
 old=before.get('episodeFileId');new=after.get('episodeFileId')
 return bool(old and new and old!=new)

def share_staging_folder(folder,library):
 # A refused group change must not fail the download: keep the folder usable by both roles.
 gid=os.stat(library).st_gid
 try:
  if os.stat(folder).st_gid!=gid:os.chown(folder,-1,gid)
  os.chmod(folder,0o775)
 except OSError as exc:
  logging.warning('Staging folder group not changed: %s',type(exc).__name__);os.chmod(folder,0o777)

def online_run(m,key,e,series,cands):
 try:
  current=m.api('episode/'+str(e['sonarrId']))
  if current.get('monitored'):m.api('episode/monitor','PUT',{'episodeIds':[e['sonarrId']],'monitored':False})
  mp=rt.media_paths();folder=mp['torrent_host']+'/complete/tv/Panel/'+key;os.makedirs(folder,exist_ok=True)
  # Sonarr moves the finished file out of here, so its group needs write access to the folder.
  share_staging_folder(folder,mp['shows_host'])
  failures=[]
  for cand in cands:
   check_cancelled(m,key,e['id'])
   name='%s - S%02dE%02d - %s %sp WEB-DL.mkv'%(safe_name(series.get('title')),e['season'],e['number'],safe_name(cand['voice']),cand['height'])
   dest=folder+'/'+name
   report(m,key,'downloading','Скачиваем из '+cand['provider']+' · '+str(cand['height'])+'p · '+cand['voice'],episode=e)
   notifications.emit_episode('download_started',e,key)
   try:online_sources.fetch(cand,dest,lambda:check_cancelled(m,key,e['id']))
   except UserError:raise
   except Exception as exc:failures.append(str(exc));continue
   os.chmod(dest,0o664)
   path=mp['sonarr_torrents']+'/complete/tv/Panel/'+key+'/'+name
   preview=m.api('manualimport?folder='+urllib.parse.quote(path.rsplit('/',1)[0])+'&filterExistingFiles=false')
   resource=next((x for x in preview if x.get('path')==path),None)
   if not resource:failures.append('Sonarr не распознал файл');os.unlink(dest);continue
   notifications.emit_episode('torrent_complete',e,key)
   imported={'path':path,'seriesId':e['seriesId'],'episodeIds':[e['sonarrId']],'quality':resource.get('quality'),'languages':resource.get('languages') or [{'id':11,'name':'Russian'}],'releaseGroup':'','indexerFlags':0}
   command=m.api('command','POST',{'name':'ManualImport','files':[imported],'importMode':'move'})
   report(m,key,'importing','Серия скачана. Добавляем в Jellyfin через Sonarr',episode=e)
   state=None
   for _ in range(60):
    time.sleep(3);state=m.api('command/'+str(command['id'])).get('status')
    if state in ('completed','failed','aborted'):break
   if _online_import_confirmed(state,current,m.api('episode/'+str(e['sonarrId']))):
    if e.get('restoreMonitor'):m.api('episode/monitor','PUT',{'episodeIds':[e['sonarrId']],'monitored':True})
    schedule_change(m,e['id'],None);report(m,key,'done','Серия скачана из онлайн-кинотеатра и добавлена в медиатеку',episode=e);notifications.emit_episode('library_ready',e,key);return
   failures.append('Sonarr не завершил импорт')
  raise UserError('Онлайн-источники не отдали серию: '+'; '.join(failures)[:300])
 except UserError as exc:report(m,key,'cancelled' if str(exc)=='Заказ отменён' else 'error',str(exc))
 except Exception as exc:
  logging.warning('Online download failed: %s',type(exc).__name__);report(m,key,'error','Не удалось скачать серию из онлайн-кинотеатра; повторим при следующей проверке')
 finally:
  with CACHE_LOCK:ONLINE_ACTIVE.pop(e['id'],None)

# All external torrent credentials stay inside trusted indexer download proxies.
def validate_endpoint(url):
 """Exact scheme/host/port/path-prefix match against configured trusted endpoints.

 Implicit default ports are honored (https->443, http->80). Dot-segment
 escapes and credentials are rejected. Redirect targets are re-validated by
 the caller before each request, so a trusted proxy cannot be used as an
 open redirect to arbitrary hosts.
 """
 u=urllib.parse.urlsplit(url)
 if u.scheme not in ('http','https') or u.username or u.password:raise UserError('Источник не выдал безопасную локальную ссылку на торрент')
 port=u.port or (443 if u.scheme=='https' else 80)
 allowed=rt.indexer_endpoints().get((u.hostname or '').lower())
 if not allowed or port not in allowed['ports']:raise UserError('Источник не выдал безопасную локальную ссылку на торрент')
 if not any((u.path or '/').startswith(prefix) for prefix in allowed['prefixes']):raise UserError('Источник не выдал безопасную локальную ссылку на торрент')
 if '..' in u.path:raise UserError('Источник не выдал безопасную локальную ссылку на торрент')
 return u
def _tls_verify(url):
 u=urllib.parse.urlsplit(url);port=u.port or (443 if u.scheme=='https' else 80)
 allowed=rt.indexer_endpoints().get((u.hostname or '').lower()) or {}
 flags=allowed.get('tls',{}).get((u.scheme,port)) or [True]
 return flags[0]
def safe_download(m,url):
 for _ in range(4):
  if url.startswith('magnet:?'):return None,sanitize_magnet(url)
  validate_endpoint(url)
  for attempt in range(3):
   status=0;retry_after=''
   try:
    r=requests.get(url,allow_redirects=False,stream=True,timeout=(5,60),verify=_tls_verify(url))
    if r.status_code not in (429,500,502,503,504):break
    status=r.status_code;retry_after=r.headers.get('Retry-After','');r.close()
    if attempt==2:raise UserError('Индексатор временно недоступен (HTTP '+str(status)+'); повторите позже')
   except (requests.exceptions.ConnectionError,requests.exceptions.Timeout):
    if attempt==2:raise UserError('Не удалось связаться с индексатором; повторите позже')
   delay=attempt+1
   if status==429:delay=min(30,int(retry_after)) if retry_after.isdigit() else (5 if attempt==0 else 15)
   time.sleep(delay)
  if r.status_code in (301,302,303,307,308):
   url=urllib.parse.urljoin(url,r.headers.get('Location',''));r.close();continue
  if r.status_code>=400:
   status=r.status_code;r.close();raise UserError('Индексатор не выдал раздачу (HTTP '+str(status)+'); проверьте доступ к трекеру')
  data=bytearray()
  for chunk in r.iter_content(65536):
   data.extend(chunk)
   if len(data)>10*1024*1024:r.close();raise UserError('Слишком большой torrent-файл')
  r.close();validate_metainfo(bytes(data));return bytes(data),None
 raise UserError('Слишком много перенаправлений источника')
def sanitize_magnet(url):
 q=urllib.parse.parse_qs(urllib.parse.urlsplit(url).query);xt=next((x for x in q.get('xt',[]) if re.fullmatch(r'urn:btih:(?:[a-fA-F0-9]{40}|[A-Z2-7]{32})',x)),None)
 if not xt:raise UserError('Неподдерживаемый magnet')
 values=[('xt',xt)];values.extend(('dn',x[:256]) for x in q.get('dn',[])[:1])
 for tr in q.get('tr',[])[:40]:
  u=urllib.parse.urlsplit(tr)
  if u.scheme not in ('http','https','udp') or not u.hostname or u.username or u.password:continue
  host=u.hostname.lower()
  if host=='localhost' or host.endswith(('.local','.internal')):continue
  try:
   if not ipaddress.ip_address(host).is_global:continue
  except ValueError:pass
  values.append(('tr',tr))
 return 'magnet:?'+urllib.parse.urlencode(values)

def validate_metainfo(data):
 pos=0
 def decode(depth=0):
  nonlocal pos
  if depth>30 or pos>=len(data):raise UserError('Некорректный torrent-файл')
  ch=data[pos:pos+1]
  if ch==b'i':
   pos+=1;end=data.index(b'e',pos);n=int(data[pos:end]);pos=end+1;return n
  if ch in (b'l',b'd'):
   pos+=1;items=[];d={}
   while pos<len(data) and data[pos:pos+1]!=b'e':
    if ch==b'l':items.append(decode(depth+1))
    else:k=decode(depth+1);d[k]=decode(depth+1)
    if len(items)+len(d)>20000:raise UserError('Слишком много файлов')
   pos+=1;return items if ch==b'l' else d
  end=data.index(b':',pos);n=int(data[pos:end]);pos=end+1
  if n<0 or pos+n>len(data):raise UserError('Некорректный torrent-файл')
  out=data[pos:pos+n];pos+=n;return out
 try:
  meta=decode();info=meta[b'info']
  if b'l' in info.get(b'attr',b''):raise UserError('Симлинки в torrent запрещены')
  if b'file tree' in info and b'files' not in info:raise UserError('Torrent v2 без совместимого списка файлов пока не поддерживается')
  files=info.get(b'files') or [{b'path':[info.get(b'name',b'')]}]
  for f in files:
   if b'l' in f.get(b'attr',b''):raise UserError('Симлинки в torrent запрещены')
   for part in [info.get(b'name',b'')]+f.get(b'path',[]):
    if not part or part in (b'.',b'..') or any(x in part for x in [b'/',b'\\',b'\0']):raise UserError('Небезопасный путь в torrent')
  return meta
 except UserError:raise
 except Exception:raise UserError('Источник не вернул корректный torrent-файл')

def encode_bencode(value):
 if isinstance(value,int):return b'i'+str(value).encode()+b'e'
 if isinstance(value,bytes):return str(len(value)).encode()+b':'+value
 if isinstance(value,list):return b'l'+b''.join(encode_bencode(x) for x in value)+b'e'
 if isinstance(value,dict):return b'd'+b''.join(encode_bencode(k)+encode_bencode(value[k]) for k in sorted(value))+b'e'
 raise ValueError('Invalid bencode')

def cached_magnet_metadata(magnet):
 """Fetch public metadata by infohash, verify identity and preserve trackers."""
 magnet=sanitize_magnet(magnet);params=urllib.parse.parse_qs(urllib.parse.urlsplit(magnet).query)
 raw=params['xt'][0].split(':')[-1]
 wanted=bytes.fromhex(raw) if len(raw)==40 else base64.b32decode(raw.upper())
 with tempfile.TemporaryDirectory(prefix='series-metacache-') as d:
  dest=Path(d)/'meta.torrent';cmd=['curl','--fail','--silent','--show-error','--proto','=https','--max-redirs','0','--max-time','30','--max-filesize',str(10*1024*1024)]
  proxy=rt.settings().get('proxy')
  if proxy:cmd+=['--socks5-hostname',proxy]
  cmd+=['--output',str(dest),'https://itorrents.net/torrent/'+wanted.hex().upper()+'.torrent']
  result=subprocess.run(cmd,capture_output=True,timeout=35)
  if result.returncode or not dest.is_file() or dest.stat().st_size>10*1024*1024:raise ValueError('Metadata cache unavailable')
  meta=validate_metainfo(dest.read_bytes())
  if hashlib.sha1(encode_bencode(meta[b'info'])).digest()!=wanted:raise ValueError('Metadata hash mismatch')
  trackers=[x.encode() for x in params.get('tr',[])]
  if trackers:meta[b'announce']=trackers[0];meta[b'announce-list']=[[x] for x in trackers]
  return encode_bencode(meta)

def metadata_only(m,magnet):
 with tempfile.TemporaryDirectory(prefix='series-metadata-') as d:
  try:subprocess.run(['aria2c','--input-file=-','--bt-metadata-only=true','--bt-save-metadata=true','--follow-torrent=false','--seed-time=0','--stop=90','--summary-interval=0','--console-log-level=error','--quiet=true','--dir='+d],input=magnet+'\n',capture_output=True,text=True,timeout=100)
  except subprocess.TimeoutExpired:pass
  torrents=list(Path(d).glob('*.torrent'))
  if not torrents:
   try:return cached_magnet_metadata(magnet)
   except (OSError,ValueError,UserError,subprocess.TimeoutExpired):raise UserError('Не удалось получить метаданные magnet ни от пиров, ни из кеша. Попробуйте другую раздачу')
  data=torrents[0].read_bytes();validate_metainfo(data);return data

def clean_file_path(name):
 if not isinstance(name,str) or len(name)>4096 or name.startswith(('/','\\')) or '\\' in name or '\0' in name:raise UserError('Небезопасные имена файлов')
 parts=name.split('/')
 if any(x in ('','.','..') for x in parts):raise UserError('Небезопасные имена файлов')
 return name

def file_episode(path,release_season=None):
 s=path.casefold();filename=s.rsplit('/',1)[-1]
 for pattern in [r'(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?!\d)',r'(?<!\d)(\d{1,2})x(\d{1,3})(?!\d)']:
  hit=re.search(pattern,filename)
  if hit:
   after=filename[hit.end():]
   if re.match(r'(?:[ ._-]*e\d|[-–]\d|[ ._-]+\d{1,3}(?!\d))',after):return (-1,-1)
   return int(hit[1]),int(hit[2])
 seasons=season_hints('/'.join(s.split('/')[:-1]));season=seasons[-1] if seasons else release_season
 hit=re.match(r'^(?:эпизод|серия)?[ ._-]*(\d{1,3})(?:[ ._-]|\.[a-z])',filename)
 if season and hit:return season,int(hit[1])
 return None

def select_files(files,e,row):
 videos=[];hint=row.get('seasonNumber') or None
 for i,f in enumerate(files):
  p=clean_file_path(f['name']);ext=Path(p).suffix.casefold()
  if f.get('length',0)<=0 or ext not in VIDEO or re.search(r'(?i)(?:^|/)(?:sample|trailer)(?:[ ./_-]|$)',p):continue
  videos.append((i,p,file_episode(p,hint)))
 matched=[x for x in videos if x[2]==(e['season'],e['number'])]
 if not matched and len(videos)==1 and row.get('episodeNumbers')==[e['number']] and row.get('seasonNumber')==e['season'] and not row.get('fullSeason'):
  # Do not apply the fallback if explicit numbering points at another episode.
  if videos[0][2] is None:matched=videos
 if len(matched)!=1:raise UserError('Нельзя однозначно выделить ровно одну серию в этой раздаче. Торрент оставлен остановленным')
 video=matched[0];wanted=[video[0]];stem=str(Path(video[1]).with_suffix('')).casefold()
 for i,f in enumerate(files):
  p=clean_file_path(f['name'])
  if Path(p).suffix.casefold() in AUX and (file_episode(p,hint)==(e['season'],e['number']) or (file_episode(p,hint) is None and any(str(Path(p).with_suffix('')).casefold().startswith(stem+sep) for sep in ['.',' ','_','-']))):wanted.append(i)
 return wanted,video[0]

def preserve_replaced_file(m,current,e):
 """Keep a verified copy on the writable torrent volume before replacement."""
 mp=rt.media_paths();raw=(current.get('episodeFile') or {}).get('path','')
 prefix=mp['sonarr_tv'].rstrip('/')+'/'
 if not raw.startswith(prefix):raise UserError('Путь текущего файла не подтверждён; замена остановлена')
 path=Path(mp['shows_host'])/raw.removeprefix(prefix)
 try:
  with m.parent_fd(path,mp['shows_host']) as (fd,name):
   original=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
   try:
    info=os.fstat(original)
    if not __import__('stat').S_ISREG(info.st_mode):raise ValueError('Not a regular file')
    with m.parent_fd(Path(mp['torrent_host'])/'.dubs-replacement-backups',mp['torrent_host']) as (root,dirname):
     try:os.mkdir(dirname,0o700,dir_fd=root)
     except FileExistsError:pass
     dest=os.open(dirname,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=root)
     try:
      backup=str(e['sonarrId'])+'-'+str(e['_upgradeFileId'])
      # An existing backup is never trusted or overwritten: use a unique name.
      tmp=backup+'-'+secrets.token_hex(8)
      out=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=dest)
      try:
       with os.fdopen(out,'wb') as target:
        while True:
         chunk=os.read(original,1024*1024)
         if not chunk:break
         target.write(chunk)
        target.flush();os.fsync(target.fileno())
       after=os.fstat(original);saved=os.stat(tmp,dir_fd=dest,follow_symlinks=False)
       if (info.st_size,info.st_mtime_ns)!=(after.st_size,after.st_mtime_ns) or saved.st_size!=info.st_size:raise ValueError('Backup mismatch')
      except BaseException:
       try:os.unlink(tmp,dir_fd=dest)
       except OSError:pass
       raise
     finally:os.close(dest)
   finally:os.close(original)
 except (OSError,ValueError) as exc:
  logging.warning('Replacement backup failed: %s',type(exc).__name__)
  raise UserError('Не удалось сохранить исходный файл перед заменой; импорт остановлен')
 return str(Path(mp['torrent_host'])/'.dubs-replacement-backups'/tmp)

def replacement_sources(m,e,current):
 """Remember only a source verified against the old single-episode library file."""
 try:
  fid=e['_upgradeFileId']
  group=[x for x in m.api('episode?seriesId='+str(e['seriesId'])) if x.get('episodeFileId')==fid]
  if len(group)!=1 or group[0]['id']!=e['sonarrId']:return []
  media=current.get('episodeFile') or m.api('episodefile/'+str(fid))
  mp=rt.media_paths();prefix=mp['sonarr_tv'].rstrip('/')+'/'
  if not media['path'].startswith(prefix):return []
  library=m.safe_path(mp['shows_host']+'/'+media['path'].removeprefix(prefix),mp['shows_host'])
  source=m.source_copy(e['seriesId'],fid,library)
  return [{'path':str(source),'fingerprint':m.fingerprint(source),'source':True}] if source else []
 except Exception as exc:
  logging.warning('Could not verify obsolete source: %s',type(exc).__name__);return []

def remove_replaced_sources(m,e,requested,actual):
 """Discard verified old copies only after a different library file is present."""
 pending=requested.get('replacementCopies',[])
 if not pending:return
 try:
  if not actual.get('hasFile') or actual.get('episodeFileId') in (None,e.get('_upgradeFileId')):return
  media=actual.get('episodeFile') or m.api('episodefile/'+str(actual['episodeFileId']))
  mp=rt.media_paths();prefix=mp['sonarr_tv'].rstrip('/')+'/'
  if not media['path'].startswith(prefix):return
  current=m.safe_path(mp['shows_host']+'/'+media['path'].removeprefix(prefix),mp['shows_host'])
  if m.fingerprint(current)[2]!=media['size'] or media['size']<=0:return
  remaining=[]
  for item in pending:
   try:
    path=m.safe_path(item['path'],mp['torrent_host'])
    if m.fingerprint(path)!=item['fingerprint']:raise ValueError('Obsolete file changed')
    if m.fingerprint(path)[:2]==m.fingerprint(current)[:2]:raise ValueError('Replacement shares the old inode')
    if item.get('source'):m.disable_source(path)
    m.unlink_media(path,item['fingerprint'])
   except Exception as exc:
    logging.warning('Obsolete copy cleanup deferred: %s',type(exc).__name__);remaining.append(item)
  requested['replacementCopies']=remaining
 except Exception as exc:logging.warning('Replacement verification deferred: %s',type(exc).__name__)

def request_download(m,key,e,item,metainfo=None,start=True):
 row=item['row'];display=item['display']
 if not display['allowed'] and not e.get('_manualSelection'):raise UserError('Раздача не соответствует обязательным условиям языка, озвучки, качества или сидов')
 if not e.get('sonarrId'):raise UserError('Эпизод не сопоставлен с Sonarr')
 current=m.api('episode/'+str(e['sonarrId']))
 if current.get('hasFile') and not e.get('_upgradeFileId'):return {'state':'done','message':'Эта серия уже есть в медиатеке'}
 if e.get('_upgradeFileId') and current.get('episodeFileId')!=e['_upgradeFileId']:raise UserError('Файл серии уже изменился; повторная замена отменена')
 if e.get('_upgradeFileId'):
  if not e.get('_manualReplace') and not upgrades.replacement_allowed(m,e,current,row.get('title',''),row.get('quality',{})):raise UserError('Эта раздача больше не улучшает действующие предпочтения')
  sr=m.api('series/'+str(e['seriesId']));sr['_myshowsTitle']=e['seriesTitle'];sr['_airYear']=(e.get('airDate') or '')[:4];profile=m.api('qualityprofile/'+str(sr['qualityProfileId']))
  checked,row=normalize(m,row,profile,'prowlarr',sr)
  if not checked['allowed'] and not e.get('_manualSelection'):raise UserError('Раздача не прошла повторную проверку текущих предпочтений')
 report(m,key,'running','Подходящая раздача найдена: получаем торрент и проверяем файлы серии',episode=e)
 if metainfo is None:
  data,magnet=safe_download(m,row.get('downloadUrl') or row.get('magnetUrl',''))
  if magnet:data=metadata_only(m,magnet)
 else:data=metainfo
 with DOWNLOAD_LOCK:
  check_cancelled(m,key,e['id'])
  managed=read(m.WORKER_STATE/'managed-downloads.json',{})
  for owned in managed.values():
   if any(x['episode']['id']==e['id'] and x['state'] not in ('done','cancelled') for x in owned['episodes']):return {'state':'downloading','message':'Эта серия уже загружается в панели; новая копия не добавлена','hash':owned['hash']}
  mp=rt.media_paths()
  added=m.trpc('torrent-add',{'metainfo':base64.b64encode(data).decode(),'paused':True,'download-dir':mp['downloads']+'/complete/tv/Panel/'+key})
  duplicate=added.get('torrent-duplicate');torrent=added.get('torrent-added') or duplicate
  if not torrent:raise UserError('Transmission не принял торрент')
  h=torrent['hashString'].lower();tid=torrent['id'];old=managed.get(h)
  if e.get('_upgradeFileId') and old and any(x['episode']['id']==e['id'] for x in old['episodes']):raise UserError('Эта копия уже использовалась для серии; выбираем другую раздачу')
  if duplicate and not old:raise UserError('Эта раздача уже есть в Transmission. Её текущие файлы не изменены; выберите другую')
  m.trpc('torrent-stop',{'ids':[tid]})
  info=m.trpc('torrent-get',{'ids':[tid],'fields':['id','hashString','files','fileStats','downloadDir']})['torrents'][0]
  wanted,video=select_files(info['files'],e,row)
  previous=set(old.get('wanted',[])) if old else set()
  if old:
   actual={i for i,s in enumerate(info['fileStats']) if s['wanted']}
   if actual-previous:raise UserError('Выбор файлов этой раздачи изменён вручную; панель не будет его перезаписывать')
  allwanted=sorted(previous|set(wanted))
  fs=os.statvfs(mp['torrent_host']);free=fs.f_bavail*fs.f_frsize;need=sum(info['files'][i]['length']-info['fileStats'][i].get('bytesCompleted',0) for i in allwanted)
  current_jobs=m.trpc('torrent-get',{'fields':['hashString','status','leftUntilDone']})['torrents'];reserved=sum(t.get('leftUntilDone',0) for t in current_jobs if t.get('status') in (3,4) and t.get('hashString','').lower()!=h)
  if need+reserved+2*1024**3>free:raise UserError('Недостаточно места с учётом других загрузок; сохранён резерв 2 ГБ. Торрент не запущен')
  m.trpc('torrent-set',{'ids':[tid],'files-unwanted':list(range(len(info['files'])))})
  m.trpc('torrent-set',{'ids':[tid],'files-wanted':allwanted})
  check=m.trpc('torrent-get',{'ids':[tid],'fields':['fileStats']})['torrents'][0]
  if {i for i,x in enumerate(check['fileStats']) if x['wanted']}!=set(allwanted):raise UserError('Transmission не подтвердил точный выбор файлов; торрент не запущен')
  if current.get('monitored'):m.api('episode/monitor','PUT',{'episodeIds':[e['sonarrId']],'monitored':False})
  owned=old or {'hash':h,'wanted':[],'episodes':[]};owned['wanted']=allwanted
  # The job key is the generation: a record that already finished or was
  # cancelled never blocks a NEW member, so re-downloading the same torrent
  # after cancellation announces again instead of being suppressed forever.
  if not any(x['episode']['id']==e['id'] and x['state'] not in ('done','cancelled') for x in owned['episodes']):
   # announceStart defers the "download started" event until the monitor
   # OBSERVES transfer progress (bytes>0 or rate>0) on the selected files —
   # torrent-start acceptance alone is not a transfer.
   owned['episodes'].append({'job':key,'episode':e,'video':video,'wanted':wanted,'state':'downloading','announceStart':True,'restoreMonitor':e.get('restoreMonitor',current.get('monitored',False)),'quality':row.get('quality'),'title':row.get('title')})
  # Persist the start intent before the RPC, so a worker interruption or a
  # transiently stopped torrent cannot leave a selected episode stuck forever.
  owned['startPending']=time.time();owned['startAttempts']=0;owned.pop('startFailed',None)
  managed[h]=owned;atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
  if start:m.trpc('torrent-start',{'ids':[tid]})
 return {'state':'downloading','message':'Загружаются только заказанные серии и их субтитры','hash':h}

def schedule_change(m,eid,value):
 with CACHE_LOCK:
  scheduled=read(m.WORKER_STATE/'scheduled-downloads.json',{})
  if value is None:scheduled.pop(str(eid),None)
  else:scheduled[str(eid)]=value
  atomic(m.WORKER_STATE/'scheduled-downloads.json',scheduled,0o640)
  atomic(m.WORKER_STATE/'scheduled-public.json',{k:{'job':v['job'],'notBefore':v.get('notBefore')} for k,v in scheduled.items()})

def check_cancelled(m,key,eid):
 stamp=read(m.WORKER_STATE/'cancelled-episodes.json',{}).get(str(eid),0)
 req=read(m.STATE/'requests'/(key+'.json'),read(m.WORKER_STATE/'upgrade-requests'/(key+'.json'),{})) if stamp else {}
 if stamp and req.get('created',0)<=stamp:raise UserError('Заказ отменён')

def cancel_episode(m,eid):
 with DOWNLOAD_LOCK:
  stamps=read(m.WORKER_STATE/'cancelled-episodes.json',{});stamps[str(eid)]=time.time();atomic(m.WORKER_STATE/'cancelled-episodes.json',stamps,0o640)
  schedule_change(m,eid,None)
  managed=read(m.WORKER_STATE/'managed-downloads.json',{})
  for h,entry in managed.items():
   cancelled=[x for x in entry['episodes'] if x['episode']['id']==eid and x['state'] not in ('done','cancelled')]
   if not cancelled:continue
   # An import already submitted to Sonarr cannot safely be interrupted.
   if any(x.get('command') for x in cancelled):raise UserError('Импорт уже начался; дождитесь добавления в медиатеку')
   keep=set(i for x in entry['episodes'] if x not in cancelled and x['state']!='cancelled' for i in x['wanted'])
   drop=set(i for x in cancelled for i in x['wanted'])-keep
   if drop:m.trpc('torrent-set',{'ids':[h],'files-unwanted':sorted(drop)})
   if not keep:m.trpc('torrent-stop',{'ids':[h]})
   for x in cancelled:x['state']='cancelled';report(m,x['job'],'cancelled','Заказ отменён; скачанные данные сохранены')
   entry['wanted']=sorted(keep)
  atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
  for path in (m.STATE/'requests').glob('*.json'):
   req=read(path,{})
   if req.get('op')=='download' and req.get('episode')==eid and req.get('created',0)<=stamps[str(eid)]:report(m,path.stem,'cancelled','Заказ отменён; скачанные данные сохранены')

def process(m,key,job):
 try:
  report(m,key,'running','Выполняем задание…');op=job['op'];eid=job['episode']
  if op=='refresh':
   if refresh(m,wait=True):report(m,key,'done','Данные MyShows обновлены')
   else:report(m,key,'error','Не удалось обновить MyShows. Показаны последние полученные данные')
   return
  if op=='cancel':cancel_episode(m,eid);report(m,key,'done','Заказ отменён; файлы не удалены');return
  e=episode(m,eid)
  if op=='download':check_cancelled(m,key,eid)
  if op in ('watch_all','watch_season'):
   items=[x for x in released_group(m,eid)['episodes'] if not x.get('future') and (op!='watch_season' or x.get('season')==e.get('season'))]
   completed=[]
   try:
    for item in items:
     current=episode(m,item['id'])
     if current['future']:continue
     v3(m,'manage.CheckEpisode',{'id':item['id']});completed.append(item['id'])
     report(m,key,'running','Отмечено '+str(len(completed))+' из '+str(len(items)),watched=completed)
   except Exception:
    report(m,key,'error','Не все отметки переданы. Обновите список и повторите',watched=completed);return
   refresh(m,True);report(m,key,'done','Отмечены все вышедшие серии',watched=completed);return
  if op in ('search_all','search_season'):
   items=[x for x in released_group(m,eid)['episodes'] if not x.get('future') and (op!='search_season' or x.get('season')==e.get('season'))]
   rows=[];errors=[]
   for season in sorted({x['season'] for x in items}):
    members=[x for x in items if x['season']==season];sample=dict(episode(m,members[0]['id']))
    sample['seasonSearch']=op=='search_season' or len(members)>1;sample['bulkIds']={str(x['id']):x['number'] for x in members}
    child=secrets.token_hex(16)
    def publish_bulk(found,warnings,progress):report(m,key,'running','Поиск сезона '+str(season),rows=rows+found,warnings=errors+warnings,search=progress)
    found,warnings=search(m,child,sample,publish_bulk)
    rows.extend(found);errors.extend(warnings)
    report(m,key,'running','Поиск сезонов: '+str(season),rows=rows,warnings=errors)
   report(m,key,'done','Найдено раздач: '+str(len(rows)),rows=rows,warnings=errors);return
  if op=='watch':
   if e['future']:raise UserError('Эта серия ещё не вышла по данным MyShows')
   v3(m,'manage.CheckEpisode',{'id':eid});refresh(m,True);report(m,key,'done','Отмечено просмотренным в MyShows');return
  if op=='search':
   rows,errors=search(m,key,e);report(m,key,'done','Найдено раздач: '+str(len(rows)),rows=rows,warnings=errors,episode=e);return
  if op=='download':
   if e['future'] and not job.get('selection'):
    schedule_change(m,eid,{'episode':e,'job':key,'last':0,'notBefore':utcdate(e['airDate']),'restoreMonitor':False});report(m,key,'waiting','Запланировано: поиск начнётся после выхода серии '+str(e.get('airDate',''))[:10]);return
   if not e.get('sonarrId'):
    schedule_change(m,eid,{'episode':e,'job':key,'last':time.time(),'restoreMonitor':False});report(m,key,'waiting','Заказ сохранён: ожидаем сопоставления эпизода с медиатекой');return
   current=m.api('episode/'+str(e['sonarrId'])) if e.get('sonarrId') else {}
   scheduled=read(m.WORKER_STATE/'scheduled-downloads.json',{});e['restoreMonitor']=scheduled.get(str(eid),{}).get('restoreMonitor',current.get('monitored',False))
   selection=job.get('selection','')
   with CACHE_LOCK:running=eid in ONLINE_ACTIVE
   if running and not selection:report(m,key,'downloading','Серия скачивается из онлайн-кинотеатра',episode=e);return
   if current.get('hasFile') and not selection:
    schedule_change(m,eid,None);report(m,key,'done','Эта серия уже есть в медиатеке');return
   if selection:
    cachekey,number=selection.split(':');cache=read(m.WORKER_STATE/'release-cache'/(cachekey+'.json'),{})
    if (cache.get('episode',{}).get('id')!=eid and str(eid) not in cache.get('episode',{}).get('bulkIds',{})) or cache.get('episode',{}).get('seriesId')!=e['seriesId'] or time.time()-cache.get('created',0)>1800:raise UserError('Результаты поиска устарели; выполните поиск снова')
    item=next((x for x in cache.get('items',[]) if x.get('tag')==number),None)
    if item is None:raise UserError('Раздача не найдена; повторите поиск')
    e['_manualSelection']=True
    if current.get('hasFile'):
     if not current.get('episodeFileId'):raise UserError('Не удалось проверить существующий файл; замена остановлена')
     e['_upgradeFileId']=current['episodeFileId'];e['_manualReplace']=True
    # Re-evaluate profile at click time; title/URL still come only from the trusted server cache.
    sr=m.api('series/'+str(e['seriesId']));sr['_myshowsTitle']=e['seriesTitle'];sr['_airYear']=(e.get('airDate') or '')[:4];profile=m.api('qualityprofile/'+str(sr['qualityProfileId']));display,row=normalize(m,item['row'],profile,'sonarr' if item['row'].get('customFormats') else 'prowlarr',sr);item={'row':row,'display':display}
    status=request_download(m,key,e,item);schedule_change(m,eid,None);report(m,key,**status);return
   rows,errors=search(m,key,e);check_cancelled(m,key,eid);cache=read(m.WORKER_STATE/'release-cache'/(key+'.json'),{})
   candidates=[x for x in cache.get('items',[]) if x['display']['allowed']]
   candidates.sort(key=lambda x:(x['display']['qualityRank'],x['display']['score'],x['display']['seeders']),reverse=True)
   if not candidates:
    summary=waiting_summary(cache.get('items',[]),errors)
    online=online_fallback(m,key,e)
    if online is True:
     schedule_change(m,eid,{'episode':e,'job':key,'last':time.time(),'restoreMonitor':e.get('restoreMonitor',False)});return
    if isinstance(online,list):summary+=' Онлайн-кинотеатры: '+'; '.join(online)
    scheduled={'episode':e,'job':key,'last':time.time(),'restoreMonitor':e.get('restoreMonitor',False)}
    if e.get('sonarrId'):m.api('episode/monitor','PUT',{'episodeIds':[e['sonarrId']],'monitored':False})
    schedule_change(m,eid,scheduled);report(m,key,'waiting',summary,searchSummary={'found':len(cache.get('items',[])),'eligible':0,'sourceErrors':len(errors)});return
   failures=[]
   for item in candidates[:8]:
    try:status=request_download(m,key,e,item);schedule_change(m,eid,None);report(m,key,**status);return
    except UserError as exc:failures.append(str(exc))
   raise UserError(failures[-1] if failures else 'Нет подходящих раздач')
 except UserError as exc:report(m,key,'cancelled' if str(exc)=='Заказ отменён' else 'error',str(exc))
 except requests.exceptions.HTTPError as exc:
  status=getattr(getattr(exc,'response',None),'status_code',None);logging.warning('Episode upstream HTTP error: %s',status or 'unknown');report(m,key,'error','Сервис поиска или медиатеки вернул HTTP '+str(status or 'ошибку')+'; повторите позже')
 except Exception as exc:logging.warning('Episode operation failed: %s',type(exc).__name__);report(m,key,'error','Сервис временно не выполнил задание. Повторите позже')


def process_batch(m,members):
 pending={}
 for key,job in members:
  try:
   e=episode(m,job['episode']);check_cancelled(m,key,e['id'])
   if e['future'] or not e.get('sonarrId'):process(m,key,job);continue
   current=m.api('episode/'+str(e['sonarrId']))
   if current.get('hasFile'):report(m,key,'done','Эта серия уже есть в медиатеке');continue
   e['restoreMonitor']=current.get('monitored',False);pending[key]=(job,e)
   report(m,key,'running','Ищем общую раздачу сезона для заказанных серий')
  except UserError as exc:report(m,key,'cancelled' if str(exc)=='Заказ отменён' else 'error',str(exc))
  except Exception:report(m,key,'error','Не удалось проверить серию перед заказом')
 if not pending:return
 leader=next(iter(pending));sample=dict(pending[leader][1]);sample['seasonSearch']=True;sample['batchJobs']=[(k,e['id']) for k,(_,e) in pending.items()]
 # Never share searches across series/seasons, even with malformed batch files.
 if any((e['seriesId'],e['season'])!=(sample['seriesId'],sample['season']) for _,e in pending.values()):
  for key,(job,_) in pending.items():process(m,key,job)
  return
 try:
  search(m,leader,sample)
  cache=read(m.WORKER_STATE/'release-cache'/(leader+'.json'),{})
  candidates=[x for x in cache.get('items',[]) if x['display']['allowed'] and (x['row'].get('fullSeason') or len(x['row'].get('episodeNumbers',[]))!=1)]
  candidates.sort(key=lambda x:(x['display']['qualityRank'],x['display']['score'],x['display']['seeders']),reverse=True)
  for item in candidates[:8]:
   if not pending:break
   for key,(_,e) in list(pending.items()):
    try:check_cancelled(m,key,e['id']);report(m,key,'running','Раздача сезона найдена: проверяем файлы заказанных серий')
    except UserError:report(m,key,'cancelled','Заказ отменён');pending.pop(key)
   if not pending:break
   try:
    raw,magnet=safe_download(m,item['row'].get('downloadUrl') or item['row'].get('magnetUrl',''))
    if magnet:raw=metadata_only(m,magnet)
   except Exception:continue
   hashes=set()
   for key,(job,e) in list(pending.items()):
    numbers=item['row'].get('episodeNumbers') or []
    if numbers and not item['row'].get('fullSeason') and e['number'] not in numbers:continue
    try:
     status=request_download(m,key,e,item,metainfo=raw,start=False)
     if status.get('hash'):hashes.add(status['hash'])
     schedule_change(m,e['id'],None);report(m,key,**status);pending.pop(key)
    except UserError as exc:
     if str(exc)=='Заказ отменён':report(m,key,'cancelled',str(exc));pending.pop(key)
    except Exception:logging.warning('Batch episode selection failed')
   # All selected episode files are enabled before starting the shared torrent.
   # Announcements are deferred: each member sets announceStart and the monitor
   # emits only once real transfer progress is observed on that member.
   with DOWNLOAD_LOCK:
    managed=read(m.WORKER_STATE/'managed-downloads.json',{});started=[]
    for h in hashes:
     owned=managed.get(h,{})
     if owned.get('wanted') and any(x['state'] not in ('cancelled','done') for x in owned.get('episodes',[])):
      started.append(h)
    if started:
     for h in started:
      m.trpc('torrent-start',{'ids':[h]})
     atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
 except UserError as exc:
  if str(exc)=='Заказ отменён':
   for key in pending:report(m,key,'cancelled',str(exc))
   return
 except Exception:logging.warning('Season search failed; using episode fallback')
 # Packs can omit episodes: use the normal individual policy only for leftovers.
 for key,(job,e) in pending.items():process(m,key,job)

def monitor(m):
 with DOWNLOAD_LOCK:
  managed=read(m.WORKER_STATE/'managed-downloads.json',{})
  if not managed:return
  torrents=m.trpc('torrent-get',{'fields':['id','hashString','files','fileStats','downloadDir','error','errorString','rateDownload','eta','status','peersConnected','peersSendingToUs']})['torrents'];lookup={x['hashString'].lower():x for x in torrents}
  changed=False
  for h,entry in managed.items():
   t=lookup.get(h)
   if not t:continue
   if entry.get('startFailed'):
    if not entry.get('startFailedAt'):entry['startFailedAt']=time.time();changed=True
    elif time.time()-entry['startFailedAt']>=recovery_settings.current()['start_backoff_min']*60:
     entry.pop('startFailed',None);entry.pop('startFailedAt',None);entry['pausedSince']=time.time();changed=True
   # A panel order remains active until it is explicitly cancelled. Recover
   # an unexpected stop only for its exact file selection, never an unrelated
   # torrent or a modified selection. Persist intent before attempting RPC.
   active=any(x.get('state')=='downloading' for x in entry.get('episodes',[]))
   # Reannounce only a selected, active download after 15 minutes without
   # any file progress; never restart or replace a healthy transfer.
   if active and t.get('status')==4 and not t.get('error'):
    indexes=entry.get('wanted',[]);stats=t.get('fileStats',[])
    if indexes and all(isinstance(i,int) and 0<=i<len(stats) and stats[i].get('wanted') for i in indexes):
     progress=sum(stats[i].get('bytesCompleted',0) for i in indexes);now=time.time();obs=STALL_OBSERVATIONS.get(h)
     if not obs or obs['progress']!=progress or t.get('rateDownload',0)>0:STALL_OBSERVATIONS[h]={'progress':progress,'since':now}
     elif now-obs['since']>=recovery_settings.current()['stall_min']*60:
      m.trpc('torrent-reannounce',{'ids':[h]});obs['since']=now
   else:STALL_OBSERVATIONS.pop(h,None)
   if t.get('status')==0 and active and not entry.get('startPending') and not entry.get('startFailed'):
    if not entry.get('pausedSince'):
     entry['pausedSince']=time.time();changed=True
    elif time.time()-entry['pausedSince']>=recovery_settings.current()['pause_grace_min']*60:
     expected=set(entry.get('wanted',[]))
     actual={i for i,s in enumerate(t.get('fileStats',[])) if s.get('wanted')}
     ready,_=rt.storage_ready()
     if ready and not t.get('error') and expected and actual==expected:
      entry['startPending']=time.time()-recovery_settings.current()['start_retry_sec'];entry['startAttempts']=0;changed=True
      atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
   elif t.get('status')!=0 and entry.pop('pausedSince',None):changed=True
   # Persisted start intent also survives a worker or host restart.
   if entry.get('startPending'):
    if t.get('status') in (3,4,5,6):
     entry.pop('startPending',None);entry.pop('startAttempts',None);changed=True
    elif (t.get('status')==0 and time.time()-entry['startPending']>=recovery_settings.current()['start_retry_sec'] and not t.get('error') and entry.get('wanted') and any(x.get('state')=='downloading' for x in entry.get('episodes',[]))):
     attempts=entry.get('startAttempts',0)
     if attempts<recovery_settings.current()['start_attempts']:
      entry['startPending']=time.time();entry['startAttempts']=attempts+1;changed=True
      atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
      m.trpc('torrent-start',{'ids':[h]})
     else:
      entry.pop('startPending',None);entry.pop('startAttempts',None);entry['startFailed']=True;entry['startFailedAt']=time.time();changed=True
   if entry.get('startFailed'):
    if t.get('status') in (3,4,5,6):entry.pop('startFailed',None);entry.pop('startFailedAt',None);changed=True
    else:
     for requested in entry.get('episodes',[]):
      if requested.get('state')=='downloading':report(m,requested['job'],'paused','Transmission не подтвердил запуск после повторных попыток; повторим через '+str(recovery_settings.current()['start_backoff_min'])+' мин')
     continue
   for requested in entry['episodes']:
    if requested['state']=='done' and requested.get('replacementCopies'):
     remove_replaced_sources(m,requested['episode'],requested,m.api('episode/'+str(requested['episode']['sonarrId'])));changed=True
    if requested['state'] in ('done','cancelled'):continue
    e=requested['episode'];key=requested['job']
    if t.get('error'):report(m,key,'paused','Transmission сообщил ошибку загрузки; данные не удалены');continue
    if requested.get('command'):
     actual=m.api('episode/'+str(e['sonarrId']))
     # Sonarr can fail in its tracked-download post-processing after a successful copy.
     # The episode's registered file is authoritative, not the command's final status.
     if actual.get('hasFile') and actual.get('episodeFileId') and actual.get('episodeFileId')!=e.get('_upgradeFileId') and (actual.get('episodeFile') or {}).get('size',0)>0:
      remove_replaced_sources(m,e,requested,actual)
      requested['state']='done';requested['importedFileId']=actual['episodeFileId'];changed=True;report(m,key,'done','Серия скачана и добавлена в медиатеку',percent=100)
      notifications.emit_episode('library_ready',e,key)
      # The previous localMedia facts (possibly of a replaced file) must not
      # read as verified until the next refresh re-checks the library.
      notifications.invalidate_local_media([e])
      if requested.get('restoreMonitor'):m.api('episode/monitor','PUT',{'episodeIds':[e['sonarrId']],'monitored':True})
      continue
     command=m.api('command/'+str(requested['command']))
     if command.get('status')=='orphaned' and time.time()-requested.get('importAt',0)>=60:
      # Sonarr lost the command (service restart); nothing failed — queue a clean retry.
      requested.pop('command',None);requested['importAttempts']=0;changed=True
     elif command.get('status') in ('failed','completed'):
      if requested.get('importAttempts',0)<3 and time.time()-requested.get('importAt',0)>=60:
       requested.pop('command',None);changed=True
      else:
       report(m,key,'error','Файл скачан, но импорт пока не завершён; исходные данные сохранены')
       continue
     else:continue
    total=sum(t['files'][i]['length'] for i in requested['wanted']);completed=sum(t['fileStats'][i]['bytesCompleted'] for i in requested['wanted'])
    if completed<total:
     speed=t.get('rateDownload',0);eta=round((total-completed)/speed) if speed>0 else None
     report(m,key,'paused' if t.get('status')==0 else 'downloading',transfer_message(t),percent=round(100*completed/max(1,total),1),rate=speed,eta=eta,downloaded=completed,total=total)
     # The deferred "download started" fires only on OBSERVED transfer
     # progress (bytes>0 or rate>0) for this episode's selected files —
     # queue acceptance alone never announces.
     if requested.get('announceStart') and completed>0:
      requested.pop('announceStart',None)
      changed=True
      notifications.emit_episode('download_started',e,key)
     continue
    # The episode's exact wanted files completed — not a whole season pack.
    # A transfer finished between monitor passes is still an observed start
    # (bytes>0): announce it before the completion event, never both skipped.
    if total<=0:continue
    if requested.pop('announceStart',None):
     notifications.emit_episode('download_started',e,key)
     changed=True
    notifications.emit_episode('torrent_complete',e,key)
    if e.get('_upgradeFileId'):
     if not upgrades.still_unwatched(m,e):
      requested['state']='cancelled';changed=True;report(m,key,'cancelled','Улучшение отменено: серия уже просмотрена');continue
     actual=m.api('episode/'+str(e['sonarrId']))
     if (actual.get('episodeFileId')!=e['_upgradeFileId'] or (not e.get('_manualReplace') and not upgrades.replacement_allowed(m,e,actual,requested.get('title',''),requested.get('quality',{})))):
      requested['state']='cancelled';changed=True;report(m,key,'cancelled','Улучшение отменено: файл серии уже изменился');continue
    f=t['files'][requested['video']];raw=t['downloadDir'].rstrip('/')+'/'+clean_file_path(f['name'])
    mp=rt.media_paths()
    if not raw.startswith(mp['downloads']+'/complete/tv/Panel/'):report(m,key,'error','Папка загрузки изменилась; импорт остановлен');continue
    path=mp['sonarr_torrents']+'/'+raw.removeprefix(mp['downloads']+'/');preview=m.api('manualimport?folder='+urllib.parse.quote(path.rsplit('/',1)[0])+'&filterExistingFiles=false');resource=next((x for x in preview if x.get('path')==path),None)
    if not resource:report(m,key,'error','Файл скачан, но Sonarr не распознал его для импорта');continue
    if e.get('_manualReplace') and not requested.get('backupMade'):
     try:
      backup=preserve_replaced_file(m,actual,e);requested.setdefault('replacementCopies',[]).append({'path':backup,'fingerprint':m.fingerprint(backup),'source':False});requested['backupMade']=True;atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
     except UserError as exc:report(m,key,'error',str(exc));continue
    if e.get('_upgradeFileId') and not requested.get('replacementSourcesChecked'):
     requested.setdefault('replacementCopies',[]).extend(replacement_sources(m,e,actual));requested['replacementSourcesChecked']=True;atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)
    imported={'path':path,'seriesId':e['seriesId'],'episodeIds':[e['sonarrId']],'quality':requested['quality'] if e.get('_upgradeFileId') else resource.get('quality') or requested['quality'],'languages':resource.get('languages') or ([] if e.get('_manualSelection') else [{'id':11,'name':'Russian'}]),'releaseGroup':resource.get('releaseGroup') or '', 'indexerFlags':0}
    command=m.api('command','POST',{'name':'ManualImport','files':[imported],'importMode':'copy'});requested['command']=command['id'];requested['importAttempts']=requested.get('importAttempts',0)+1;requested['importAt']=time.time();requested['state']='importing';changed=True;report(m,key,'importing','Серия скачана. Добавляем в Jellyfin через Sonarr')
  if changed:atomic(m.WORKER_STATE/'managed-downloads.json',managed,0o640)

def resume_interrupted(m):
 # An online transfer lives only in this process: after a restart nobody continues it,
 # so put its order back in line at once instead of showing a download that is not running.
 with CACHE_LOCK:
  scheduled=read(m.WORKER_STATE/'scheduled-downloads.json',{})
  managed={x['episode']['id'] for entry in read(m.WORKER_STATE/'managed-downloads.json',{}).values() for x in entry.get('episodes',[]) if x.get('state') not in ('done','cancelled')}
  resumed=0
  for eid,item in scheduled.items():
   if int(eid) in managed or result(m,item['job']).get('state') not in ('downloading','importing'):continue
   item['last']=0;resumed+=1
   report(m,item['job'],'waiting','Загрузка прервана перезапуском службы; повторяем поиск')
  if resumed:atomic(m.WORKER_STATE/'scheduled-downloads.json',scheduled,0o640)
 return resumed

def run(m):
 # The journal (epoch/cursor) must exist before any worker activity so native
 # clients can register against a stable cursor immediately; initialization
 # never requires upstream authentication and never raises into the loop.
 notifications.journal_init()
 for path in (m.STATE/'requests').glob('*.json'):
  status=m.WORKER_STATE/'jobs'/path.name
  if read(status,{}).get('state') in ('queued','running'):status.unlink(missing_ok=True)
 resume_interrupted(m)
 # Watch marks and cancellations keep their own lane so long searches cannot starve them.
 quick_pool=concurrent.futures.ThreadPoolExecutor(max_workers=1);quick_active={};last_sweep=0
 active={};last_refresh=0;last_monitor=0;last_retry=0;last_daily=0;last_observe=0;last_order=0;last_indexer_check=0;last_duplicate=0;last_library_duplicate=0;last_merge=time.time();merge_pool=concurrent.futures.ThreadPoolExecutor(max_workers=1);merge_future=None
 while True:
  now=time.time()
  if now-last_sweep>=3600:
   sweep_state(m,now);last_sweep=now
  for key,future in list(quick_active.items()):
   if future.done():
    try:future.result()
    except Exception:logging.warning('Episode action failed')
    quick_active.pop(key,None)
  if now-last_order>=30:
   studio_order.reconcile(m);last_order=now
  if now-last_duplicate>=60 and 'duplicate-source' not in active and len(set(active.values()))<2:
   active['duplicate-source']=POOL.submit(duplicate_guard.run,m,sys.modules[__name__]);last_duplicate=now
  if now-last_library_duplicate>=900 and 'duplicate-library' not in active and len(set(active.values()))<2:
   active['duplicate-library']=POOL.submit(duplicate_guard.run_library,m,sys.modules[__name__]);last_library_duplicate=now
  if now-last_indexer_check>=60 and 'indexer-health' not in active and len(set(active.values()))<2:
   active['indexer-health']=POOL.submit(recheck_disabled_indexer,m);last_indexer_check=now
  for key,future in list(active.items()):
   if future.done():
    try:future.result()
    except Exception:logging.warning('Episode worker task failed')
    active.pop(key,None)
  if now-last_merge>=60 and (merge_future is None or merge_future.done()):
   merge_future=merge_pool.submit(tracker_merge.run_one,sys.modules[__name__],m);last_merge=now
  # Bounded observer for downloads the panel did not start (Sonarr automatic
  # search / lists / Jellyseerr): read-only Sonarr queue pass, its own slot.
  if now-last_observe>=60 and 'notifications-observe' not in active and len(set(active.values()))<2:
   active['notifications-observe']=POOL.submit(notifications.observe_sonarr,m);last_observe=now
  if now-last_daily>=60 and len(set(active.values()))<2:
   if 'daily-upgrades' not in active and upgrades.due(read(m.WORKER_STATE/'daily-upgrades.json',{})):
    active['daily-upgrades']=POOL.submit(upgrades.run_daily,m,sys.modules[__name__])
   last_daily=now
  if now-last_refresh>=schedule_settings.current()['sync_minutes']*60 and len(set(active.values()))<2:
   active['refresh']=POOL.submit(refresh,m);last_refresh=now
  for path in sorted((m.STATE/'requests').glob('*.json')):
   key=path.stem
   if not re.fullmatch(r'[0-9a-f]{32}',key) or key in active or key in quick_active:continue
   if (m.WORKER_STATE/'jobs'/path.name).exists():continue
   job=read(path,{})
   if set(job)-{'op','episode','selection','created','batch'} or not {'op','episode','selection','created'}<=set(job) or ('batch' in job and (not isinstance(job['batch'],str) or not re.fullmatch(r'[0-9a-f]{32}-[0-9]{1,3}',job['batch']) or job.get('op')!='download' or job.get('selection'))) or job['op'] not in ('refresh','watch','search','download','cancel','watch_all','search_all','watch_season','search_season') or not isinstance(job['episode'],int) or not isinstance(job['selection'],str):report(m,key,'error','Некорректное задание');continue
   if job['selection'] and not re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{20}',job['selection']):report(m,key,'error','Некорректная раздача');continue
   if job.get('batch') and not (m.STATE/'requests'/(job['batch'].rsplit('-',1)[0]+'.ready')).exists() and now-job['created']<60:continue
   cached=read(m.WORKER_STATE/'myshows-episodes.json',{}).get('episodes',{}).get(str(job['episode']),{})
   quick=job['op']=='cancel' or (job['op']=='download' and not job['selection'] and (utcdate(cached.get('airDate')) or 0)>now)
   if quick:process(m,key,job)
   elif job['op'] in QUICK_OPS:quick_active[key]=quick_pool.submit(process,m,key,job)
   elif len(set(active.values()))<2:
    members=[]
    if job.get('batch'):
     for other in (m.STATE/'requests').glob('*.json'):
      child=read(other,{})
      if child.get('batch')==job['batch'] and child.get('op')=='download' and not child.get('selection') and set(child)=={'op','episode','selection','created','batch'} and isinstance(child.get('episode'),int) and other.stem not in active and not (m.WORKER_STATE/'jobs'/other.name).exists():members.append((other.stem,child))
    if members:
     future=POOL.submit(process_batch,m,members)
     for child,_ in members:active[child]=future
    else:active[key]=POOL.submit(process,m,key,job)
  if now-last_monitor>=15:
   try:monitor(m)
   except Exception as exc:logging.warning('Download monitor failed: %s',type(exc).__name__)
   last_monitor=now
  if now-last_retry>=60 and len(set(active.values()))<2:
   with CACHE_LOCK:
    scheduled=read(m.WORKER_STATE/'scheduled-downloads.json',{})
    for eid,item in scheduled.items():
     if now>=item.get('notBefore',0) and now-item['last']>=recovery_settings.current()['search_retry_min']*60 and item['job'] not in active and len(set(active.values()))<2:
      active[item['job']]=POOL.submit(process,m,item['job'],{'op':'download','episode':int(eid),'selection':''});item['last']=now
    if scheduled:atomic(m.WORKER_STATE/'scheduled-downloads.json',scheduled,0o640)
    last_retry=now
  if int(now)%300<2:
   for p in (m.WORKER_STATE/'release-cache').glob('*.json'):
    if now-p.stat().st_mtime>3600:p.unlink(missing_ok=True)
  time.sleep(1)
