import errno,json,os,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _dubs_env  # noqa: F401
import episodes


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

    def test_sweep_removes_only_stale_temp_files(self):
        stale=self.m.WORKER_STATE/'.scheduled-public.json.0123456789abcdef'
        fresh=self.m.WORKER_STATE/'.scheduled-public.json.fedcba9876543210'
        state=self.m.WORKER_STATE/'scheduled-public.json'
        for path in (stale,fresh,state):path.write_text('{}')
        os.utime(stale,(time.time()-7200,)*2);os.utime(state,(time.time()-7200,)*2)
        episodes.sweep_state(self.m)
        self.assertEqual([False,True,True],[p.exists() for p in (stale,fresh,state)])


if __name__=='__main__':
    unittest.main()
