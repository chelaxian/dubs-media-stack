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
     (self.root/'fetch'/'done'/files[0].name).write_text(json.dumps({'ok':ok,'error':'boom'}));files[0].unlink();return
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
   with self.assertRaises(ValueError):f.run_job(job)

if __name__=='__main__':unittest.main()
