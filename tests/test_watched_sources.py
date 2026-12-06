import json, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch
import _dubs_env
import episodes
import watched_sources as ws

class WatchedSourcesTests(unittest.TestCase):
 def test_number_rejects_multiepisode_and_ambiguous_names(self):
  for name in ['Show.S01E01E02.mkv','Show.S01E01-02.mkv','Show.S01E01.S01E02.mkv','Movie.mkv']:
   self.assertIsNone(ws._number(name),name)
  self.assertEqual(ws._number('Show S01 E01.mkv'),(1,1))
 def test_only_confirmed_watched_files_and_empty_terminal_directories(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)/'torrent'; panel=root/'complete/tv/Panel'; job='a'*32; current=panel/job; current.mkdir(parents=True)
   paths=[current/'Show.S01E01.mkv.part',current/'Show.S01E02.mkv.part',current/'Show.S01E01E02.mkv.part']
   for p in paths:p.write_bytes(b'123')
   old=panel/('b'*32);(old/'empty').mkdir(parents=True)
   torrent={'id':4,'hashString':'c'*40,'status':0,'downloadDir':'/downloads/complete/tv/Panel/'+job,'files':[{'name':p.name.removesuffix('.part')} for p in paths],'fileStats':[{'wanted':True}]*3}
   member={'job':job,'state':'done','video':0,'episode':{'seriesId':7,'showId':70,'season':1,'number':1}}
   managed={'c'*40:{'episodes':[member]},'d'*40:{'episodes':[{'job':'b'*32,'state':'done'}]}}
   worker=Path(d)/'worker';worker.mkdir();(worker/'managed-downloads.json').write_text(json.dumps(managed));calls=[]
   def rpc(method,args):
    calls.append((method,args));return {'torrents':[torrent]} if method=='torrent-get' else {}
   def safe(p,root):
    p=Path(p);p.relative_to(root)
    if p.is_symlink():raise ValueError('link')
    return p
   def fp(p):
    s=p.stat();return [s.st_dev,s.st_ino,s.st_size]
   def unlink(p,expected):
    self.assertEqual(fp(p),expected);p.unlink()
   m=types.SimpleNamespace(episodes=episodes,WORKER_STATE=worker,trpc=rpc,safe_path=safe,fingerprint=fp,unlink_media=unlink)
   mp={'torrent_host':str(root),'downloads':'/downloads'}
   with patch.object(ws.rt,'media_paths',return_value=mp):
    result=ws.clean(m,{7:{'show_id':70,'episodes':{(1,1)}}})
   self.assertFalse(paths[0].exists());self.assertTrue(paths[1].exists());self.assertTrue(paths[2].exists());self.assertFalse(old.exists())
   self.assertIn(('torrent-set',{'ids':[4],'files-unwanted':[0]}),calls);self.assertEqual(len(result['files']),1)
 def test_last_selected_file_is_not_verified_or_restarted(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)/'torrent'; job='a'*32; folder=root/'complete/tv/Panel'/job;folder.mkdir(parents=True)
   video=folder/'Show.S01E01.mkv';video.write_bytes(b'1')
   torrent={'id':4,'hashString':'c'*40,'status':4,'downloadDir':'/downloads/complete/tv/Panel/'+job,'files':[{'name':video.name}],'fileStats':[{'wanted':True}]}
   worker=Path(d)/'worker';worker.mkdir();(worker/'managed-downloads.json').write_text(json.dumps({'c'*40:{'episodes':[{'job':job,'state':'done','video':0,'episode':{'seriesId':7,'showId':70,'season':1,'number':1}}]}}));calls=[]
   def rpc(method,args):
    calls.append(method);return {'torrents':[torrent]} if method=='torrent-get' else {}
   def fp(p):
    st=p.stat();return [st.st_dev,st.st_ino,st.st_size]
   m=types.SimpleNamespace(episodes=episodes,WORKER_STATE=worker,trpc=rpc,safe_path=lambda p,r:Path(p),fingerprint=fp,unlink_media=lambda p,expected:p.unlink())
   with patch.object(ws.rt,'media_paths',return_value={'torrent_host':str(root),'downloads':'/downloads'}):
    ws.clean(m,{7:{'show_id':70,'episodes':{(1,1)}}})
   self.assertEqual(calls,['torrent-get','torrent-stop','torrent-set']);self.assertFalse(video.exists())
 def test_wrong_identity_skips_and_live_job_directories_are_preserved(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)/'torrent'; panel=root/'complete/tv/Panel';job='a'*32; folder=panel/job;folder.mkdir(parents=True)
   p=folder/'Show.S01E01.mkv';p.write_bytes(b'1');other=panel/('b'*32);other.mkdir()
   torrent={'id':1,'hashString':'c'*40,'status':0,'downloadDir':'/downloads/complete/tv/Panel/'+job,'files':[{'name':p.name}],'fileStats':[{'wanted':True}]}
   worker=Path(d)/'worker';worker.mkdir();(worker/'managed-downloads.json').write_text(json.dumps({'c'*40:{'episodes':[{'job':job,'state':'done','video':0,'episode':{'seriesId':7,'showId':70}}]},'e'*40:{'episodes':[{'job':'b'*32,'state':'downloading'}]}}))
   m=types.SimpleNamespace(episodes=episodes,WORKER_STATE=worker,trpc=lambda *a:{'torrents':[torrent]})
   with patch.object(ws.rt,'media_paths',return_value={'torrent_host':str(root),'downloads':'/downloads'}):
    ws.clean(m,{7:{'show_id':71,'episodes':{(1,1)}}})
   self.assertTrue(p.exists());self.assertTrue(other.exists())
if __name__=='__main__':unittest.main()
