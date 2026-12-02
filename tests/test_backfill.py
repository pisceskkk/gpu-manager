import copy
import threading
import unittest
from unittest.mock import Mock,patch
from gpumanager.scheduler import Scheduler,Conflict
from gpumanager.server import App,tools_schema

NOW=1800000000


class BackfillTests(unittest.TestCase):
    def fixture(self):
        s=Scheduler()
        s.agent('a',4,2400,'running',NOW)
        s.tick(NOW,[])
        head=s.agent('b',8,3600,'waiting',NOW)
        app=App.__new__(App)
        app.scheduler=s; app.lock=threading.RLock()
        app.sample={'at':NOW,'processes':[]}
        app.runner=Mock(); app.runner.validate.return_value='/home/c/work'
        app.save=Mock(); app.audit=Mock()
        return app,head

    def test_window_respects_earlier_queue_and_is_read_only(self):
        app,head=self.fixture(); before=copy.deepcopy(app.scheduler.leases)
        result=app.backfill(NOW)
        self.assertEqual(result['available_count'],4)
        option=next(o for o in result['options'] if o['count']==4)
        self.assertEqual(option['cards'],[4,5,6,7])
        self.assertEqual(option['max_expected_seconds'],2400)
        self.assertEqual(option['max_total_seconds'],2400)
        self.assertEqual(option['blocking_reservation'],head['id'])
        self.assertEqual(app.scheduler.leases,before)

    def test_root_external_processes_do_not_exclude_cards(self):
        app,_=self.fixture(); app.sample['processes']=[{'gpu':4,'uid':0}]
        result=app.backfill(NOW)
        self.assertEqual(result['available_count'],4)
        self.assertTrue(any(4 in o['cards'] for o in result['options']))

    def test_unreserved_users_and_home_paths_do_not_block(self):
        app,_=self.fixture()
        app.sample['processes']=[{'gpu':4,'uid':1001,'pid':91,'cwd':'/home/other/work'},
                                 {'gpu':5,'uid':1002,'pid':92,'cwd':'/root/work'},
                                 {'gpu':6,'uid':None,'pid':93,'cwd':'/home/root/work'}]
        self.assertEqual(app.backfill(NOW)['available_count'],4)

    def test_reserved_shared_human_process_blocks_its_card(self):
        app,_=self.fixture()
        app.scheduler.human('h',1,NOW,NOW+1800,False,'',NOW,[4])
        app.sample['processes']=[{'gpu':4,'uid':1001,'pid':91,'cwd':'/home/h/work'}]
        self.assertNotIn(4,app.backfill(NOW)['available_cards'])

    def test_stale_or_failed_sample_refused(self):
        app,_=self.fixture()
        with self.assertRaises(Conflict): app.backfill(NOW+16)
        app.sample['error']='failed'
        with self.assertRaises(Conflict): app.backfill(NOW)

    def test_immediate_caps_grace_and_preserves_head(self):
        app,head=self.fixture()
        with patch('gpumanager.server.time.time',return_value=NOW):
            r=app.create({'id':'c','role':'user'},dict(count=4,duration_minutes=30,
                purpose='test',cwd='/home/c/work',script='true',start_policy='immediate'),'agent')
        self.assertEqual(r['hard_end'],NOW+2400)
        self.assertEqual(head['start'],NOW+2400)
        self.assertEqual(r['cards'],[4,5,6,7])

    def test_immediate_conflict_does_not_enqueue(self):
        app,_=self.fixture(); before=copy.deepcopy(app.scheduler.leases)
        with patch('gpumanager.server.time.time',return_value=NOW),self.assertRaises(Conflict):
            app.create({'id':'c','role':'user'},dict(count=4,duration_minutes=41,
                purpose='test',cwd='/home/c/work',script='true',start_policy='immediate'),'agent')
        self.assertEqual(app.scheduler.leases,before)
        app.runner.submit.assert_not_called()

    def test_idle_limit_and_human_exclusive(self):
        s=Scheduler()
        result=s.backfill_options(NOW)
        self.assertEqual(result['options'][-1]['max_expected_seconds'],21600)
        self.assertEqual(result['options'][-1]['max_total_seconds'],43200)
        s.human('h',8,NOW,NOW+3600,True,'',NOW)
        self.assertEqual(s.backfill_options(NOW)['options'],[])

    def test_mcp_exposes_read_only_tool(self):
        tool=next(t for t in tools_schema() if t['name']=='get_backfill_options')
        self.assertTrue(tool['annotations']['readOnlyHint'])
        app,_=self.fixture()
        with patch('gpumanager.server.time.time',return_value=NOW):
            response=app.mcp({'id':'c','role':'user'},{'id':1,'method':'tools/call',
                'params':{'name':'get_backfill_options'}})
        self.assertFalse(response['result']['isError'])
