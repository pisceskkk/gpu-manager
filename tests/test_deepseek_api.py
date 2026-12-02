import http.client,json,threading,unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from gpumanager.deepseek_api import (DeepSeekProxy,translate_chunk,translate_error,
                                     translate_path,translate_request,translate_response)


class _Upstream(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    seen=[]

    def log_message(self,*args): pass

    def do_GET(self):
        _Upstream.seen.append((self.path,None))
        self._json({'object':'list','data':[{'id':'deepseek-flash','object':'model','owned_by':'local'}]})

    def do_POST(self):
        length=int(self.headers.get('Content-Length') or 0)
        raw=self.rfile.read(length)
        try: body=json.loads(raw)
        except ValueError: body=None
        _Upstream.seen.append((self.path,body))
        if self.path=='/v1/messages':
            self._json({'id':'msg','type':'message','role':'assistant','model':body.get('model'),
                        'content':[{'type':'text','text':'hi'}],'stop_reason':'end_turn',
                        'usage':{'input_tokens':1,'output_tokens':1}})
        elif isinstance(body,dict) and body.get('stream'):
            data=(b'data: {"id":"x","object":"chat.completion.chunk","model":"deepseek-flash","choices":'
                  b'[{"index":0,"delta":{"role":"assistant","reasoning":"think"},"finish_reason":null}]}\n\n'
                  b'data: {"id":"x","object":"chat.completion.chunk","model":"deepseek-flash","choices":'
                  b'[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}],"usage":'
                  b'{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6,'
                  b'"prompt_tokens_details":{"cached_tokens":1}}}\n\n'
                  b'data: [DONE]\n\n')
            self.send_response(200)
            self.send_header('Content-Type','text/event-stream')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers(); self.wfile.write(data)
        else:
            self._json({'id':'x','object':'chat.completion','model':'deepseek-flash',
                        'choices':[{'index':0,'message':{'role':'assistant','content':'hi',
                                                        'reasoning':'think'},'finish_reason':'stop'}],
                        'usage':{'prompt_tokens':5,'completion_tokens':2,'total_tokens':7,
                                 'prompt_tokens_details':{'cached_tokens':3}}})

    def _json(self,payload):
        data=json.dumps(payload).encode()
        self.send_response(200); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)


class TranslationTests(unittest.TestCase):
    def test_paths_match_deepseek_platform(self):
        self.assertEqual(translate_path('/chat/completions'),'/v1/chat/completions')
        self.assertEqual(translate_path('/models'),'/v1/models')
        self.assertEqual(translate_path('/responses'),'/v1/responses')
        self.assertEqual(translate_path('/v1/chat/completions'),'/v1/chat/completions')
        self.assertEqual(translate_path('/anthropic/v1/messages'),'/v1/messages')
        self.assertEqual(translate_path('/health'),'/health')

    def test_thinking_switch_becomes_reasoning_effort(self):
        body=translate_request(json.dumps({'messages':[],'thinking':{'type':'disabled'}}).encode(),
                               '/v1/chat/completions','deepseek-flash')
        data=json.loads(body)
        self.assertNotIn('thinking',data)
        self.assertEqual(data['reasoning_effort'],'none')

        body=translate_request(json.dumps({'messages':[],'thinking':{'type':'enabled'},
                                           'reasoning_effort':'none'}).encode(),
                               '/v1/chat/completions','deepseek-flash')
        self.assertEqual(json.loads(body)['reasoning_effort'],'high')

    def test_anthropic_claude_names_map_to_served_model(self):
        body=translate_request(json.dumps({'model':'claude-3-5-sonnet','messages':[]}).encode(),
                               '/v1/messages','deepseek-flash')
        self.assertEqual(json.loads(body)['model'],'deepseek-flash')

    def test_reasoning_and_cache_usage_match_deepseek_fields(self):
        payload={'model':'other','choices':[{'index':0,'delta':{'reasoning':'think','content':None}}],
                 'usage':{'prompt_tokens':5,'completion_tokens':2,'total_tokens':7,
                          'prompt_tokens_details':{'cached_tokens':3}}}
        data=json.loads(translate_response(json.dumps(payload).encode(),
                                           '/v1/chat/completions','deepseek-flash'))
        self.assertEqual(data['model'],'deepseek-flash')
        delta=data['choices'][0]['delta']
        self.assertEqual(delta['reasoning_content'],'think'); self.assertNotIn('reasoning',delta)
        self.assertEqual(data['usage']['prompt_cache_hit_tokens'],3)
        self.assertEqual(data['usage']['prompt_cache_miss_tokens'],2)

    def test_translate_chunk(self):
        chunk=translate_chunk({'model':'x','choices':[{'delta':{'reasoning':'r'}}]},'deepseek-flash')
        self.assertEqual(chunk['model'],'deepseek-flash')
        self.assertEqual(chunk['choices'][0]['delta']['reasoning_content'],'r')

    def test_usage_cache_fields_default_to_zero(self):
        payload={'model':'x','choices':[],'usage':{'prompt_tokens':4}}
        data=json.loads(translate_response(json.dumps(payload).encode(),
                                           '/v1/chat/completions','deepseek-flash'))
        self.assertEqual(data['usage']['prompt_cache_hit_tokens'],0)
        self.assertEqual(data['usage']['prompt_cache_miss_tokens'],4)

    def test_error_shape_is_wrapped(self):
        data=json.loads(translate_error(json.dumps({
            'object':'error','message':'model not found','type':'BadRequestError',
            'param':None,'code':400}).encode(),404))
        self.assertEqual(data['error']['type'],'invalid_request_error')
        self.assertEqual(data['error']['message'],'model not found')


class DeepSeekProxyTests(unittest.TestCase):
    def setUp(self):
        _Upstream.seen=[]
        self.upstream=ThreadingHTTPServer(('127.0.0.1',0),_Upstream)
        self.upstream.daemon_threads=True
        threading.Thread(target=self.upstream.serve_forever,daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        self.proxy=DeepSeekProxy('127.0.0.1',0,'127.0.0.1',
                                 self.upstream.server_address[1],'deepseek-flash')
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        self.port=self.proxy.server.server_address[1]

    def request(self,method,path,payload=None):
        body=None if payload is None else json.dumps(payload).encode()
        headers={} if body is None else {'Content-Type':'application/json'}
        connection=http.client.HTTPConnection('127.0.0.1',self.port,timeout=10)
        connection.request(method,path,body=body,headers=headers)
        response=connection.getresponse(); data=response.read(); connection.close()
        return response.status,response.getheaders(),data

    def test_openai_root_path_and_thinking_translation(self):
        status,_,data=self.request('POST','/chat/completions',{
            'model':'deepseek-flash','messages':[{'role':'user','content':'hi'}],
            'thinking':{'type':'disabled'}})
        self.assertEqual(status,200)
        path,body=_Upstream.seen[-1]
        self.assertEqual(path,'/v1/chat/completions')
        self.assertNotIn('thinking',body); self.assertEqual(body['reasoning_effort'],'none')
        reply=json.loads(data)
        message=reply['choices'][0]['message']
        self.assertEqual(message['reasoning_content'],'think'); self.assertNotIn('reasoning',message)
        self.assertEqual(reply['usage']['prompt_cache_hit_tokens'],3)
        self.assertEqual(reply['usage']['prompt_cache_miss_tokens'],2)

    def test_streaming_reasoning_content_and_done(self):
        status,_,data=self.request('POST','/chat/completions',{
            'model':'deepseek-flash','stream':True,'messages':[]})
        self.assertEqual(status,200)
        text=data.decode()
        self.assertIn('"reasoning_content":"think"',text)
        self.assertNotIn('"reasoning":"think"',text)
        self.assertIn('data: [DONE]',text)
        self.assertIn('"prompt_cache_hit_tokens":1',text)

    def test_anthropic_prefix_maps_to_messages_api(self):
        status,_,data=self.request('POST','/anthropic/v1/messages',{
            'model':'claude-3-5-sonnet','max_tokens':16,
            'messages':[{'role':'user','content':'hi'}]})
        self.assertEqual(status,200)
        path,body=_Upstream.seen[-1]
        self.assertEqual(path,'/v1/messages')
        self.assertEqual(body['model'],'deepseek-flash')
        self.assertEqual(json.loads(data)['type'],'message')

    def test_models_root_path(self):
        status,_,data=self.request('GET','/models')
        self.assertEqual(status,200)
        self.assertEqual(_Upstream.seen[-1][0],'/v1/models')
        self.assertEqual(json.loads(data)['data'][0]['id'],'deepseek-flash')
