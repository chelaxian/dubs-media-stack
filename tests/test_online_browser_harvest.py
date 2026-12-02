import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import _dubs_env
import online_browser
import online_fetcher


class HarvestTests(unittest.TestCase):
 def test_ignores_failed_and_foreign_segments(self):
  with tempfile.TemporaryDirectory() as d:
   out=Path(d);harvest=online_browser.Harvest(out,'1');harvest.active=True
   def response(base,name,status=200,body=b'data'):
    return SimpleNamespace(url='https://cdn.example/0/'+base+'/'+name,status=status,body=lambda:body)
   harvest.response(response('abc','index-f1-v1-a1.m3u8',403))
   harvest.response(response('abc','seg-1-f1-v1-a1.m4s'))
   self.assertEqual(harvest.segs,{})
   harvest.response(response('abc','index-f1-v1-a1.m3u8',200,b'#EXTM3U\n#EXTINF:4,\nsegment\n'))
   harvest.response(response('other','seg-1-f1-v1-a1.m4s'))
   harvest.response(response('abc','seg-1-f1-v1-a1.m4s',403))
   self.assertEqual(harvest.segs,{})
   harvest.response(response('abc','seg-1-f1-v1-a1.m4s'))
   self.assertEqual((out/'seg-1.m4s').read_bytes(),b'data')
   harvest.response(response('other','index-f1-v1-a1.m3u8'))
   self.assertTrue(harvest.changed)

 def test_selected_height_does_not_fall_back_to_lower_quality(self):
  class Frame:
   def evaluate(self,script,args):
    selector,prefix=args
    if selector=='[data-allplay="quality"]':return '1080p' if prefix=='1080p' else ''
    return prefix
  page=SimpleNamespace(wait_for_timeout=lambda _:None)
  self.assertEqual(online_browser.select_quality(page,Frame(),2160),0)
  self.assertEqual(online_browser.select_quality(page,Frame(),1080),1080)

 def test_assemble_rejects_missing_segments(self):
  with tempfile.TemporaryDirectory() as d:
   out=Path(d);(out/'init.mp4').write_bytes(b'init')
   (out/'index.m3u8').write_text('#EXTM3U\n#EXTINF:4,\nseg-1\n#EXTINF:4,\nseg-2\n')
   (out/'seg-1.m4s').write_bytes(b'data')
   with self.assertRaisesRegex(RuntimeError,'1 из 2'):
    online_fetcher.assemble(out,str(out/'result.mkv'))
   self.assertFalse((out/'result.mkv').exists())
