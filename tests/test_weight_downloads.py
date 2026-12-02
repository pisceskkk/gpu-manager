import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.parse

from gpumanager.idle import model_ready
from gpumanager.probe import SOURCE_META_FILE
from gpumanager.server import App, Handler
from gpumanager.storage import Store
from gpumanager.weights import (
    INCOMPLETE_MARKER,
    SafeRedirectHandler,
    WeightDownloader,
    _redact_proxy_url,
    parse_source,
)


def git_blob_sha1(data: bytes) -> str:
    return hashlib.sha1(f'blob {len(data)}\0'.encode('ascii') + data).hexdigest()


class MockHubState:
    def __init__(self, files_map, supports_range=True, use_308_redirect=False):
        self.files = dict(files_map)  # path -> bytes
        self.supports_range = supports_range
        self.use_308_redirect = use_308_redirect
        self.requests = []
        self.lock = threading.Lock()
        self.fail_once_paths = set()       # path -> return 503 once
        self.drop_mid_once_paths = set()   # path -> truncate first range response once
        self.corrupt_once_paths = set()    # path -> flip one byte on first full/range send
        self.seen_auth_on_cdn = []
        self.seen_host_on_cdn = []
        self.pause_hook = None


def start_mock_hub(state: MockHubState):
    class HubHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _send_json(self, obj, status=200, extra_headers=None):
            raw = json.dumps(obj).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _serve_blob(self, rel_path, is_cdn=False):
            if rel_path not in state.files:
                self._send_json({'error': 'not found'}, 404)
                return
            if is_cdn:
                with state.lock:
                    if self.headers.get('Authorization'):
                        state.seen_auth_on_cdn.append(self.headers.get('Authorization'))
                    state.seen_host_on_cdn.append(self.headers.get('Host'))

            if state.pause_hook:
                state.pause_hook(rel_path, self.headers.get('Range'))

            data = state.files[rel_path]
            rng = self.headers.get('Range')
            with state.lock:
                state.requests.append((self.path, rng, is_cdn))
                if rel_path in state.fail_once_paths and rng != 'bytes=0-0':
                    state.fail_once_paths.remove(rel_path)
                    self._send_json({'error': 'temporary 503'}, 503)
                    return

            # Optionally corrupt 1 byte once to verify auto-verification + retry
            corrupt = False
            with state.lock:
                if rel_path in state.corrupt_once_paths and rng != 'bytes=0-0':
                    state.corrupt_once_paths.remove(rel_path)
                    corrupt = True

            if state.supports_range and rng and rng.startswith('bytes='):
                spec = rng[6:].split(',', 1)[0]
                s_str, e_str = spec.split('-', 1)
                start = int(s_str) if s_str else 0
                end = int(e_str) if e_str else len(data) - 1
                end = min(end, len(data) - 1)
                payload = bytearray(data[start:end + 1])
                if corrupt and payload:
                    payload[0] ^= 0xFF
                drop_mid = False
                with state.lock:
                    if rel_path in state.drop_mid_once_paths and rng != 'bytes=0-0' and len(payload) > 1024:
                        state.drop_mid_once_paths.remove(rel_path)
                        drop_mid = True
                self.send_response(206)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Range', f'bytes {start}-{end}/{len(data)}')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                if drop_mid:
                    self.wfile.write(bytes(payload[:len(payload) // 2]))
                    self.close_connection = True
                    return
                self.wfile.write(bytes(payload))
                return

            payload = bytearray(data)
            if corrupt and payload:
                payload[0] ^= 0xFF
            self.send_response(200)
            if state.supports_range:
                self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(bytes(payload))

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            p = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # HF search
            if p == '/api/models' and 'search' in qs:
                q = qs['search'][0]
                self._send_json([
                    {'id': f'Org/{q}-7B', 'downloads': 12000, 'likes': 340},
                ])
                return

            # MS search
            if p == '/api/v1/models' and 'Name' in qs:
                q = qs['Name'][0]
                self._send_json({
                    'Code': 200,
                    'Data': {'Models': [{'Path': 'MSOrg', 'Name': f'{q}-Instruct', 'Downloads': 45000, 'Stars': 800}]},
                })
                return

            # HF model info
            if p == '/api/models/Org/DemoModel':
                self._send_json({'id': 'Org/DemoModel', 'gated': False, 'default_branch': 'main'})
                return

            # HF recursive tree
            if p == '/api/models/Org/DemoModel/tree/main':
                items = []
                for rel, raw in state.files.items():
                    if rel.endswith('.safetensors'):
                        items.append({
                            'type': 'file',
                            'path': rel,
                            'size': len(raw),
                            'oid': '0' * 40,
                            'lfs': {'oid': hashlib.sha256(raw).hexdigest(), 'size': len(raw), 'pointerSize': 130},
                        })
                    else:
                        items.append({
                            'type': 'file',
                            'path': rel,
                            'size': len(raw),
                            'oid': git_blob_sha1(raw),
                        })
                self._send_json(items)
                return

            # HF resolve (optionally 308 redirect to /cdn/...)
            prefix_hf = '/Org/DemoModel/resolve/main/'
            if p.startswith(prefix_hf):
                rel = urllib.parse.unquote(p[len(prefix_hf):])
                if state.use_308_redirect:
                    self.send_response(308)
                    self.send_header('Location', f'/cdn/{urllib.parse.quote(rel, safe="/")}')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                self._serve_blob(rel, is_cdn=False)
                return

            if p.startswith('/cdn/'):
                rel = urllib.parse.unquote(p[5:])
                self._serve_blob(rel, is_cdn=True)
                return

            # ModelScope files list
            if p == '/api/v1/models/MSOrg/DemoModel/repo/files':
                items = []
                for rel, raw in state.files.items():
                    items.append({
                        'Path': rel,
                        'Name': rel.rsplit('/', 1)[-1],
                        'Type': 'blob',
                        'Size': len(raw),
                        'Sha256': hashlib.sha256(raw).hexdigest(),
                        'IsLFS': rel.endswith('.safetensors'),
                    })
                self._send_json({'Code': 200, 'Data': {'Files': items}})
                return

            # ModelScope file download API
            if p == '/api/v1/models/MSOrg/DemoModel/repo':
                rel = (qs.get('FilePath') or [''])[0]
                self._serve_blob(rel, is_cdn=False)
                return

            self._send_json({'error': 'not found'}, 404)

    server = ThreadingHTTPServer(('127.0.0.1', 0), HubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f'http://127.0.0.1:{server.server_port}'


def wait_until(predicate, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class ParseSourceAndSecurityTests(unittest.TestCase):
    def test_parse_hf_and_ms_urls_and_names(self):
        p = parse_source('https://huggingface.co/Qwen/Qwen2.5-7B-Instruct')
        self.assertEqual((p['mode'], p['source'], p['repo_id'], p['endpoint']),
                         ('repo', 'huggingface', 'Qwen/Qwen2.5-7B-Instruct', 'https://huggingface.co'))

        p = parse_source('https://hf-mirror.com/Qwen/Qwen2.5-7B-Instruct/tree/v1.0/sub')
        self.assertEqual((p['source'], p['endpoint'], p['revision'], p['subpath']),
                         ('huggingface', 'https://hf-mirror.com', 'v1.0', 'sub'))

        p = parse_source('https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/blob/main/config.json')
        self.assertEqual((p['single_file'], p['revision']), ('config.json', 'main'))

        p = parse_source('https://www.modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct/files')
        self.assertEqual((p['source'], p['repo_id'], p['endpoint']),
                         ('modelscope', 'Qwen/Qwen2.5-7B-Instruct', 'https://www.modelscope.cn'))

        p = parse_source('https://www.modelscope.cn/api/v1/models/Qwen/Qwen2.5-7B-Instruct/repo?Revision=master&FilePath=config.json')
        self.assertEqual((p['source'], p['repo_id'], p['revision'], p['single_file']),
                         ('modelscope', 'Qwen/Qwen2.5-7B-Instruct', 'master', 'config.json'))

        p = parse_source('ms:deepseek-ai/DeepSeek-R1@v2')
        self.assertEqual((p['source'], p['repo_id'], p['revision']),
                         ('modelscope', 'deepseek-ai/DeepSeek-R1', 'v2'))

        p = parse_source('hf-mirror:Org/Model')
        self.assertEqual((p['source'], p['endpoint'], p['repo_id']),
                         ('huggingface', 'https://hf-mirror.com', 'Org/Model'))

        p = parse_source('Qwen2.5-7B')
        self.assertEqual((p['mode'], p['query']), ('search', 'Qwen2.5-7B'))

    def test_ssrf_and_invalid_urls_rejected(self):
        for bad in (
            'http://huggingface.co/Org/Model',
            'https://127.0.0.1/Org/Model',
            'https://169.254.169.254/Org/Model',
            'https://evil.example.com/Org/Model',
            'https://huggingface.co/datasets/Org/DS',
            'Org/../../etc',
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_source(bad)

    def test_redirect_handler_handles_308_strips_auth_and_blocks_ssrf(self):
        handler = SafeRedirectHandler(allow_unsafe=False)
        req = Mock()
        req.full_url = 'https://huggingface.co/Org/Model/resolve/main/a.bin'
        req.origin_req_host = 'huggingface.co'
        req.get_method.return_value = 'GET'
        req.headers = {'Authorization': 'Bearer hf_secret', 'Range': 'bytes=0-10', 'Host': 'huggingface.co'}

        # Cross-origin 308 strips Authorization & Host, keeps Range
        redirected = handler.redirect_request(req, None, 308, 'Permanent Redirect', {}, 'https://cdn.hf.co/blob/123')
        self.assertEqual(redirected.full_url, 'https://cdn.hf.co/blob/123')
        hdrs = {k.lower(): v for k, v in redirected.headers.items()}
        self.assertNotIn('authorization', hdrs)
        self.assertNotIn('host', hdrs)
        self.assertEqual(hdrs.get('range'), 'bytes=0-10')

        # Redirect to loopback or metadata IP blocked
        for target in ('https://127.0.0.1/secret', 'https://169.254.169.254/latest', 'http://cdn.hf.co/blob'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                handler.redirect_request(req, None, 302, 'Found', {}, target)

    def test_redact_proxy_url(self):
        self.assertEqual(_redact_proxy_url('http://user:pass%40123@10.0.0.1:8080'), 'http://***@10.0.0.1:8080')
        self.assertEqual(_redact_proxy_url('http://10.0.0.1:23'), 'http://10.0.0.1:23')


class WeightDownloaderEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.weights_dir = self.root / 'weights'
        self.weights_dir.mkdir()
        self.home_root = self.root / 'home'
        (self.home_root / 'alice').mkdir(parents=True)
        (self.home_root / 'bob').mkdir(parents=True)
        self.store = Store(self.root / 'manager.sqlite3')
        self.alice = {'id': 'alice', 'role': 'user'}
        self.bob = {'id': 'bob', 'role': 'user'}
        self.admin = {'id': 'admin', 'role': 'admin'}

        # Construct realistic mini model repo with config, tokenizer, index, and 180 KiB safetensors shard
        self.shard_bytes = bytes((i * 31 + 7) % 256 for i in range(180 * 1024))
        self.config_bytes = json.dumps({'_name_or_path': 'Org/DemoModel', 'architectures': ['LlamaForCausalLM']}).encode()
        self.tokenizer_bytes = json.dumps({'version': '1.0'}).encode()
        self.index_bytes = json.dumps({'weight_map': {'layer.0': 'model-00001-of-00001.safetensors'}}).encode()
        self.repo_files = {
            'config.json': self.config_bytes,
            'tokenizer.json': self.tokenizer_bytes,
            'model.safetensors.index.json': self.index_bytes,
            'model-00001-of-00001.safetensors': self.shard_bytes,
        }

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def _make_downloader(self, **kwargs):
        defaults = dict(
            weights_dir=self.weights_dir,
            allow_unsafe_endpoints=True,
            segment_threshold=32 * 1024,
            chunk_size=32 * 1024,
            retry_backoff_base=0.01,
            stagger_seconds=0.0,
        )
        defaults.update(kwargs)
        return WeightDownloader(self.store, **defaults)

    def test_path_validation_and_disk_assessment(self):
        fake_usage = SimpleNamespace(total=100 * 1024 ** 3, used=90 * 1024 ** 3, free=10 * 1024 ** 3)
        dl = self._make_downloader(disk_usage_fn=lambda _: fake_usage)

        # Only subdirectories inside weights_dir are permitted
        self.assertTrue(dl.validate_target_dir(self.alice, str(self.weights_dir / 'Qwen')).endswith('Qwen'))
        self.assertEqual(len(dl.storage_locations(self.alice)), 1)
        self.assertEqual(dl.storage_locations(self.alice)[0]['path'], str(self.weights_dir))

        # Invalid: weights root itself, home directory paths, outside paths, relative path, traversal
        for bad in (
            str(self.weights_dir),
            str(self.home_root / 'alice' / 'models' / 'm1'),
            str(self.home_root / 'bob' / 'm1'),
            '/home/alice/weights/Qwen',
            'relative/path',
            str(self.weights_dir / '..' / 'escape'),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dl.validate_target_dir(self.alice, bad)

        # Disk checks: ok / low / insufficient
        target = str(self.weights_dir / 'DiskModel')
        ok_disk = dl.assess_disk(target, [{'path': 'a.bin', 'size': 2 * 1024 ** 3}])
        self.assertEqual(ok_disk['status'], 'ok')
        self.assertTrue(ok_disk['can_download'])

        low_disk = dl.assess_disk(target, [{'path': 'a.bin', 'size': int(9.5 * 1024 ** 3)}])
        self.assertEqual(low_disk['status'], 'low')
        self.assertTrue(low_disk['can_download'])

        bad_disk = dl.assess_disk(target, [{'path': 'a.bin', 'size': 12 * 1024 ** 3}])
        self.assertEqual(bad_disk['status'], 'insufficient')
        self.assertFalse(bad_disk['can_download'])

    def test_duplicate_detection_blocks_redundant_download_and_writes_source_meta(self):
        hub_state = MockHubState(self.repo_files, supports_range=True)
        server, thread, base_url = start_mock_hub(hub_state)
        dl = self._make_downloader()
        try:
            # 1. Existing complete model under a DIFFERENT directory name with same config & shard
            existing = self.weights_dir / 'Demo_Model_Renamed'
            existing.mkdir()
            (existing / 'config.json').write_bytes(self.config_bytes)
            (existing / 'tokenizer.json').write_bytes(self.tokenizer_bytes)
            (existing / 'model.safetensors.index.json').write_bytes(self.index_bytes)
            (existing / 'model-00001-of-00001.safetensors').write_bytes(self.shard_bytes)

            # 2. Existing incomplete directory (config only, missing shards)
            hollow = self.weights_dir / 'Demo-Model-Incomplete'
            hollow.mkdir()
            (hollow / 'config.json').write_bytes(self.config_bytes)
            (hollow / 'model.safetensors.index.json').write_bytes(self.index_bytes)

            # 3. Different quantization model must NOT be treated as duplicate
            fp8 = self.weights_dir / 'Other-FP8'
            fp8.mkdir()
            (fp8 / 'config.json').write_text(json.dumps({
                'model_type': 'llama',
                'architectures': ['LlamaForCausalLM'],
                'quantization_config': {'quant_method': 'fp8'},
            }))
            (fp8 / 'model-00001-of-00001.safetensors').write_bytes(b'fp8-weights')

            plan = dl.resolve(self.alice, f'{base_url}/Org/DemoModel')
            self.assertTrue(plan['has_blocking_duplicate'])
            dup_paths = [d['path'] for d in plan['duplicates']]
            self.assertIn(str(existing.resolve()), dup_paths)
            self.assertIn(str(hollow.resolve()), dup_paths)
            self.assertNotIn(str(fp8.resolve()), dup_paths)

            exact_dup = next(d for d in plan['duplicates'] if d['path'] == str(existing.resolve()))
            self.assertEqual(exact_dup['match_level'], 'exact')
            self.assertTrue(exact_dup['is_complete'])
            self.assertTrue(any('权重文件' in r for r in exact_dup['reasons']))
            self.assertTrue(any('config.json' in r for r in exact_dup['reasons']))

            hollow_dup = next(d for d in plan['duplicates'] if d['path'] == str(hollow.resolve()))
            self.assertFalse(hollow_dup['is_complete'])
            self.assertTrue(hollow_dup['can_resume_here'])

            # Starting without allow_duplicate must be blocked
            with self.assertRaises(ValueError) as ctx:
                dl.start(self.alice, {'query': f'{base_url}/Org/DemoModel', 'threads': 2})
            self.assertIn('重复', str(ctx.exception))

            # Explicit allow_duplicate=True proceeds and persists .gpu-manager-source.json
            job = dl.start(self.alice, {
                'query': f'{base_url}/Org/DemoModel',
                'target_dir': str(self.weights_dir / 'DemoModelCopy'),
                'threads': 2,
                'allow_duplicate': True,
            })
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'completed', timeout=15))
            meta_file = self.weights_dir / 'DemoModelCopy' / SOURCE_META_FILE
            self.assertTrue(meta_file.is_file())
            saved = json.loads(meta_file.read_text(encoding='utf-8'))
            self.assertEqual(saved['source'], 'huggingface')
            self.assertEqual(saved['repo_id'], 'Org/DemoModel')
            self.assertEqual(saved['url'], 'https://huggingface.co/Org/DemoModel')
        finally:
            dl.shutdown()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_hf_multithread_308_redirect_recovery_and_verification(self):
        hub_state = MockHubState(self.repo_files, supports_range=True, use_308_redirect=True)
        hub_state.fail_once_paths.add('model-00001-of-00001.safetensors')
        hub_state.drop_mid_once_paths.add('model-00001-of-00001.safetensors')
        hub_state.corrupt_once_paths.add('config.json')

        server, thread, base_url = start_mock_hub(hub_state)
        completed_cb = threading.Event()
        dl = self._make_downloader(on_complete=completed_cb.set)
        try:
            plan = dl.resolve(self.alice, f'{base_url}/Org/DemoModel', token='hf_test_secret')
            self.assertEqual(plan['mode'], 'resolved')
            self.assertEqual(plan['source'], 'huggingface')
            self.assertTrue(plan['supports_range'])
            self.assertEqual(plan['file_count'], 4)
            self.assertEqual(plan['sha256_count'], 1)
            self.assertEqual(plan['git_oid_count'], 3)
            self.assertTrue(plan['disk']['can_download'])

            job = dl.start(self.alice, {
                'query': f'{base_url}/Org/DemoModel',
                'threads': 4,
                'token': 'hf_test_secret',
            })
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'completed', timeout=15))
            done = dl.get_job(self.alice, job['id'])
            self.assertEqual(done['verified_files'], 4)
            self.assertEqual(done['verification']['status'], 'passed')
            self.assertEqual(done['verification']['sha256_checked'], 1)
            self.assertEqual(done['verification']['git_oid_checked'], 3)
            self.assertTrue(done['verification']['safetensors_index_ok'])
            self.assertTrue(done['verification']['config_ok'])

            target = Path(done['target_dir'])
            self.assertEqual((target / 'model-00001-of-00001.safetensors').read_bytes(), self.shard_bytes)
            self.assertEqual((target / 'config.json').read_bytes(), self.config_bytes)
            self.assertFalse((target / INCOMPLETE_MARKER).exists())
            self.assertTrue(model_ready(target)[0])
            self.assertTrue(completed_cb.wait(timeout=2))

            # Verify token never persisted to SQLite weight_downloads or audit logs
            with self.store.lock:
                raw_dl = json.dumps([dict(r) for r in self.store.db.execute('SELECT * FROM weight_downloads').fetchall()])
                raw_logs = json.dumps([dict(r) for r in self.store.db.execute('SELECT * FROM logs').fetchall()])
            self.assertNotIn('hf_test_secret', raw_dl)
            self.assertNotIn('hf_test_secret', raw_logs)

            # Confirm multiple Range chunk requests were made for the large shard
            shard_ranges = [r for p, r, _ in hub_state.requests if 'model-00001-of-00001.safetensors' in p and r and r != 'bytes=0-0']
            self.assertGreaterEqual(len(shard_ranges), 6)
        finally:
            dl.shutdown()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_modelscope_resume_skips_valid_files_and_completed_chunks(self):
        hub_state = MockHubState(self.repo_files, supports_range=True)
        server, thread, base_url = start_mock_hub(hub_state)
        dl = self._make_downloader()
        try:
            target = self.weights_dir / 'MSResume'
            target.mkdir(parents=True)
            # Pre-populate valid config.json (should be skipped!) and corrupted tokenizer.json (should be re-downloaded!)
            (target / 'config.json').write_bytes(self.config_bytes)
            (target / 'tokenizer.json').write_bytes(b'corrupted!')

            # Pre-populate .part and .part.meta.json with first 2 of 6 chunks already completed!
            chunk_size = 32 * 1024
            part_buf = bytearray(len(self.shard_bytes))
            part_buf[:2 * chunk_size] = self.shard_bytes[:2 * chunk_size]
            (target / 'model-00001-of-00001.safetensors.part').write_bytes(bytes(part_buf))
            (target / 'model-00001-of-00001.safetensors.part.meta.json').write_text(json.dumps({
                'size': len(self.shard_bytes),
                'digest': hashlib.sha256(self.shard_bytes).hexdigest(),
                'chunk_size': chunk_size,
                'total_chunks': 6,
                'done': [0, 1],
            }))

            # While incomplete marker exists, idle.model_ready MUST report not ready
            (target / INCOMPLETE_MARKER).write_text('{}')
            self.assertEqual(model_ready(target), (False, 'download in progress'))

            plan = dl.resolve(self.alice, 'MSOrg/DemoModel', source='modelscope', endpoint=base_url, target_dir=str(target))
            self.assertEqual(plan['source'], 'modelscope')
            self.assertEqual(plan['disk']['existing_files'], 1)  # config.json matches size
            self.assertEqual(plan['disk']['partial_bytes'], len(self.shard_bytes))

            hub_state.requests.clear()
            job = dl.start(self.alice, {
                'query': 'MSOrg/DemoModel',
                'source': 'modelscope',
                'endpoint': base_url,
                'target_dir': str(target),
                'threads': 4,
            })
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'completed', timeout=15))
            done = dl.get_job(self.alice, job['id'])
            self.assertEqual(done['skipped_files'], 1)
            self.assertEqual(done['verification']['status'], 'passed')
            self.assertEqual((target / 'model-00001-of-00001.safetensors').read_bytes(), self.shard_bytes)
            self.assertEqual((target / 'tokenizer.json').read_bytes(), self.tokenizer_bytes)

            # Chunks 0 and 1 (bytes=0-32767, bytes=32768-65535) must NOT have been re-fetched!
            shard_ranges = [r for p, r, _ in hub_state.requests if 'model-00001-of-00001.safetensors' in p and r and r != 'bytes=0-0']
            self.assertNotIn('bytes=0-32767', shard_ranges)
            self.assertNotIn('bytes=32768-65535', shard_ranges)
            self.assertEqual(len(shard_ranges), 4)  # Only chunks 2, 3, 4, 5!

            # Manual re-verify detects tampering
            (target / 'config.json').write_bytes(b'tampered' + b' ' * (len(self.config_bytes) - 8))
            rechecked = dl.control(self.alice, job['id'], 'verify')
            self.assertEqual(rechecked['verification']['status'], 'failed')
        finally:
            dl.shutdown()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_non_range_fallback_and_search_candidates(self):
        hub_state = MockHubState(self.repo_files, supports_range=False)
        server, thread, base_url = start_mock_hub(hub_state)
        dl = self._make_downloader()
        try:
            cand = dl.resolve(self.alice, 'Qwen2.5', source='huggingface', endpoint=base_url)
            self.assertEqual(cand['mode'], 'candidates')
            self.assertEqual(cand['candidates'][0]['repo_id'], 'Org/Qwen2.5-7B')

            plan = dl.resolve(self.alice, 'Org/DemoModel', source='huggingface', endpoint=base_url)
            self.assertFalse(plan['supports_range'])

            job = dl.start(self.alice, {
                'query': 'Org/DemoModel',
                'source': 'huggingface',
                'endpoint': base_url,
                'threads': 4,
            })
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'completed', timeout=15))
            done = dl.get_job(self.alice, job['id'])
            self.assertEqual(done['verification']['status'], 'passed')
            self.assertEqual((Path(done['target_dir']) / 'model-00001-of-00001.safetensors').read_bytes(), self.shard_bytes)
        finally:
            dl.shutdown()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_pause_resume_cancel_and_control_permissions(self):
        pause_gate = threading.Event()
        chunk_entered = threading.Event()

        def hook(rel_path, rng):
            if rel_path == 'model-00001-of-00001.safetensors' and rng and rng != 'bytes=0-0':
                chunk_entered.set()
                pause_gate.wait(timeout=3)

        hub_state = MockHubState(self.repo_files, supports_range=True)
        hub_state.pause_hook = hook
        server, thread, base_url = start_mock_hub(hub_state)
        dl = self._make_downloader()
        try:
            shared_dir = str(self.weights_dir / 'PauseDemo')
            job = dl.start(self.alice, {
                'query': 'MSOrg/DemoModel',
                'source': 'modelscope',
                'endpoint': base_url,
                'target_dir': shared_dir,
                'threads': 2,
            })
            self.assertTrue(chunk_entered.wait(timeout=5))

            # All users can see shared /data/weights downloads to avoid duplication; only owner/admin can control
            self.assertEqual(len(dl.list_jobs(self.bob)['downloads']), 1)
            self.assertFalse(dl.list_jobs(self.bob)['downloads'][0]['can_control'])
            with self.assertRaises(ValueError):
                dl.control(self.bob, job['id'], 'pause')
            self.assertTrue(dl.list_jobs(self.admin)['downloads'][0]['can_control'])

            # Pause, release hook, verify paused state
            dl.control(self.alice, job['id'], 'pause')
            pause_gate.set()
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'paused', timeout=10))

            # Resume without pause hook -> completes and verifies!
            hub_state.pause_hook = None
            dl.control(self.alice, job['id'], 'resume')
            self.assertTrue(wait_until(lambda: dl.get_job(self.alice, job['id'])['status'] == 'completed', timeout=15))

            # Remove completed record (files remain intact on disk)
            dl.control(self.alice, job['id'], 'remove')
            self.assertEqual(dl.list_jobs(self.alice)['downloads'], [])
            self.assertTrue((Path(shared_dir) / 'config.json').is_file())
        finally:
            pause_gate.set()
            dl.shutdown()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_http_api_routes_and_auth(self):
        hub_state = MockHubState(self.repo_files, supports_range=True)
        server, thread, base_url = start_mock_hub(hub_state)
        app = App(self.root / 'state', Path(__file__).resolve().parents[1] / 'static', weights_dir=self.weights_dir)
        app.weights.allow_unsafe_endpoints = True
        app.weights.segment_threshold = 32 * 1024
        app.weights.chunk_size = 32 * 1024
        app.weights.retry_backoff_base = 0.01
        app.weights.stagger_seconds = 0.0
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
            # Unauthenticated rejected
            _, code = call('GET', '/api/weights/downloads', user=None)
            self.assertEqual(code, 401)

            # Resolve via HTTP API
            data, code = call('POST', '/api/weights/resolve', {'query': 'MSOrg/DemoModel', 'source': 'modelscope', 'endpoint': base_url})
            self.assertEqual(code, 200)
            self.assertEqual(data['mode'], 'resolved')

            # Instant path assess via HTTP API
            assessed, code = call('POST', '/api/weights/assess-path', {
                'target_dir': str(self.weights_dir / 'CustomDir'),
                'files': [{'path': 'config.json', 'size': 100}],
            })
            self.assertEqual(code, 200)
            self.assertEqual(assessed['disk']['status'], 'ok')

            # Start download via HTTP API
            started, code = call('POST', '/api/weights/downloads', {
                'query': 'MSOrg/DemoModel',
                'source': 'modelscope',
                'endpoint': base_url,
                'target_dir': str(self.weights_dir / 'ApiModel'),
                'threads': 4,
            })
            self.assertEqual(code, 200)
            self.assertTrue(wait_until(lambda: call('GET', '/api/weights/downloads/' + started['id'])[0]['status'] == 'completed', timeout=15))

            # List downloads via HTTP API
            listing, code = call('GET', '/api/weights/downloads')
            self.assertEqual(code, 200)
            self.assertEqual(len(listing['downloads']), 1)
            self.assertEqual(listing['downloads'][0]['verification']['status'], 'passed')
        finally:
            app.weights.shutdown()
            app.store.db.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
