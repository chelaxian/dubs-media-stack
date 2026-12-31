import errno,json,os,re,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _dubs_env
import episodes
import studio_order


class OperationsQueueTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name)
        for name in ('state/requests','worker/jobs'):(root/name).mkdir(parents=True)
        self.m=SimpleNamespace(STATE=root/'state',WORKER_STATE=root/'worker')
        self.root=root

    def queue(self,count,op,**extra):
        for number in range(count):
            path=self.m.STATE/'requests'/('%032x'%(len(list((self.m.STATE/'requests').iterdir()))+1))
            path.with_suffix('.json').write_text(json.dumps({'op':op,'episode':number+1,'selection':'','created':time.time(),**extra}))

    def submit(self,op):
        with mock.patch.object(episodes,'atomic'):
            return episodes.submit(self.m,op,'5','')

    def test_watch_mark_is_accepted_while_downloads_fill_the_queue(self):
        self.queue(12,'download')
        with self.assertRaises(episodes.UserError):self.submit('search')
        self.assertTrue(self.submit('watch'))

    def test_bulk_order_does_not_use_up_the_limit(self):
        self.queue(20,'download',batch='a'*32+'-3')
        self.assertTrue(self.submit('download'))

    def test_refused_chown_does_not_fail_the_staging_folder(self):
        folder=self.root/'staging';folder.mkdir()
        with mock.patch.object(episodes.os,'stat',side_effect=[SimpleNamespace(st_gid=1),SimpleNamespace(st_gid=2)]), \
             mock.patch.object(episodes.os,'chown',side_effect=OSError(errno.EPERM,'denied')), \
             mock.patch.object(episodes.os,'chmod') as chmod:
            episodes.share_staging_folder(str(folder),'library')
        chmod.assert_called_once_with(str(folder),0o777)

    def test_restart_requeues_only_orphaned_online_downloads(self):
        jobs={'1':'a'*32,'2':'b'*32,'3':'c'*32}
        (self.m.WORKER_STATE/'scheduled-downloads.json').write_text(json.dumps({e:{'job':j,'last':100} for e,j in jobs.items()}))
        (self.m.WORKER_STATE/'managed-downloads.json').write_text(json.dumps({'h':{'episodes':[{'episode':{'id':2},'state':'downloading'}]}}))
        for eid,state in (('1','downloading'),('2','downloading'),('3','waiting')):
            episodes.report(self.m,jobs[eid],state,'x')
        self.assertEqual(1,episodes.resume_interrupted(self.m))
        saved=json.loads((self.m.WORKER_STATE/'scheduled-downloads.json').read_text())
        self.assertEqual([0,100,100],[saved[e]['last'] for e in ('1','2','3')])
        self.assertEqual('waiting',episodes.result(self.m,jobs['1'])['state'])

    def test_sweep_removes_only_stale_temp_files(self):
        stale=self.m.WORKER_STATE/'.scheduled-public.json.0123456789abcdef'
        fresh=self.m.WORKER_STATE/'.scheduled-public.json.fedcba9876543210'
        state=self.m.WORKER_STATE/'scheduled-public.json'
        for path in (stale,fresh,state):path.write_text('{}')
        os.utime(stale,(time.time()-7200,)*2);os.utime(state,(time.time()-7200,)*2)
        episodes.sweep_state(self.m)
        self.assertEqual([False,True,True],[p.exists() for p in (stale,fresh,state)])


class RussianEvidenceTests(unittest.TestCase):
    def test_known_russian_voice_names_count_only_in_cyrillic_releases(self):
        payload=studio_order.catchall_payload(json.loads((_dubs_env.REPO/'studios.json').read_text()))
        pattern=next(s for s in payload['specifications'] if s['name']=='Russian audio title')['fields'][0]['value']
        self.assertTrue(re.search(pattern,'Прослушка / The Wire / S3E1-12 (2004) BDRip 1080p Fox Crime, Юрий Сербин'))
        self.assertTrue(re.search(pattern,'Прослушка / The Wire [S03] DVDRip 1001cinema'))
        self.assertFalse(re.search(pattern,'The Wire S03 ITA FoxCrime 1080p'))
        self.assertFalse(re.search(pattern,'Прослушка / The Wire [S03] BDRip 1080p'))


if __name__=='__main__':
    unittest.main()
