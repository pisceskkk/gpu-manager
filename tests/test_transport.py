import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.request

from gpumanager.__main__ import mcp, mcp_url, NoMCPRedirect
from gpumanager.server import Handler, WebServer, public_cert_pem


class MCPTransportTests(unittest.TestCase):
    def test_bridge_url_validation(self):
        for host in ('server', '127.0.0.1', '[::1]'):
            self.assertEqual(mcp_url('https://'+host+':8792/'), 'https://'+host+':8792/mcp')
        for url in ('http://server:8792', 'https://server', 'https://server:443',
                    'https://server:8793', 'https://user:secret@server:8792',
                    'https://server:8792/mcp', 'https://server:8792?x=1', 'https://server:8792/#x'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                mcp_url(url)

    def test_bridge_rejects_http_before_reading_key_or_network(self):
        with patch.dict(os.environ, {'GPU_MANAGER_URL':'http://server:8792'}, clear=True), \
                patch('urllib.request.build_opener') as build:
            with self.assertRaises(ValueError):
                mcp()
            build.assert_not_called()

    def test_redirects_never_forward_credentials(self):
        for code in (301, 302, 303, 307, 308):
            for target in ('http://server:8792/mcp', 'https://other:8792/mcp', 'https://server:8792/mcp'):
                with self.subTest(code=code, target=target), self.assertRaises(ValueError):
                    NoMCPRedirect().redirect_request(None,None,code,'',{},target)

    def handler(self, tls=False, port=8792):
        h=Handler.__new__(Handler)
        h.connection=Mock(spec=ssl.SSLSocket) if tls else object()
        h.server=SimpleNamespace(server_address=('localhost',port),app=Mock())
        h.path='/mcp'; h.headers={'Content-Length':'47'}
        h.rfile=io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}')
        h.user=Mock(return_value={'id':'test'}); h.send=Mock()
        return h

    def test_plain_mcp_rejected_before_body_and_auth_even_with_forwarded_header(self):
        for method in ('do_GET','do_POST'):
            h=self.handler(); h.headers['X-Forwarded-Proto']='https'
            getattr(h,method)()
            self.assertEqual(h.send.call_args.args[1],403)
            self.assertEqual(h.rfile.tell(),0)
            h.user.assert_not_called(); h.app.mcp.assert_not_called()

    def test_tls_mcp_dispatches_only_on_8792(self):
        h=self.handler(tls=True); h.do_POST()
        h.app.mcp.assert_called_once()
        self.assertEqual(h.send.call_args.args[1],200)
        h=self.handler(tls=True,port=8793); h.do_POST()
        self.assertEqual(h.send.call_args.args[1],403)
        h.user.assert_not_called()

    def test_web_http_and_https_same_socket(self):
        openssl=shutil.which('openssl')
        if not openssl and Path('C:/Program Files/Git/usr/bin/openssl.exe').exists():
            openssl='C:/Program Files/Git/usr/bin/openssl.exe'
        if not openssl:
            self.skipTest('OpenSSL required to generate temporary TLS certificate')
        with tempfile.TemporaryDirectory() as directory:
            cert=str(Path(directory)/'cert.pem'); key=str(Path(directory)/'key.pem')
            subprocess.run([openssl,'req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                            '-keyout',key,'-out',cert,'-subj','/CN=localhost',
                            '-addext','subjectAltName=IP:127.0.0.1'],check=True,capture_output=True)
            server=WebServer(('127.0.0.1',0),Handler)
            server.tls_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.tls_context.load_cert_chain(cert,key)
            server.app=SimpleNamespace(static=Path(__file__).resolve().parents[1]/'static',cert_path=Path(cert))
            worker=threading.Thread(target=server.serve_forever,daemon=True); worker.start()
            base='127.0.0.1:'+str(server.server_port)
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=cert)))
            try:
                for scheme in ('http','https','http','https'):
                    with opener.open(scheme+'://'+base+'/',timeout=5) as response:
                        self.assertEqual(response.status,200)
                        self.assertIn(b'<html',response.read())
                for scheme in ('http','https'):
                    with opener.open(scheme+'://'+base+'/server.crt',timeout=5) as response:
                        self.assertEqual(response.status,200)
                        self.assertIn('filename="server.crt"',response.headers.get('Content-Disposition',''))
                        body=response.read()
                        self.assertIn(b'-----BEGIN CERTIFICATE-----',body)
                        self.assertNotIn(b'PRIVATE KEY',body)
                combined=Path(directory)/'combined.pem'
                combined.write_bytes(Path(cert).read_bytes()+b'\n'+Path(key).read_bytes())
                self.assertNotIn(b'PRIVATE KEY',public_cert_pem(combined))
                server.app.cert_path=None
                with self.assertRaises(urllib.error.HTTPError) as missing:
                    opener.open('https://'+base+'/server.crt',timeout=5)
                self.assertEqual(missing.exception.code,404)
                request=urllib.request.Request('http://'+base+'/mcp',b'{}')
                with self.assertRaises(urllib.error.HTTPError) as result:
                    opener.open(request,timeout=5)
                self.assertEqual(result.exception.code,403)
            finally:
                server.shutdown(); server.server_close(); worker.join()

    def test_generated_config_and_prompt_from_http_https_and_ipv6(self):
        if not shutil.which('node'): self.skipTest('Node required for browser configuration test')
        script=r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const app=fs.readFileSync('static/app.js','utf8'),booking=fs.readFileSync('static/booking.js','utf8');
(async()=>{for(const href of ['http://server:8792/','https://server:8792/','http://server:8080/','http://[::1]:8792/']){
 const elements={};const $=id=>elements[id]??=( {value:'test',classList:{remove(){}},textContent:''} );
 const host=new URL(href).hostname;
 const ctx={URL,location:new URL(href),$,state:{user:{id:'w00957216'}},loadSSHKeys(){},api:async()=>[],table:()=>'',dt:()=>'',esc:x=>x,notice:m=>{throw Error(m)}};
 // Exercise the actual configuration and key-generation handlers with a minimal DOM.
 let calls=0;ctx.api=async()=>++calls===1?[]:{key:'test-key',owner:'w00957216',note:''};vm.createContext(ctx);
 vm.runInContext(app.split('\n').filter(l=>l.startsWith('function mcpBaseURL')||l.startsWith('async function loadKeys')).join('\n'),ctx);
 await vm.runInContext('loadKeys()',ctx);
 const expected='https://'+host+':8792';
 assert.equal(JSON.parse($('#mcp-config').textContent).mcpServers['gpu-manager'].env.GPU_MANAGER_URL,expected);
 ctx.loadKeys=()=>{};
 vm.runInContext(booking.split('\n').find(l=>l.startsWith("$('#create-key').onclick=")),ctx);
 await $('#create-key').onclick();
 assert($('#agent-prompt').value.includes(expected+'/mcp'));
 assert($('#agent-prompt').value.includes('GPU_MANAGER_URL='+expected));
 assert($('#agent-prompt').value.includes('scp w00957216@'+host+':/etc/gpu-manager/server.crt ./gpu-manager-ca.crt'));
 assert($('#agent-prompt').value.includes('用户 w00957216'));
 assert(!$('#agent-prompt').value.includes('root'));
 assert(!$('#agent-prompt').value.includes('http://'));
 ctx.api=async()=>({key:'fallback-key',note:''});ctx.state={user:{id:'z00943888'}};
 await $('#create-key').onclick();
 assert($('#agent-prompt').value.includes('scp z00943888@'+host+':/etc/gpu-manager/server.crt ./gpu-manager-ca.crt'));
 assert(!$('#agent-prompt').value.includes('root'));
}})().catch(e=>{console.error(e);process.exitCode=1});
'''
        result=subprocess.run(['node','-e',script],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_install_script_exposes_server_cert_without_secrets(self):
        install=(Path(__file__).resolve().parents[1]/'deploy'/'install.sh').read_text(encoding='utf-8')
        self.assertIn('chmod 755 /etc/gpu-manager',install)
        self.assertIn('chmod 644 /etc/gpu-manager/server.crt',install)
        self.assertIn('chmod 600 /etc/gpu-manager/server.key',install)
        self.assertIn('chmod 600 /etc/gpu-manager/service.env',install)
        self.assertIn('chmod 700 /var/lib/gpu-manager',install)
