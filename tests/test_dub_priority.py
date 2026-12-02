import json,re,unittest
from types import SimpleNamespace
from unittest.mock import patch
import _dubs_env
import voice_scores,studio_order,upgrades,online_sources,release_details

class DubPriorityTests(unittest.TestCase):
 def setUp(self):
  self.studios=json.loads((_dubs_env.REPO/'studios.json').read_text())
  self.map={s['name']:s['pattern'] for s in self.studios}
  self.official='Дубляж (официальный)'
  self.dub=studio_order.UNCONFIRMED
  self.order=['Дубляж (официальный)','LostFilm','NewStudio',self.dub,'ColdFilm',studio_order.CATCHALL,'Оригинал (субтитры)']
 def matches(self,name,text):return bool(re.search(self.map[name],text))
 def test_dub_recognition(self):
  for title in ['дубляж (официальный)','Дублированный перевод лицензия','Official DUB']:
   self.assertTrue(self.matches(self.official,title),title)
   self.assertFalse(self.matches(self.dub,title),title)
  for title in ['дубляж','неофициальный дубляж лицензия','любительский дубляж лицензия','дубляж лицензия отсутствует','Netflix DUB','Дубляж (неофициальный или без подтверждения)']:
   self.assertFalse(self.matches(self.official,title),title)
   self.assertTrue(self.matches(self.dub,title),title)
 def test_scores_bound(self):
  scores=voice_scores.scores(self.order)
  self.assertEqual(scores[studio_order.CATCHALL],1)
  self.assertEqual(scores['Оригинал (субтитры)'],0)
  for i,name in enumerate(self.order[:-2]):self.assertGreater(scores[name],sum(scores[n] for n in self.order[i+1:])+voice_scores.RU_EVIDENCE_HEADROOM)
  self.assertGreater(scores[self.order[-2]],scores[self.order[-1]])
  self.assertGreater(voice_scores.PERSONAL_BONUS,sum(scores.values()))
  self.assertGreater(-voice_scores.RU_VETO,voice_scores.PERSONAL_BONUS+sum(scores.values())+200)
 def test_old_order_migration_preserves_existing_order(self):
  old=[s['name'] for s in self.studios if s['name']!=self.dub]
  migrated=studio_order.persisted_order(old,self.studios)
  self.assertEqual([x for x in migrated if x!=self.dub],old)
  self.assertEqual(migrated.index(self.dub),migrated.index('NewStudio')+1)
 def test_english_dub_does_not_count_as_russian(self):
  from installer.bootstrap import ru_evidence_regex
  pattern=ru_evidence_regex(self.studios)
  self.assertFalse(re.search(pattern,'Example S01E01 1080p WEB-DL English DUB'))
  self.assertFalse(re.search(pattern,'Example S01E01 1080p WEB-DL English official DUB'))
  self.assertTrue(re.search(pattern,'Example S01E01 1080p WEB-DL RUS DUB'))
  self.assertTrue(re.search(pattern,'Пример S01E01 дубляж'))
 def test_other_russian_does_not_match_dubbing(self):
  self.assertFalse(self.matches(studio_order.CATCHALL,'RUS DUB'))
  self.assertFalse(self.matches(studio_order.CATCHALL,'RUS дубляж'))
  self.assertTrue(self.matches(studio_order.CATCHALL,'RUS some unknown translation'))
 def test_fresh_install_default_priority(self):
  from installer.bootstrap import default_studio_order
  order=default_studio_order(self.studios)
  self.assertEqual(order[0],self.official)
  self.assertEqual(order[order.index('Viruse Project')-2:order.index('Viruse Project')+3],
                   ['TVOЁ','TVShows','Viruse Project','NewStudio',self.dub])
  self.assertEqual(order[order.index('ColdFilm')-2:order.index('ColdFilm')+2],
                   ['Syncmer','Jaskier','ColdFilm','Octopus'])
  self.assertEqual(order[-2:],[studio_order.CATCHALL,'Оригинал (субтитры)'])
 def test_tracker_description(self):
  for value,expected in [('Дубляж (официальный)',self.official),('Дубляж (неофициальный или без подтверждения)',self.dub)]:
   x=release_details.extract('<p>Перевод: '+value+'</p>',self.studios)
   self.assertIn(expected,x['voices'])
 def test_tracker_generic_english_dub_does_not_create_russian_evidence(self):
  x=release_details.extract('<p>Audio: English DUB</p>',self.studios)
  self.assertFalse(x['russian'])
  self.assertNotIn(self.dub,x['voices'])
  x=release_details.extract('<p>Audio: English официальный дубляж</p>',self.studios)
  self.assertFalse(x['russian'])
  self.assertNotIn(self.official,x['voices'])
  x=release_details.extract('<p>Audio: Russian DUB</p>',self.studios)
  self.assertTrue(x['russian'])
  self.assertIn(self.dub,x['voices'])
 def test_original_subtitles_do_not_prove_russian_audio(self):
  x=release_details.extract('<p>Audio: Original subtitles</p>',self.studios)
  self.assertFalse(x['russian'])
  self.assertIn('Оригинал (субтитры)',x['voices'])
 def test_installer_migrates_or_rejects_ambiguous_clones(self):
  from installer import bootstrap as b
  arr=b.Arr('sonarr','http://example.invalid','unused')
  profile={'id':9,'name':'Сериал / база 7 / LostFilm / только','minFormatScore':1000001,
           'formatItems':[{'format':2,'name':'Выбор сериала — LostFilm','score':1000000},
                          {'format':3,'name':'Озвучка 02 — LostFilm','score':100}]}
  updates=[]
  def call(path,method='GET',data=None):
   if method=='GET':return [profile]
   updates.append(data);return data
  arr.call=call
  arr.refresh_profile_clones(7,{'Озвучка 02 — LostFilm':32},'veto')
  self.assertEqual(updates[0]['minFormatScore'],b.CLONE_BONUS+1)
  self.assertEqual(updates[0]['formatItems'][0]['score'],b.CLONE_BONUS)
  profile['formatItems'][0]['score']=0;updates.clear()
  with self.assertRaises(b.ArrError):arr.refresh_profile_clones(7,{},'veto')
  self.assertFalse(updates)
 def test_online_and_upgrade_selection(self):
  m=SimpleNamespace(STUDIOS=self.studios,load=lambda *a:{})
  indices=[next(i for i,s in enumerate(self.studios) if s['name']==n) for n in self.order]
  with patch.object(studio_order,'indices',return_value=indices):
   self.assertEqual(upgrades.voice_rank(m,1,'LostFilm дубляж'),1)
   self.assertEqual(online_sources.voice_choice(m,1,'Дубляж (неофициальный или без подтверждения)'),3)
   m.load=lambda *a:{'1':{'studio':'ColdFilm','mode':'strict'}}
   self.assertEqual(upgrades.voice_rank(m,1,'ColdFilm LostFilm'),0)
   self.assertIsNone(upgrades.voice_rank(m,1,'LostFilm дубляж'))
   m.load=lambda *a:{'1':{'studio':'Оригинал (субтитры)','mode':'strict'}}
   self.assertEqual(online_sources.voice_choice(m,1,'Оригинал (+субтитры)'),0)
   self.assertIsNone(online_sources.voice_choice(m,1,'LostFilm'))
