import json
import unittest
from gpumanager.server import App,tools_schema


class HelpTests(unittest.TestCase):
    def test_help_available_without_host_state_and_matches_discovery(self):
        app=App.__new__(App)  # No database, scheduler, GPU sample or runner needed.
        user={'id':'employee','role':'user'}
        reply=app.mcp(user,{'id':1,'method':'tools/call',
                           'params':{'name':'get_help','arguments':{}}})
        self.assertFalse(reply['result']['isError'])
        guide=json.loads(reply['result']['content'][0]['text'])
        listed=app.mcp(user,{'id':2,'method':'tools/list'})['result']['tools']
        self.assertEqual(guide['tools'],listed)
        self.assertTrue(guide['constraints'])
        self.assertTrue(guide['workflow'])
        for tool in listed:
            for schema in tool['inputSchema']['properties'].values():
                self.assertTrue(schema['description'])
        # Published examples must continue to match discoverable tool arguments.
        byname={t['name']:t for t in listed}
        for example in guide['examples']:
            schema=byname[example['name']]['inputSchema']
            self.assertTrue(set(schema['required'])<=example['arguments'].keys())
            self.assertTrue(example['arguments'].keys()<=schema['properties'].keys())

    def test_bootstrap_points_to_read_only_help(self):
        app=App.__new__(App)
        reply=app.mcp({'id':'employee','role':'user'},{'id':1,'method':'initialize'})
        self.assertIn('get_help',reply['result']['instructions'])
        tool=next(t for t in tools_schema() if t['name']=='get_help')
        self.assertEqual(tool['inputSchema']['properties'],{})
        self.assertTrue(tool['annotations']['readOnlyHint'])
        self.assertFalse(tool['annotations']['destructiveHint'])
