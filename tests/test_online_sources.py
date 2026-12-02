import json, os, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch
import _dubs_env
import online_sources as o

STUDIOS=[{'name':'LostFilm','pattern':r'(?i)lost[ ._-]*film'},{'name':'Кураж-Бамбей','pattern':r'(?i)кураж|kuraj'},{'name':'Другая русская озвучка','pattern':'.^'}]

class Env(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
  self.p=patch.object(o.rt,'state_root',return_value=self.root);self.p.start()
  self.w=patch.object(o.rt,'worker_root',return_value=self.root);self.w.start()
 def tearDown(self):self.p.stop();self.w.stop();self.tmp.cleanup()

class SettingsTests(Env):
 def test_disabled_by_default_and_password_never_public(self):
  self.assertFalse(o.active())
  o.save({'enabled':True,'providers':{'hdrezka':{'enabled':True,'login':'a@b.c','password':'secret'}}})
  self.assertTrue(o.active());self.assertNotIn('secret',json.dumps(o.public()));self.assertTrue(o.public()['providers']['hdrezka']['hasPassword'])
 def test_empty_password_keeps_old_and_proxy_is_operator_only(self):
  (self.root/o.NAME).write_text(json.dumps({'enabled':True,'providers':{'kinogo':{'enabled':True,'login':'u','password':'old','proxy':'http://p:1'}}}))
  o.save({'enabled':True,'providers':{'kinogo':{'enabled':True,'login':'u2','password':'','proxy':'http://evil:9'}}})
  k=o.current()['providers']['kinogo'];self.assertEqual((k['password'],k['proxy'],k['login']),('old','http://p:1','u2'))

class VoiceTests(Env):
 def m(self,pref):
  return types.SimpleNamespace(STUDIOS=STUDIOS,load=lambda n,d:{'7':pref})
 def test_priority_and_strict_and_original_and_ukrainian(self):
  with patch.object(o.rt,'resolve_studio',side_effect=lambda s,v:next((i for i,x in enumerate(s) if x['name']==v),None)):
   m=self.m({'studio':'Кураж-Бамбей','mode':'fallback'})
   self.assertEqual(o.voice_choice(m,7,'Kuraj-Bambey'),0);self.assertGreater(o.voice_choice(m,7,'LostFilm'),0)
   self.assertIsNone(o.voice_choice(m,7,'Украинский многоголосый'));self.assertIsNone(o.voice_choice(m,7,'Оригинал (English)'))
   strict=self.m({'studio':'LostFilm','mode':'strict'});self.assertIsNone(o.voice_choice(strict,7,'TVShows'));self.assertEqual(o.voice_choice(strict,7,'LostFilm'),0)
   orig=self.m({'studio':'Оригинал','mode':'strict'});self.assertEqual(o.voice_choice(orig,7,'Оригинал (English)'),0);self.assertIsNone(o.voice_choice(orig,7,'LostFilm'))

class KinogoCandidateTests(VoiceTests):
 def test_selected_voice_is_first_audio_and_original_is_excluded(self):
  m=self.m({'studio':'Кураж-Бамбей','mode':'strict'})
  stream={'height':1080,'label':'1080p','urls':['https://cdn.example/master'],'video':'https://cdn.example/video','audio':[('LostFilm','lost'),('Kuraj-Bambey','kuraj'),('English Original','original')],'names':['LostFilm','Kuraj-Bambey','English Original']}
  provider=types.SimpleNamespace(login=lambda:None,search=lambda titles,year:['page'],streams=lambda page,season,episode:[stream])
  config={'enabled':True,'providers':{'hdrezka':{'enabled':False},'kinogo':{'enabled':True,'login':'a','password':'b','proxy':'http://proxy.example:1234'}}}
  with patch.object(o,'current',return_value=config),patch.object(o,'Kinogo',return_value=provider),patch.object(o,'browser_ready',return_value=False),patch.object(o.rt,'resolve_studio',side_effect=lambda s,v:next((i for i,x in enumerate(s) if x['name']==v),None)):
   found,_=o.find(m,{'title':'Сериал','year':2024},{'seriesId':7,'season':1,'number':1})
  self.assertEqual(found[0]['voice'],'Kuraj-Bambey');self.assertEqual(found[0]['audio'],[('Kuraj-Bambey','kuraj')]);self.assertEqual(found[0]['proxy'],'http://proxy.example:1234')

class RezkaParseTests(unittest.TestCase):
 def test_streams_parse_labels_mirrors_and_skip_low_quality_sorting(self):
  r=o.Rezka({'login':'a','password':'b'})
  url='[360p]https://a/x.mp4:hls:manifest.m3u8 or https://b/x.mp4,[1080p]https://a/y.mp4 or https://b/y.mp4:hls:manifest.m3u8,[<span>1080p Ultra</span>]https://a/z.mp4'
  with patch.object(r,'ajax',return_value={'success':True,'url':url}):
   s=r.streams('1','2',1,1)
  self.assertEqual([x['height'] for x in s],[360,1080,1080]);self.assertTrue(s[2]['premium']);self.assertTrue(s[1]['urls'][0].endswith('.m3u8'))
  with patch.object(r,'ajax',return_value={'success':False}):self.assertEqual(r.streams('1','2',1,1),[])

class FetchQueueTests(Env):
 def test_fetch_waits_for_fetcher_result_and_raises_errors(self):
  import threading,time
  real=time.sleep
  def answer(ok):
   q=self.root/'fetch'/'queue'
   for _ in range(100):
    files=list(q.glob('*.json'))
    if files:
     job=json.loads(files[0].read_text());self.assertEqual(job['urls'],['https://x/y']);(self.root/'fetch'/'done').mkdir(parents=True,exist_ok=True)
     done=self.root/'fetch'/'done'/files[0].name;tmp=done.with_suffix('.tmp');tmp.write_text(json.dumps({'ok':ok,'error':'boom'}));tmp.replace(done);files[0].unlink();return
    real(.02)
  with patch.object(o.time,'sleep',lambda s:real(.01)):
   t=threading.Thread(target=answer,args=(True,));t.start();self.assertEqual(o.fetch({'provider':'hdrezka','urls':['https://x/y']},'/d.mkv'),'/d.mkv');t.join()
   t=threading.Thread(target=answer,args=(False,));t.start()
   with self.assertRaises(RuntimeError):o.fetch({'provider':'hdrezka','urls':['https://x/y']},'/d.mkv')
   t.join()

class FetcherGuardTests(Env):
 def test_fetcher_rejects_paths_outside_panel_tree_and_non_https(self):
  import online_fetcher as f
  job=self.root/('%s.json'%('a'*32))
  for body in ({'provider':'hdrezka','urls':['https://x/y'],'dest':'/etc/passwd.mkv'},{'provider':'hdrezka','urls':['http://x/y'],'dest':'/mnt/torrent/complete/tv/Panel/%s/a.mkv'%('b'*32)},{'provider':'hdrezka','urls':['file:///etc/passwd'],'dest':'/mnt/torrent/complete/tv/Panel/%s/a.mkv'%('b'*32)}):
   job.write_text(json.dumps(body));self.assertFalse(f.run_job(job) is True) if False else None
   try:res=f.run_job(job)
   except ValueError:continue
   self.assertFalse(res['ok'])

class Kinogo4kTests(Env):
 PAGE='<a data-src="https://player.example/?t=1" data-tab="3"></a><link rel="canonical" href="https://kinogomy.net/drama/1-x.html">'
 def _kg(self,html):
  k=o.Kinogo.__new__(o.Kinogo);k.s=types.SimpleNamespace(get=lambda *a,**kw:types.SimpleNamespace(text=html));return k
 def test_streams4k_parses_voices_and_skips_directors_cut(self):
  fl=json.dumps({'type':'serial','all':{'1':{'2':{'t1':{'id':10,'id_translation':1,'translation':'TVShows','uhd':True},'t2':{'id':11,'id_translation':2,'translation':'Coldfilm','uhd':False},'t3':{'id':12,'id_translation':3,'translation':'DC','directors_cut':True}}}}})
  out=self._kg("const fileList = JSON.parse('%s');"%fl.replace('/','\\/')).streams4k(self.PAGE,1,2)
  self.assertEqual([(s['name'],s['uhd'],s['mid']) for s in out],[('TVShows',True,10),('Coldfilm',False,11)])
 def test_streams4k_without_player_or_json_is_empty(self):
  self.assertEqual(self._kg('').streams4k('<html>',1,1),[])
  self.assertEqual(self._kg('no list').streams4k(self.PAGE,1,1),[])
 def test_download_rejects_truncated_result(self):
  dest=str(self.root/'a.mkv')
  def fake_run(cmd,**kw):
   Path(cmd[-1]).write_bytes(b'x'*(21*1024*1024));return types.SimpleNamespace(returncode=0)
  with patch.object(o,'_duration',side_effect=lambda p,h=None,pr=None:3000.0 if h is not None else 600.0),patch.object(o.subprocess,'run',side_effect=fake_run):
   with self.assertRaises(RuntimeError):o.download({'provider':'kinogo','urls':['https://m.example/a.m3u8'],'proxy':''},dest)
  self.assertFalse(os.path.exists(dest))
 def test_download_accepts_full_result(self):
  dest=str(self.root/'b.mkv')
  def fake_run(cmd,**kw):
   Path(cmd[-1]).write_bytes(b'x'*(21*1024*1024));return types.SimpleNamespace(returncode=0)
  with patch.object(o,'_duration',side_effect=lambda p,h=None,pr=None:3000.0),patch.object(o.subprocess,'run',side_effect=fake_run):
   self.assertEqual(o.download({'provider':'kinogo','urls':['https://m.example/a.m3u8'],'proxy':''},dest),dest)
 def test_player_job_must_target_kinogo_host(self):
  import online_fetcher as f
  job=self.root/('%s.json'%('c'*32))
  job.write_text(json.dumps({'provider':'kinogo','urls':[],'dest':'/mnt/torrent/complete/tv/Panel/%s/a.mkv'%('d'*32),'player':{'player':'https://p.example/','host':'https://evil.example/x.html','season':1,'episode':1,'mid':1,'tid':1}}))
  self.assertFalse(f.run_job(job)['ok'])

class HlsTests(unittest.TestCase):
 def test_segment_retries_truncation_and_returns_complete_data(self):
  import online_hls as h
  short=types.SimpleNamespace(content=b'ab',headers={'Content-Length':'4'})
  complete=types.SimpleNamespace(content=b'abcd',headers={'Content-Length':'4'})
  with patch.object(h,'_get',side_effect=[short,complete]) as get, patch.object(h.time,'sleep'):
   self.assertEqual(h._segment(None,'https://cdn.example/segment',{},None),b'abcd')
  self.assertEqual(get.call_count,2)
 def test_segment_propagates_expired_token_without_retry(self):
  import online_hls as h
  with patch.object(h,'_get',side_effect=h.Expired('expired')) as get, patch.object(h.time,'sleep') as sleep:
   with self.assertRaises(h.Expired):h._segment(None,'https://cdn.example/segment',{},None)
  self.assertEqual(get.call_count,1);sleep.assert_not_called()
 def test_parse_playlist_reads_init_and_durations(self):
  import online_hls as h
  txt='\n'.join(['#EXTM3U','#EXT-X-MAP:URI="init.mp4"','#EXTINF:4.0,','seg-1.m4s','#EXTINF:3.5,','seg-2.m4s','#EXT-X-ENDLIST'])
  init,segs=h.parse_playlist(txt,'https://c.example/a/index.m3u8')
  self.assertEqual(init,'https://c.example/a/init.mp4')
  self.assertEqual(segs,[('https://c.example/a/seg-1.m4s',4.0),('https://c.example/a/seg-2.m4s',3.5)])
 def test_pick_falls_back_to_next_mirror_and_proxy(self):
  import online_hls as h
  calls=[]
  def fake(sess,url,hdr,route):
   calls.append((url,route))
   if url.endswith('/bad') or (url.endswith('/geo') and route is None):raise h.Expired(url)
   return None,[('s',1.0)]
  with patch.object(h,'load_playlist',side_effect=fake):
   lv,route,_,segs=h._pick(None,[(1080,'https://m.example/bad'),(1080,'https://m.example/geo')],{},'http://proxy:1',None)
  self.assertEqual((lv,route),(1080,'http://proxy:1'));self.assertEqual(len(segs),1)
 def test_run_resolves_through_alternate_route_when_direct_browser_fails(self):
  import online_hls as h
  calls=[]
  def resolve(use_proxy):
   calls.append(use_proxy)
   if not use_proxy:raise RuntimeError('direct browser unavailable')
   return {'candidates':[(2160,'https://cdn.example/master')],'headers':{},'route':'http://proxy:1'}
  with tempfile.TemporaryDirectory() as tmp, patch.object(h,'_pick',side_effect=RuntimeError('stop')), patch.object(h.time,'sleep'):
   with self.assertRaises(RuntimeError):h.run(resolve,str(Path(tmp)/'video.mkv'),proxy='http://proxy:1')
  self.assertEqual(calls[:2],[False,True])
 def test_browser_resolution_retries_after_transient_failures(self):
  import online_hls as h
  calls=[]
  def resolve(route):
   calls.append(route)
   if len(calls)<3:raise RuntimeError('player temporarily unavailable')
   return {'candidates':[(2160,'https://cdn.example/master')],'headers':{},'route':None}
  with tempfile.TemporaryDirectory() as tmp, patch.object(h,'_pick',side_effect=RuntimeError('stop')), patch.object(h.time,'sleep') as sleep:
   with self.assertRaises(RuntimeError):h.run(resolve,str(Path(tmp)/'video.mkv'),proxy='http://proxy:1')
  self.assertEqual(calls[:3],[False,True,False])
  self.assertTrue(sleep.called)
 def test_pick_uses_only_route_that_issued_link(self):
  import online_hls as h
  calls=[]
  def fake(sess,url,hdr,route):
   calls.append(route);raise h.Expired(url)
  with patch.object(h,'load_playlist',side_effect=fake):
   with self.assertRaises(RuntimeError):h._pick(None,[(2160,'https://cdn.example/master')],{},'http://proxy:1',None,route_only=True)
  self.assertEqual(calls,['http://proxy:1'])
 def test_pick_respects_fixed_level(self):
  import online_hls as h
  with patch.object(h,'load_playlist',return_value=(None,[('s',1.0)])):
   with self.assertRaises(RuntimeError):h._pick(None,[(1080,'https://m.example/x')],{},'',720)


if __name__=='__main__':unittest.main()
