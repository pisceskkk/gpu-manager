import copy, tempfile, threading, unittest
from unittest.mock import Mock, patch
from gpumanager.scheduler import Scheduler, Conflict, TERMINAL
from gpumanager.server import App
from gpumanager.runner import Runner
from gpumanager.storage import Store
NOW=1800000000
class ReservationHistoryTests(unittest.TestCase):
    def app(self):
        a=App.__new__(App); a.lock=threading.RLock(); a.scheduler=Scheduler()
        a.store=Mock(); a.store.user.return_value={'disabled':False}; a.audit=Mock()
        return a
    def test_terminal_records_reject_all_control_and_edits(self):
        for kind in ('human','agent'):
            for status in TERMINAL:
                a=self.app()
                r=(a.scheduler.human('alice',1,NOW,NOW+3600,True,'history',NOW) if kind=='human'
                   else a.scheduler.agent('alice',1,600,'history',NOW))
                r['status']=status; before=copy.deepcopy(a.scheduler.leases)
                for role in ('user','admin','initial_admin'):
                    user={'id':'alice','role':role}
                    with patch('gpumanager.server.time.time',return_value=NOW):
                        for action in ('cancel','complete','exclusive','share','block','evict'):
                            with self.assertRaises(Conflict): a.control(user,r['id'],action)
                        with self.assertRaises(Conflict): a.human_form(user,{},False,r['id'])
                    runner=Runner.__new__(Runner); runner.scheduler=a.scheduler
                    with self.assertRaises(ValueError): runner.submit(r,'/home/alice/work','true',NOW)
                a.scheduler.tick(NOW+10,[])
                self.assertEqual(a.scheduler.leases,before)
                a.store.save.assert_not_called()
    def test_elapsed_deadline_and_revocation_are_readonly_before_scan(self):
        for revoke in (False,True):
            a=self.app(); r=a.scheduler.human('alice',1,NOW,NOW+3600,True,'history',NOW)
            if revoke: r['revoke_at']=NOW+1
            now=NOW+2 if revoke else NOW+3601
            before=copy.deepcopy(r)
            with patch('gpumanager.server.time.time',return_value=now):
                with self.assertRaises(Conflict): a.control({'id':'alice','role':'user'},r['id'],'share')
                with self.assertRaises(Conflict): a.human_form({'id':'alice','role':'user'},{},False,r['id'])
            self.assertEqual(r,before)
    def test_history_survives_save_reload_and_runner_scan(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d+'/history.sqlite3'); s=Scheduler()
            h=s.human('alice',1,NOW,NOW+1800,True,'human history',NOW,[0])
            a=s.agent('bob',1,60,'agent history',NOW); s.tick(NOW,[])
            s.control(a['id'],'complete',NOW+10); s.tick(NOW+1800,[])
            self.assertEqual(h['ended_at'],NOW+1800); self.assertEqual(a['ended_at'],NOW+10)
            store.save(s.leases); snapshot=copy.deepcopy(s.leases)
            restored=Scheduler(8,store.load()); runner=Runner(store,restored)
            with patch.object(runner,'inspect_containers'): runner.tick(NOW+1900)
            restored.tick(NOW+1900,[])
            self.assertEqual(restored.leases,snapshot); store.db.close()
    def test_public_history_not_truncated_and_is_redacted(self):
        a=self.app(); r=a.scheduler.human('alice',1,NOW,NOW+1800,True,'private',NOW)
        r['status']='completed'; a.scheduler.leases=[dict(r,id=str(i)) for i in range(1601)]
        result=a.public_leases({'id':'bob','role':'user'})
        self.assertEqual(len(result),1601)
        self.assertTrue(all(x['readonly'] and x['purpose']=='' for x in result))
    def test_legacy_external_retired_once_without_blocking(self):
        s=Scheduler(); r=s.new('root','human','legacy',NOW)
        r.update(id='root-external',external=True,status='active',cards=list(range(8)),start=NOW,end=NOW+300,exclusive=True)
        s.leases.append(r); s.retire_external(NOW+1); before=copy.deepcopy(r)
        s.retire_external(NOW+2); self.assertEqual(r,before)
        self.assertEqual(s.agent('alice',8,60,'new',NOW+2)['start'],NOW+2)
