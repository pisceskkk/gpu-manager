import copy,threading,unittest
from unittest.mock import Mock,patch
from gpumanager.server import App
from gpumanager.scheduler import Scheduler,Conflict
NOW=1800000000
class HumanFormTests(unittest.TestCase):
 def app(self):
  a=App.__new__(App);a.lock=threading.RLock();a.scheduler=Scheduler();a.store=Mock();a.store.user.return_value={'disabled':False};a.audit=Mock();return a
 def body(self): return dict(start=NOW,end=NOW+3600,count=2,exclusive=True,purpose='test',cards=[0,1])
 def test_preview_does_not_reserve(self):
  a=self.app()
  with patch('gpumanager.server.time.time',return_value=NOW): self.assertTrue(a.human_form({'id':'a','role':'user'},self.body(),True)['available'])
  self.assertEqual(a.scheduler.leases,[]);a.store.save.assert_not_called()
 def test_conflicting_edit_keeps_original(self):
  a=self.app();r=a.scheduler.human('a',2,NOW,NOW+3600,True,'',NOW,[0,1]);a.scheduler.human('b',2,NOW,NOW+3600,True,'',NOW,[2,3]);before=copy.deepcopy(a.scheduler.leases)
  with patch('gpumanager.server.time.time',return_value=NOW),self.assertRaises(Conflict):a.human_form({'id':'a','role':'user'},{**self.body(),'cards':[2,3]},False,r['id'])
  self.assertEqual(a.scheduler.leases,before)
 def test_edit_preserves_identity(self):
  a=self.app();r=a.scheduler.human('a',2,NOW,NOW+3600,True,'',NOW,[0,1])
  with patch('gpumanager.server.time.time',return_value=NOW+120):result=a.human_form({'id':'a','role':'user'},{**self.body(),'end':NOW+7200},False,r['id'])
  self.assertEqual(result['reservation']['id'],r['id']);self.assertEqual(len(a.scheduler.leases),1);self.assertEqual(a.scheduler.leases[0]['end'],NOW+7200)
 def test_other_user_cannot_edit(self):
  a=self.app();r=a.scheduler.human('a',2,NOW,NOW+3600,True,'',NOW,[0,1])
  with self.assertRaises(Conflict):a.human_form({'id':'b','role':'user'},self.body(),False,r['id'])
