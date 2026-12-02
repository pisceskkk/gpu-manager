import json,threading,unittest
from types import SimpleNamespace
from unittest.mock import Mock
from gpumanager.server import App,Handler


class TaskVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.app=App.__new__(App); self.app.lock=threading.RLock()
        self.app.store=SimpleNamespace(lock=threading.RLock())
        self.jobs=[dict(id=i,owner=owner,cwd=cwd,script='private') for i,owner,cwd in [
            ('own','alice','/home/alice/work'),('directory','other','/home/alice/run'),
            ('foreign','bob','/home/bob/work'),('prefix','other','/home/alice2/work'),
            ('traversal','other','/home/alice/../bob/work')]]
        self.app.runner=Mock();self.app.runner.jobs.return_value=self.jobs
        self.app.runner.logs.return_value='output'

    def test_ownership_applies_to_all_roles(self):
        for role in ('user','admin','initial_admin'):
            user={'id':'alice','role':role}
            rows=self.app.own_tasks(user)
            self.assertEqual([j['id'] for j in rows],['own','directory'])
            self.assertTrue(all('script' not in j for j in rows))
            self.assertEqual(self.app.own_task_logs(user,'directory'),'output')
            self.app.runner.logs.reset_mock()
            with self.assertRaises(ValueError):self.app.own_task_logs(user,'foreign')
            self.app.runner.logs.assert_not_called()

    def test_http_list_and_log_authorization(self):
        h=Handler.__new__(Handler);h.server=SimpleNamespace(app=self.app)
        h.user=lambda:{'id':'alice','role':'initial_admin'};h.send=Mock()
        h.path='/api/tasks';h.do_GET()
        self.assertEqual([r['id'] for r in h.send.call_args.args[0]],['own','directory'])
        h.path='/api/tasks/foreign/logs';h.do_GET()
        self.assertEqual(h.send.call_args.args[1],403)
        self.app.runner.logs.assert_not_called()
        h.path='/api/tasks/own/logs';h.do_GET()
        self.assertEqual(h.send.call_args.args[0],{'logs':'output'})

    def test_mcp_same_visibility(self):
        user={'id':'alice','role':'admin'}
        def call(name,args):return self.app.mcp(user,{'id':1,'method':'tools/call','params':{'name':name,'arguments':args}})['result']
        result=call('get_tasks',{})
        self.assertEqual([r['id'] for r in json.loads(result['content'][0]['text'])],['own','directory'])
        self.assertTrue(call('get_task_logs',{'task':'foreign'})['isError'])
        self.app.runner.logs.assert_not_called()
        self.assertFalse(call('get_task_logs',{'task':'own'})['isError'])

    def test_explicit_all_scope_requires_admin(self):
        for role in ('admin','initial_admin'):
            user={'id':'alice','role':role}
            self.assertEqual(len(self.app.own_tasks(user,scope='all')),5)
            self.assertEqual(self.app.own_task_logs(user,'foreign',scope='all'),'output')
        user={'id':'alice','role':'user'}
        with self.assertRaises(ValueError):self.app.own_tasks(user,scope='all')
        self.app.runner.logs.reset_mock()
        with self.assertRaises(ValueError):self.app.own_task_logs(user,'foreign',scope='all')
        self.app.runner.logs.assert_not_called()

    def test_http_scope_and_mcp_admin_selection(self):
        h=Handler.__new__(Handler);h.server=SimpleNamespace(app=self.app);h.send=Mock()
        h.user=lambda:{'id':'alice','role':'user'}
        for path in ('/api/tasks?scope=all','/api/tasks/foreign/logs?scope=all'):
            h.path=path;h.do_GET();self.assertEqual(h.send.call_args.args[1],403)
        h.user=lambda:{'id':'alice','role':'admin'}
        h.path='/api/tasks?scope=all';h.do_GET();self.assertEqual(len(h.send.call_args.args[0]),5)
        h.path='/api/tasks/foreign/logs?scope=all';h.do_GET();self.assertEqual(h.send.call_args.args[0],{'logs':'output'})
        for role,error in [('admin',False),('user',True)]:
            response=self.app.mcp({'id':'alice','role':role},{'id':1,'method':'tools/call',
                'params':{'name':'get_task_logs','arguments':{'task':'foreign','scope':'all'}}})
            self.assertEqual(response['result']['isError'],error)
