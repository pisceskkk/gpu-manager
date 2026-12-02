import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.parse
import urllib.request

from gpumanager.docker_images import (
    DEFAULT_DOCKER_MIRRORS,
    DockerImageManager,
    mirror_oci_repo,
    mirror_pull_ref,
    parse_image_ref,
)
from gpumanager.proxies import (
    MultiProxyPool,
    ProxyManager,
    normalize_proxy_url,
    parse_proxy_inputs,
    redact_proxy_url,
)
from gpumanager.server import App, Handler
from gpumanager.storage import Store
from gpumanager.weights import WeightDownloader
from tests.test_weight_downloads import MockHubState, start_mock_hub, wait_until


def start_mock_http_proxy(fail_mode=False):
    """Lightweight HTTP forward proxy server for testing real multi-proxy striping & failover."""
    stats = {'hits': 0, 'lock': threading.Lock()}

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            with stats['lock']:
                stats['hits'] += 1
            if fail_mode:
                self.send_response(502)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            fwd_headers = {k: v for k, v in self.headers.items() if k.lower() not in ('host', 'proxy-connection', 'connection')}
            req = urllib.request.Request(self.path, headers=fwd_headers, method='GET')
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(req, timeout=10) as resp:
                    body = resp.read()
                    self.send_response(resp.status)
                    for k, v in resp.headers.items():
                        if k.lower() in ('transfer-encoding', 'connection', 'content-length'):
                            continue
                        self.send_header(k, v)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            except urllib.error.HTTPError as e:
                body = e.read()
                self.send_response(e.code)
                for k, v in (e.headers.items() if e.headers else ()):
                    if k.lower() in ('transfer-encoding', 'connection', 'content-length'):
                        continue
                    self.send_header(k, v)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                try:
                    e.close()
                except Exception:
                    pass

    srv = ThreadingHTTPServer(('127.0.0.1', 0), ProxyHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, f'http://127.0.0.1:{srv.server_port}', stats


def start_mock_oci_registry(blobs_map, manifest_obj, index_obj=None, fake_html=False, state=None):
    """Mock OCI Registry v2 server with Bearer token auth, optional mid-pull token expiry, and Range support."""
    reg_state = state if state is not None else {}
    reg_state.setdefault('token_seq', 0)
    reg_state.setdefault('active_token', 'mock-oci-token')
    reg_state.setdefault('blob_hits', 0)
    reg_state.setdefault('expire_after_hits', 0)
    reg_state.setdefault('fail_blob_digest', '')
    reg_state.setdefault('lock', threading.Lock())

    class OciHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _send(self, body, status=200, ctype='application/json', extra=None):
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            p = urllib.parse.urlsplit(self.path).path
            if fake_html:
                self._send(b'<html><body>Blocked landing page</body></html>', 200, 'text/html')
                return
            if p == '/token':
                with reg_state['lock']:
                    reg_state['token_seq'] += 1
                    tok = 'mock-oci-token' if reg_state['token_seq'] == 1 else f"mock-oci-token-{reg_state['token_seq']}"
                    reg_state['active_token'] = tok
                self._send(json.dumps({'token': tok, 'expires_in': 1500}).encode())
                return
            with reg_state['lock']:
                expected_tok = reg_state['active_token']
            if self.headers.get('Authorization') != f'Bearer {expected_tok}':
                realm = f'http://127.0.0.1:{self.server.server_port}/token'
                self._send(b'{}', 401, extra={'WWW-Authenticate': f'Bearer realm="{realm}",service="mock"'})
                return
            if p.endswith('/tags/list'):
                self._send(json.dumps({'name': 'vllm/vllm-openai', 'tags': ['v0.9.1', 'v0.33.0', 'latest', 'nightly', 'v0.10.2']}).encode())
                return
            if p.endswith('/manifests/v0.33.0'):
                obj = index_obj if index_obj is not None else manifest_obj
                self._send(json.dumps(obj).encode(), 200, 'application/vnd.oci.image.index.v1+json')
                return
            if '/manifests/sha256:' in p:
                self._send(json.dumps(manifest_obj).encode(), 200, 'application/vnd.oci.image.manifest.v1+json')
                return
            if '/blobs/' in p:
                digest = p.rsplit('/blobs/', 1)[1]
                with reg_state['lock']:
                    reg_state['blob_hits'] += 1
                    hits = reg_state['blob_hits']
                    expire_at = reg_state['expire_after_hits']
                    if expire_at and hits == expire_at:
                        # Simulate Bearer token expiration mid-pull (returns 401 and invalidates old token!)
                        reg_state['active_token'] = 'expired-force-refresh'
                        realm = f'http://127.0.0.1:{self.server.server_port}/token'
                        self._send(b'{}', 401, extra={'WWW-Authenticate': f'Bearer realm="{realm}",service="mock"'})
                        return
                    if reg_state['fail_blob_digest'] and digest == reg_state['fail_blob_digest']:
                        self._send(b'{}', 503)
                        return
                data = blobs_map.get(digest)
                if data is None:
                    self._send(b'{}', 404)
                    return
                rng = self.headers.get('Range')
                if rng and rng.startswith('bytes='):
                    s_str, e_str = rng[6:].split('-', 1)
                    start = int(s_str)
                    end = min(int(e_str), len(data) - 1) if e_str else len(data) - 1
                    chunk = data[start:end + 1]
                    self._send(chunk, 206, 'application/octet-stream', {
                        'Accept-Ranges': 'bytes',
                        'Content-Range': f'bytes {start}-{end}/{len(data)}',
                    })
                    return
                self._send(data, 200, 'application/octet-stream', {'Accept-Ranges': 'bytes'})
                return
            self._send(b'{}', 404)

    srv = ThreadingHTTPServer(('127.0.0.1', 0), OciHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, f'127.0.0.1:{srv.server_port}'


class ProxyPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'manager.sqlite3')
        self.alice = {'id': 'alice', 'role': 'user'}
        self.bob = {'id': 'bob', 'role': 'user'}
        self.admin = {'id': 'admin', 'role': 'admin'}

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_parse_validation_redaction_and_persistence(self):
        entries = parse_proxy_inputs(
            'HTTPS_PROXY=http://u1:secret%40123@10.20.30.40:8080\n'
            'export HTTP_PROXY=http://10.20.30.41:3128, http://10.20.30.40:8080'
        )
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]['redacted_url'], 'http://***@10.20.30.40:8080')
        self.assertTrue(entries[0]['has_auth'])

        for bad in ('http://127.0.0.1:8080', 'http://localhost:8080', 'http://169.254.169.254:80', 'socks5://10.0.0.1:1080'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_proxy_url(bad, allow_loopback=False)

        pm = ProxyManager(self.store, explicit_env_proxies=[])
        saved = pm.add_proxies(self.alice, 'http://u1:supersecret@10.20.30.40:8080', label='工位跳板')
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['redacted_url'], 'http://***@10.20.30.40:8080')
        self.assertNotIn('supersecret', json.dumps(saved))

        # Persists across reload and never leaks secret in list_proxies or audit logs
        pm2 = ProxyManager(self.store, explicit_env_proxies=[])
        listed = pm2.list_proxies(self.bob)
        self.assertEqual(len(listed['proxies']), 1)
        self.assertNotIn('supersecret', json.dumps(listed))
        self.assertFalse(listed['proxies'][0]['can_manage'])
        with self.store.lock:
            logs_raw = json.dumps([dict(r) for r in self.store.db.execute('SELECT * FROM logs').fetchall()])
        self.assertNotIn('supersecret', logs_raw)

        # Bob cannot delete Alice's proxy; Alice can toggle & remove
        pid = listed['proxies'][0]['id']
        with self.assertRaises(ValueError):
            pm2.remove_proxy(self.bob, pid)
        toggled = pm2.update_proxy(self.alice, pid, enabled=False)
        self.assertFalse(toggled['enabled'])
        pm2.remove_proxy(self.alice, pid)
        self.assertEqual(pm2.list_proxies(self.alice)['proxies'], [])

    def test_multi_proxy_parallel_striping_and_failover(self):
        shard = bytes((i * 17 + 3) % 256 for i in range(256 * 1024))
        cfg = json.dumps({'_name_or_path': 'MSOrg/DemoModel'}).encode()
        hub = MockHubState({'config.json': cfg, 'model.safetensors': shard}, supports_range=True)
        hub_srv, hub_th, hub_url = start_mock_hub(hub)
        pa_srv, pa_th, pa_url, pa_stats = start_mock_http_proxy(fail_mode=False)
        pb_srv, pb_th, pb_url, pb_stats = start_mock_http_proxy(fail_mode=False)
        bad_srv, bad_th, bad_url, bad_stats = start_mock_http_proxy(fail_mode=True)

        wdir = self.root / 'weights'
        wdir.mkdir()
        pm = ProxyManager(self.store, allow_loopback=True, explicit_env_proxies=[])
        dl = WeightDownloader(
            self.store,
            weights_dir=wdir,
            proxy_manager=pm,
            allow_unsafe_endpoints=True,
            segment_threshold=32 * 1024,
            chunk_size=32 * 1024,
            retry_backoff_base=0.01,
            stagger_seconds=0.0,
        )
        try:
            # Start with 2 healthy proxies passed manually and saved for reuse
            job = dl.start(self.alice, {
                'query': 'MSOrg/DemoModel',
                'source': 'modelscope',
                'endpoint': hub_url,
                'target_dir': str(wdir / 'ParallelDemo'),
                'threads': 6,
                'extra_proxies': f'{pa_url}, {pb_url}',
                'save_proxies': True,
            })
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'completed', timeout=15))
            done = dl.get_job(self.alice, job['id'])
            self.assertEqual(done['verification']['status'], 'passed')
            self.assertEqual((wdir / 'ParallelDemo' / 'model.safetensors').read_bytes(), shard)
            # Both proxies actively served parallel traffic!
            self.assertGreater(pa_stats['hits'], 0)
            self.assertGreater(pb_stats['hits'], 0)
            # Both proxies persisted in ProxyManager for subsequent reuse!
            self.assertEqual(len(pm.list_proxies(self.alice)['proxies']), 2)

            # Failover test: broken proxy + healthy proxy completes seamlessly
            pb_before = pb_stats['hits']
            job2 = dl.start(self.alice, {
                'query': 'MSOrg/DemoModel',
                'source': 'modelscope',
                'endpoint': hub_url,
                'target_dir': str(wdir / 'FailoverDemo'),
                'threads': 4,
                'proxy_ids': [],
                'extra_proxies': [bad_url, pb_url],
                'save_proxies': False,
                'allow_duplicate': True,
            })
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job2['id'])['status'] == 'completed', timeout=15))
            self.assertGreater(bad_stats['hits'], 0)
            self.assertGreater(pb_stats['hits'], pb_before)
        finally:
            dl.shutdown()
            for srv, th in ((hub_srv, hub_th), (pa_srv, pa_th), (pb_srv, pb_th), (bad_srv, bad_th)):
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3)


class DockerImageManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'manager.sqlite3')
        self.alice = {'id': 'alice', 'role': 'user'}
        self.admin = {'id': 'admin', 'role': 'admin'}

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_parse_image_ref_and_mirror_mapping(self):
        self.assertGreaterEqual(len(DEFAULT_DOCKER_MIRRORS), 10)
        p = parse_image_ref('v0.33.0')
        self.assertEqual((p['repo'], p['tag'], p['canonical_ref']), ('vllm/vllm-openai', 'v0.33.0', 'vllm/vllm-openai:v0.33.0'))
        self.assertEqual(mirror_pull_ref(p, {'host': 'docker.1ms.run', 'prefix_mode': 'direct'}), 'docker.1ms.run/vllm/vllm-openai:v0.33.0')
        self.assertEqual(mirror_pull_ref(p, {'host': 'm.daocloud.io', 'prefix_mode': 'docker.io'}), 'm.daocloud.io/docker.io/vllm/vllm-openai:v0.33.0')
        self.assertEqual(mirror_pull_ref(p, {'host': 'registry-1.docker.io', 'prefix_mode': 'official'}), 'vllm/vllm-openai:v0.33.0')
        self.assertEqual(mirror_oci_repo(p, {'host': 'm.daocloud.io', 'prefix_mode': 'docker.io'}), ('m.daocloud.io', 'docker.io/vllm/vllm-openai'))

        for bad in ('', '-vllm', 'vllm/vllm-openai:latest;rm -rf /', 'vllm/../evil:1'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_image_ref(bad)

    def test_oci_multi_proxy_pull_with_mirror_failover_and_docker_load(self):
        cfg_bytes = json.dumps({'architecture': 'amd64', 'os': 'linux'}).encode()
        cfg_digest = 'sha256:' + hashlib.sha256(cfg_bytes).hexdigest()
        layer1 = bytes((i * 13 + 5) % 256 for i in range(128 * 1024))
        layer1_digest = 'sha256:' + hashlib.sha256(layer1).hexdigest()
        layer2 = b'small-layer-payload-vllm'
        layer2_digest = 'sha256:' + hashlib.sha256(layer2).hexdigest()

        manifest = {
            'schemaVersion': 2,
            'config': {'digest': cfg_digest, 'size': len(cfg_bytes)},
            'layers': [
                {'digest': layer1_digest, 'size': len(layer1), 'mediaType': 'application/vnd.oci.image.layer.v1.tar'},
                {'digest': layer2_digest, 'size': len(layer2), 'mediaType': 'application/vnd.oci.image.layer.v1.tar'},
            ],
        }
        manifest_digest = 'sha256:' + hashlib.sha256(json.dumps(manifest).encode()).hexdigest()
        index = {
            'schemaVersion': 2,
            'manifests': [
                {'digest': manifest_digest, 'platform': {'os': 'linux', 'architecture': 'amd64'}},
                {'digest': manifest_digest, 'platform': {'os': 'linux', 'architecture': 'arm64'}},
            ],
        }
        blobs = {cfg_digest: cfg_bytes, layer1_digest: layer1, layer2_digest: layer2}

        bad_reg, bad_th, bad_host = start_mock_oci_registry(blobs, manifest, fake_html=True)
        ok_reg, ok_th, ok_host = start_mock_oci_registry(blobs, manifest, index_obj=index, fake_html=False)
        pa_srv, pa_th, pa_url, pa_stats = start_mock_http_proxy(fail_mode=False)
        pb_srv, pb_th, pb_url, pb_stats = start_mock_http_proxy(fail_mode=False)

        captured_tar = io.BytesIO()

        class FakeLoadProc:
            def __init__(self):
                self.stdin = captured_tar
                self.returncode = 0

            def poll(self):
                return None

            def communicate(self, timeout=None):
                return b'Loaded image: vllm/vllm-openai:v0.33.0\n', None

            def terminate(self):
                pass

        # Prevent close() from discarding BytesIO buffer so we can inspect tar contents!
        captured_tar.close = lambda: None

        pm = ProxyManager(self.store, allow_loopback=True, explicit_env_proxies=[])
        mgr = DockerImageManager(
            self.store,
            proxy_manager=pm,
            staging_dir=self.root / 'staging',
            allow_unsafe_endpoints=True,
            segment_threshold=32 * 1024,
            chunk_size=32 * 1024,
            retry_backoff_base=0.01,
        )
        try:
            m_bad = mgr.add_mirror(self.alice, bad_host, label='假页面镜像')
            m_ok = mgr.add_mirror(self.alice, ok_host, label='正常OCI镜像')

            import subprocess as real_subprocess
            real_popen = real_subprocess.Popen

            def selective_popen(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == 'docker' and cmd[1] == 'load':
                    return FakeLoadProc()
                return real_popen(cmd, *args, **kwargs)

            with patch('gpumanager.docker_images.subprocess.Popen', side_effect=selective_popen):
                job = mgr.start_pull(self.alice, {
                    'image': 'v0.33.0',
                    'mode': 'oci_proxy',
                    'mirror_ids': [m_bad['id'], m_ok['id']],
                    'threads': 4,
                    'extra_proxies': [pa_url, pb_url],
                    'save_proxies': True,
                })
                self.assertTrue(wait_until(
                    lambda: mgr.get_pull(self.alice, job['id'])['status'] in ('completed', 'failed', 'cancelled'),
                    timeout=15,
                ))
                done = mgr.get_pull(self.alice, job['id'])
                self.assertEqual(done['status'], 'completed', msg=f"pull failed: {done['error']} | {done['log_tail']}")
            self.assertEqual(done['active_mirror'], ok_host)
            self.assertEqual(len(done['tried_mirrors']), 2)
            self.assertFalse(done['tried_mirrors'][0]['ok'])
            self.assertTrue(done['tried_mirrors'][1]['ok'])
            self.assertEqual(done['layers_done'], 2)
            self.assertGreater(pa_stats['hits'], 0)
            self.assertGreater(pb_stats['hits'], 0)

            # Inspect streamed tar archive passed into `docker load`
            captured_tar.seek(0)
            with tarfile.open(fileobj=captured_tar, mode='r:') as tar:
                names = tar.getnames()
                self.assertIn('manifest.json', names)
                mf = json.loads(tar.extractfile('manifest.json').read().decode())
                self.assertEqual(mf[0]['RepoTags'], ['vllm/vllm-openai:v0.33.0'])
                self.assertEqual(len(mf[0]['Layers']), 2)
                self.assertEqual(tar.extractfile(mf[0]['Layers'][0]).read(), layer1)
                self.assertEqual(tar.extractfile(mf[0]['Layers'][1]).read(), layer2)

            # Verify OCI /v2/<repo>/tags/list fallback works when hub.docker.com is unavailable
            orig_oci_req = mgr._oci_request
            def fake_oci_req(url, *args, **kwargs):
                if 'hub.docker.com' in url:
                    raise ValueError('blocked hub.docker.com')
                return orig_oci_req(url, *args, **kwargs)
            with patch.object(mgr, '_oci_request', side_effect=fake_oci_req):
                tag_res = mgr.list_vllm_tags(self.alice)
            self.assertEqual([t['tag'] for t in tag_res['tags'][:4]], ['latest', 'nightly', 'v0.33.0', 'v0.10.2'])
            self.assertEqual(tag_res['source'], ok_host)
        finally:
            mgr.shutdown()
            for srv, th in ((bad_reg, bad_th), (ok_reg, ok_th), (pa_srv, pa_th), (pb_srv, pb_th)):
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3)

    def test_oci_token_auto_refresh_on_401_and_retry_resumes_verified_layers(self):
        cfg_bytes = json.dumps({'architecture': 'amd64', 'os': 'linux'}).encode()
        cfg_digest = 'sha256:' + hashlib.sha256(cfg_bytes).hexdigest()
        layer1 = bytes((i * 7 + 11) % 256 for i in range(128 * 1024))
        layer1_digest = 'sha256:' + hashlib.sha256(layer1).hexdigest()
        layer2 = bytes((i * 19 + 3) % 256 for i in range(64 * 1024))
        layer2_digest = 'sha256:' + hashlib.sha256(layer2).hexdigest()
        manifest = {
            'schemaVersion': 2,
            'config': {'digest': cfg_digest, 'size': len(cfg_bytes)},
            'layers': [
                {'digest': layer1_digest, 'size': len(layer1), 'mediaType': 'application/vnd.oci.image.layer.v1.tar'},
                {'digest': layer2_digest, 'size': len(layer2), 'mediaType': 'application/vnd.oci.image.layer.v1.tar'},
            ],
        }
        blobs = {cfg_digest: cfg_bytes, layer1_digest: layer1, layer2_digest: layer2}
        # First run: force Bearer token expiry mid-layer1 (hit #3 -> 401 -> auto-refresh!) AND fail layer2 with 503
        reg_state = {'expire_after_hits': 3, 'fail_blob_digest': layer2_digest}
        reg, reg_th, reg_host = start_mock_oci_registry(blobs, manifest, state=reg_state)

        captured_tar = io.BytesIO()
        captured_tar.close = lambda: None

        class FakeLoadProc:
            def __init__(self):
                self.stdin = captured_tar
                self.returncode = 0
            def poll(self): return None
            def communicate(self, timeout=None): return b'Loaded image: vllm/vllm-openai:v0.33.0\n', None
            def terminate(self): pass

        import subprocess as real_subprocess
        real_popen = real_subprocess.Popen
        def selective_popen(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == 'docker' and cmd[1] == 'load':
                return FakeLoadProc()
            return real_popen(cmd, *args, **kwargs)

        pm = ProxyManager(self.store, allow_loopback=True, explicit_env_proxies=[])
        mgr = DockerImageManager(
            self.store, proxy_manager=pm, staging_dir=self.root / 'staging',
            allow_unsafe_endpoints=True, segment_threshold=32 * 1024, chunk_size=32 * 1024, retry_backoff_base=0.01,
        )
        try:
            m = mgr.add_mirror(self.alice, reg_host, label='测试源')
            with patch('gpumanager.docker_images.subprocess.Popen', side_effect=selective_popen):
                job = mgr.start_pull(self.alice, {
                    'image': 'v0.33.0', 'mode': 'oci_proxy', 'mirror_ids': [m['id']], 'threads': 2,
                })
                self.assertTrue(wait_until(
                    lambda: mgr.get_pull(self.alice, job['id'])['status'] in ('completed', 'failed'),
                    timeout=15,
                ))
                failed_state = mgr.get_pull(self.alice, job['id'])
                self.assertEqual(failed_state['status'], 'failed')
                # Token expired mid-layer1 and automatically refreshed -> layer 1 STILL completed!
                self.assertGreaterEqual(reg_state['token_seq'], 2)
                self.assertEqual(failed_state['layers_done'], 1)
                self.assertIn('已自动刷新令牌', failed_state['log_tail'])
                # Staging directory must be preserved on failure so layer 1 is NOT lost!
                staging_dir = self.root / 'staging' / job['id']
                self.assertTrue(staging_dir.is_dir())
                self.assertTrue(any(p.name.startswith('layer_000_') and p.name.endswith('.blob') for p in staging_dir.iterdir()))

                # Now fix layer 2 on server and click Retry -> layer 1 skipped cleanly, pull completes!
                reg_state['fail_blob_digest'] = ''
                retried = mgr.control_pull(self.alice, job['id'], 'retry', {'mirror_ids': [m['id']]})
                self.assertIn(retried['status'], ('queued', 'pulling', 'loading', 'completed'))
                self.assertTrue(wait_until(
                    lambda: mgr.get_pull(self.alice, job['id'])['status'] in ('completed', 'failed'),
                    timeout=15,
                ))
                done = mgr.get_pull(self.alice, job['id'])
                self.assertEqual(done['status'], 'completed', msg=f"retry failed: {done['error']} | {done['log_tail']}")
                self.assertIn('已校验跳过（断点续传）', done['log_tail'])
                # After successful docker load, staging directory is cleaned up!
                self.assertFalse(staging_dir.exists())
        finally:
            mgr.shutdown()
            reg.shutdown()
            reg.server_close()
            reg_th.join(timeout=3)

    def test_docker_cli_failover_retags_canonical_image(self):
        mgr = DockerImageManager(self.store, allow_unsafe_endpoints=True)
        calls = []

        class FakePullProc:
            def __init__(self, rc, lines):
                self._rc = rc
                self.stdout = iter(lines)

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                return self._rc

        def fake_popen(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return FakePullProc(1, ['Error response from daemon: connection reset\n'])
            return FakePullProc(0, ['Status: Downloaded newer image\n'])

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        try:
            with patch('gpumanager.docker_images.subprocess.Popen', side_effect=fake_popen), \
                 patch('gpumanager.docker_images.subprocess.run', side_effect=fake_run):
                job = mgr.start_pull(self.alice, {
                    'image': 'vllm/vllm-openai:v0.33.0',
                    'mode': 'docker_pull',
                    'mirror_ids': ['builtin:1ms', 'builtin:1panel-top'],
                })
                self.assertTrue(wait_until(lambda: mgr.get_pull(self.alice, job['id'])['status'] == 'completed', timeout=10))
            done = mgr.get_pull(self.alice, job['id'])
            self.assertEqual(done['active_mirror'], 'docker.1panel.top')
            self.assertEqual(calls[0], ['docker', 'pull', 'docker.1ms.run/vllm/vllm-openai:v0.33.0'])
            self.assertEqual(calls[1], ['docker', 'pull', 'docker.1panel.top/vllm/vllm-openai:v0.33.0'])
            self.assertEqual(calls[2], ['docker', 'tag', 'docker.1panel.top/vllm/vllm-openai:v0.33.0', 'vllm/vllm-openai:v0.33.0'])
            self.assertEqual(calls[3], ['docker', 'rmi', 'docker.1panel.top/vllm/vllm-openai:v0.33.0'])
        finally:
            mgr.shutdown()

    def test_http_api_routes_for_proxies_and_docker_mirrors(self):
        app = App(self.root / 'state', Path(__file__).resolve().parents[1] / 'static', weights_dir=self.root / 'weights')
        app.store.create_user('alice', 'pw')

        def call(method, path, body=None, user=self.alice):
            h = Handler.__new__(Handler)
            h.connection = object()
            h.server = SimpleNamespace(server_address=('127.0.0.1', 8792), app=app)
            h.client_address = ('127.0.0.1', 12345)
            h.path = path
            raw = json.dumps(body).encode('utf-8') if body is not None else b''
            h.headers = {'Content-Length': str(len(raw))}
            h.rfile = io.BytesIO(raw)
            h.user = Mock(return_value=user)
            h.send = Mock()
            getattr(h, 'do_' + method)()
            args = h.send.call_args.args
            return args[0], (args[1] if len(args) > 1 else 200)

        try:
            _, code = call('GET', '/api/proxies', user=None)
            self.assertEqual(code, 401)

            data, code = call('POST', '/api/proxies', {'proxies': 'http://u:pw@10.1.2.3:8080', 'label': '跳板A'})
            self.assertEqual(code, 200)
            pid = data['saved'][0]['id']
            self.assertEqual(data['saved'][0]['redacted_url'], 'http://***@10.1.2.3:8080')
            self.assertNotIn('pw', json.dumps(data))

            toggled, code = call('POST', f'/api/proxies/{pid}/toggle', {'enabled': False})
            self.assertEqual(code, 200)
            self.assertFalse(toggled['enabled'])

            m_added, code = call('POST', '/api/docker/mirrors', {'host': 'docker.custom.example', 'label': '自定义源'})
            self.assertEqual(code, 200)
            mid = m_added['added']['id']

            state_data, code = call('GET', '/api/docker/pulls')
            self.assertEqual(code, 200)
            self.assertTrue(any(m['id'] == mid for m in state_data['mirrors']))

            _, code = call('POST', f'/api/docker/mirrors/{mid}/remove', {})
            self.assertEqual(code, 200)
            _, code = call('POST', f'/api/proxies/{pid}/remove', {})
            self.assertEqual(code, 200)
        finally:
            app.weights.shutdown()
            app.docker_images.shutdown()
            app.store.db.close()
