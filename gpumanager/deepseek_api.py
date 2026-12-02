"""DeepSeek-API-compatible facade for the opportunistic idle vLLM server.

DeepSeek exposes OpenAI-compatible endpoints at the API root
(``/chat/completions``, ``/models``, ``/responses``), an Anthropic-compatible
Messages API under ``/anthropic``, and DeepSeek-specific request fields such as
``thinking`` and ``reasoning_content``.  vLLM exposes the same operations under
``/v1`` and names the reasoning delta ``reasoning``.

This module runs a tiny in-process reverse proxy on the public port.  It rewrites
the paths, maps DeepSeek's thinking switch to vLLM's ``reasoning_effort`` and
re-emits reasoning as ``reasoning_content`` so a client can switch from
``https://api.deepseek.com`` to this server by changing only the base URL (and
optionally the key).
"""
import http.client,json,sys,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit

MAX_BODY=64*1024*1024
DROP_REQUEST_HEADERS={'host','content-length','transfer-encoding','connection',
                      'accept-encoding','proxy-connection','keep-alive'}
DROP_RESPONSE_HEADERS={'content-length','transfer-encoding','connection','content-encoding'}
ROOT_PASSTHROUGH={'/health','/metrics','/docs','/openapi.json','/redoc'}


def log(message):
    print('gpu-manager deepseek-proxy: '+message,file=sys.stderr,flush=True)


def translate_path(path):
    """Map DeepSeek platform paths to vLLM's /v1 routes."""
    while '//' in path: path=path.replace('//','/')
    if path.startswith('/anthropic'):
        rest=path[len('/anthropic'):]
        return rest if rest.startswith('/') else '/'+rest if rest else '/'
    if path.startswith('/v1/') or path in ROOT_PASSTHROUGH:
        return path
    return '/v1'+path


def _encode(value):
    return json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()


def translate_request(body,path,served_model):
    """Translate DeepSeek/Anthropic request JSON for vLLM."""
    try: data=json.loads(body)
    except (ValueError,UnicodeDecodeError): return body
    if not isinstance(data,dict): return body
    changed=False
    if path.startswith('/v1/messages'):
        model=data.get('model')
        # DeepSeek maps Claude names onto its own models; vLLM needs a served name.
        if isinstance(model,str) and model.startswith('claude'):
            data['model']=served_model; changed=True
    elif path.startswith('/v1/chat/completions'):
        thinking=data.pop('thinking',None)
        if thinking is not None: changed=True
        if isinstance(thinking,dict):
            kind=thinking.get('type')
            effort=data.get('reasoning_effort')
            if kind=='disabled':
                data['reasoning_effort']='none'; changed=True
            elif kind=='enabled' and effort in (None,'none'):
                data['reasoning_effort']='high'; changed=True
    return _encode(data) if changed else body


def _translate_chat_payload(data,served_model):
    if not isinstance(data,dict): return
    if 'model' in data: data['model']=served_model
    choices=data.get('choices')
    if isinstance(choices,list):
        for choice in choices:
            if not isinstance(choice,dict): continue
            for key in ('message','delta'):
                message=choice.get(key)
                if not isinstance(message,dict) or 'reasoning' not in message: continue
                reasoning=message.pop('reasoning')
                if reasoning is not None: message.setdefault('reasoning_content',reasoning)
    usage=data.get('usage')
    if isinstance(usage,dict):
        details=usage.get('prompt_tokens_details')
        cached=details.get('cached_tokens') if isinstance(details,dict) else None
        if not isinstance(cached,int): cached=0
        prompt_tokens=usage.get('prompt_tokens')
        if isinstance(prompt_tokens,int):
            usage.setdefault('prompt_cache_hit_tokens',cached)
            usage.setdefault('prompt_cache_miss_tokens',max(0,prompt_tokens-cached))


def translate_error(payload,status):
    """Wrap vLLM's flat error object in DeepSeek's ``{"error": {...}}`` shape."""
    try: data=json.loads(payload)
    except (ValueError,UnicodeDecodeError): return payload
    if not isinstance(data,dict) or 'error' in data: return payload
    message=data.get('message') or data.get('detail')
    if not message: return payload
    if status==401: kind='authentication_error'
    elif status==429: kind='rate_limit_error'
    elif status>=500: kind='server_error'
    else: kind='invalid_request_error'
    code=data.get('code')
    if not isinstance(code,str): code=kind
    return _encode({'error':{'message':message,'type':kind,
                             'param':data.get('param'),'code':code}})


def translate_response(payload,path,served_model):
    if not path.startswith('/v1/chat/completions'): return payload
    try: data=json.loads(payload)
    except (ValueError,UnicodeDecodeError): return payload
    _translate_chat_payload(data,served_model)
    return _encode(data)


def translate_chunk(chunk,served_model):
    if isinstance(chunk,dict): _translate_chat_payload(chunk,served_model)
    return chunk


class _Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'

    def do_GET(self): self._proxy()
    def do_POST(self): self._proxy()
    def do_PUT(self): self._proxy()
    def do_PATCH(self): self._proxy()
    def do_DELETE(self): self._proxy()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type,anthropic-version,x-api-key')
        self.send_header('Access-Control-Allow-Methods','GET,POST,OPTIONS')
        self.send_header('Content-Length','0')
        self.end_headers()

    def log_message(self,format,*args):
        pass

    def _read_body(self):
        length=self.headers.get('Content-Length')
        if length:
            try: amount=int(length)
            except ValueError: return None
            if amount<0 or amount>MAX_BODY: return None
            return self.rfile.read(amount)
        if 'chunked' in (self.headers.get('Transfer-Encoding') or '').lower():
            chunks=[]; total=0
            while True:
                line=self.rfile.readline(1024)
                if not line: return None
                try: size=int(line.split(b';',1)[0].strip(),16)
                except ValueError: return None
                if size==0:
                    self.rfile.readline(1024); break
                total+=size
                if total>MAX_BODY: return None
                chunks.append(self.rfile.read(size)); self.rfile.read(2)
            return b''.join(chunks)
        return b''

    def _send(self,status,reason,headers,payload):
        self.send_response(status,reason or '')
        for key,value in headers:
            if key.lower() in DROP_RESPONSE_HEADERS: continue
            self.send_header(key,value)
        self.send_header('Content-Length',str(len(payload)))
        self.send_header('Connection','close')
        self.end_headers()
        if payload: self.wfile.write(payload)

    def _stream(self,response,translate,proxy):
        self.send_response(response.status,response.reason or '')
        for key,value in response.getheaders():
            if key.lower() in DROP_RESPONSE_HEADERS: continue
            self.send_header(key,value)
        self.send_header('Cache-Control','no-cache')
        self.send_header('Connection','close')
        self.end_headers()
        try:
            while True:
                line=response.readline()
                if not line: break
                if translate and line.startswith(b'data:'):
                    raw=line[5:].strip()
                    if raw and raw!=b'[DONE]':
                        try: chunk=json.loads(raw)
                        except (ValueError,UnicodeDecodeError): pass
                        else: line=b'data: '+_encode(translate_chunk(chunk,proxy.served_model))+b'\n'
                self.wfile.write(line); self.wfile.flush()
        except (ConnectionError,BrokenPipeError,OSError):
            return

    def _proxy(self):
        proxy=self.server.proxy
        split=urlsplit(self.path)
        upstream=translate_path(split.path)
        query=('?'+split.query) if split.query else ''
        body=self._read_body()
        if body is None:
            self._send(413,'Payload Too Large',[('Content-Type','application/json')],
                       _encode({'error':{'message':'request body too large','type':'invalid_request_error','code':'body_too_large'}}))
            return
        headers={key:value for key,value in self.headers.items() if key.lower() not in DROP_REQUEST_HEADERS}
        if body:
            if 'application/json' in (self.headers.get('Content-Type') or '').lower():
                body=translate_request(body,upstream,proxy.served_model)
            headers['Content-Length']=str(len(body))
        headers['Accept-Encoding']='identity'
        headers['Host']='%s:%d'%(proxy.upstream_host,proxy.upstream_port)
        connection=None
        try:
            connection=http.client.HTTPConnection(proxy.upstream_host,proxy.upstream_port,timeout=proxy.timeout)
            connection.request(self.command,upstream+query,body=body or None,headers=headers)
            response=connection.getresponse()
            content_type=response.getheader('Content-Type') or ''
            if 'text/event-stream' in content_type.lower():
                self._stream(response,upstream.startswith('/v1/chat/completions'),proxy)
            else:
                payload=response.read()
                if payload and 'application/json' in content_type.lower():
                    if response.status>=400:
                        payload=translate_error(payload,response.status)
                    else:
                        payload=translate_response(payload,upstream,proxy.served_model)
                self._send(response.status,response.reason,response.getheaders(),payload)
        except (OSError,http.client.HTTPException) as error:
            self._send(502,'Bad Gateway',[('Content-Type','application/json')],
                       _encode({'error':{'message':'idle vLLM upstream unavailable: '+str(error),
                                         'type':'api_error','code':'upstream_unavailable'}}))
        finally:
            if connection is not None: connection.close()


class DeepSeekProxy:
    def __init__(self,listen_host,listen_port,upstream_host,upstream_port,served_model,timeout=3600):
        self.listen_host=listen_host; self.listen_port=listen_port
        self.upstream_host=upstream_host; self.upstream_port=upstream_port
        self.served_model=served_model; self.timeout=timeout
        self.server=None; self.thread=None

    def start(self):
        server=ThreadingHTTPServer((self.listen_host,self.listen_port),_Handler)
        server.daemon_threads=True
        server.proxy=self
        thread=threading.Thread(target=server.serve_forever,name='deepseek-proxy',daemon=True)
        self.server=server; self.thread=thread
        thread.start()

    def stop(self):
        server=self.server; self.server=None; self.thread=None
        if server is not None:
            server.shutdown(); server.server_close()

    def alive(self):
        return bool(self.server is not None and self.thread is not None and self.thread.is_alive())
