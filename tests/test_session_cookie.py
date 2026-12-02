import io
import ssl
import threading
import unittest
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import Mock

from gpumanager.server import Handler
from gpumanager.storage import SESSION_TTL


class SessionCookieTests(unittest.TestCase):
    def handler(self, tls):
        body=b'{"id":"test","password":"secret"}'
        h=Handler.__new__(Handler)
        h.connection=Mock(spec=ssl.SSLSocket) if tls else object()
        h.server=SimpleNamespace(server_address=('localhost',8792),app=Mock(),
                                 rate_lock=threading.Lock(),attempts={})
        h.client_address=('127.0.0.1',1234)
        h.path='/api/login'
        h.headers={'Content-Length':str(len(body))}
        h.rfile=io.BytesIO(body)
        h.app.store.login.return_value='session-token'
        h.send=Mock()
        return h

    def cookie(self,h):
        return h.send.call_args.kwargs['cookie']

    def test_login_cookie_lasts_one_month(self):
        self.assertEqual(SESSION_TTL,30*86400)
        for tls in (False,True):
            with self.subTest(tls=tls):
                h=self.handler(tls); h.do_POST()
                parsed=SimpleCookie(); parsed.load(self.cookie(h))
                morsel=parsed['session' if tls else 'session_http']
                self.assertEqual(morsel['max-age'],str(30*86400))
                self.assertEqual(morsel['path'],'/')
                self.assertEqual(morsel['samesite'],'Strict')
                self.assertTrue(morsel['httponly'])
                self.assertEqual(bool(morsel['secure']),tls)

    def test_logout_expires_cookie(self):
        h=self.handler(False); h.path='/api/logout'; h.user=Mock(return_value={'id':'test'})
        h.do_POST()
        parsed=SimpleCookie(); parsed.load(self.cookie(h))
        self.assertEqual(parsed['session_http']['max-age'],'0')


if __name__=='__main__': unittest.main()
