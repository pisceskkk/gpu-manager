from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from gpumanager.docker_cleanup import DockerCleanupManager, parse_docker_time
from gpumanager.server import App, Handler
from gpumanager.storage import Store


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.123456789Z')


class FakeDockerEnv:
    """In-memory mock of Docker containers & images for deterministic cleanup testing."""

    def __init__(self, containers, images):
        self.containers = {c['Id']: dict(c) for c in containers}
        self.images = {i['Id']: dict(i) for i in images}
        self.calls = []

    def run(self, cmd, timeout=30):
        self.calls.append(list(cmd))
        if cmd[:4] == ['docker', 'ps', '-a', '-q']:
            return SimpleNamespace(returncode=0, stdout='\n'.join(self.containers.keys()) + '\n', stderr='')
        if cmd[:3] == ['docker', 'inspect', '--format']:
            ids = cmd[4:]
            lines = [json.dumps(self.containers[cid]) for cid in ids if cid in self.containers]
            return SimpleNamespace(returncode=0, stdout='\n'.join(lines) + '\n', stderr='')
        if cmd[:4] == ['docker', 'image', 'ls', '--no-trunc']:
            return SimpleNamespace(returncode=0, stdout='\n'.join(self.images.keys()) + '\n', stderr='')
        if cmd[:4] == ['docker', 'image', 'inspect', '--format']:
            ids = cmd[5:]
            lines = [json.dumps(self.images[iid]) for iid in ids if iid in self.images]
            return SimpleNamespace(returncode=0, stdout='\n'.join(lines) + '\n', stderr='')
        if cmd[:2] == ['docker', 'rm']:
            assert '-f' not in cmd and '--force' not in cmd, 'cleanup must never force-remove containers'
            cid = cmd[2]
            if cid in self.containers:
                if (self.containers[cid].get('State') or {}).get('Status') == 'running':
                    return SimpleNamespace(returncode=1, stdout='', stderr='cannot remove running container')
                del self.containers[cid]
                return SimpleNamespace(returncode=0, stdout=cid + '\n', stderr='')
            return SimpleNamespace(returncode=1, stdout='', stderr='no such container')
        if cmd[:3] == ['docker', 'image', 'rm']:
            assert '-f' not in cmd and '--force' not in cmd, 'cleanup must never force-remove images'
            targets = cmd[3:]
            removed_any = False
            for iid, img in list(self.images.items()):
                tags = img.get('RepoTags') or []
                if iid in targets or any(t in targets for t in tags):
                    # Refuse if still referenced by any container
                    if any(c.get('Image') == iid for c in self.containers.values()):
                        return SimpleNamespace(returncode=1, stdout='', stderr='image is being used by container')
                    del self.images[iid]
                    removed_any = True
            return SimpleNamespace(returncode=0 if removed_any else 1, stdout='', stderr='' if removed_any else 'no such image')
        raise AssertionError(f'unexpected docker cmd: {cmd}')


class DockerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'manager.sqlite3')
        self.alice = {'id': 'alice', 'role': 'user'}
        self.admin = {'id': 'admin', 'role': 'admin'}
        self.now = 1_800_000_000.0

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def _sample_env(self):
        day = 86400
        hour = 3600
        img_run = 'sha256:' + '1' * 64
        img_idle = 'sha256:' + '2' * 64
        img_recent_c = 'sha256:' + '3' * 64
        img_old_unused = 'sha256:' + '4' * 64
        img_fresh_unused = 'sha256:' + '5' * 64
        img_pulling = 'sha256:' + '6' * 64
        img_pattern = 'sha256:' + '7' * 64
        img_multi_tag = 'sha256:' + '8' * 64
        img_freed_by_c = 'sha256:' + '9' * 64

        containers = [
            {
                'Id': 'c_running_0001', 'Name': '/train-job', 'Image': img_run,
                'Created': _iso(self.now - 2 * day),
                'State': {'Status': 'running', 'ExitCode': 0, 'FinishedAt': '0001-01-01T00:00:00Z'},
                'Config': {'Image': 'vllm/vllm-openai:nightly', 'Labels': {}},
            },
            {
                'Id': 'c_exited_old_01', 'Name': '/old-run', 'Image': img_freed_by_c,
                'Created': _iso(self.now - 12 * day),
                'State': {'Status': 'exited', 'ExitCode': 0, 'FinishedAt': _iso(self.now - 8 * day)},
                'Config': {'Image': 'legacy/job:v1', 'Labels': {}},
            },
            {
                'Id': 'c_exited_recent', 'Name': '/recent-run', 'Image': img_recent_c,
                'Created': _iso(self.now - 5 * day),
                'State': {'Status': 'exited', 'ExitCode': 1, 'FinishedAt': _iso(self.now - 3 * day)},
                'Config': {'Image': 'recent/job:v2', 'Labels': {}},
            },
            {
                'Id': 'c_idle_exited_10d', 'Name': '/gpu-manager-idle-vllm', 'Image': img_idle,
                'Created': _iso(self.now - 15 * day),
                'State': {'Status': 'exited', 'ExitCode': 0, 'FinishedAt': _iso(self.now - 10 * day)},
                'Config': {'Image': 'vllm/vllm-openai:v0.33.0', 'Labels': {'gpu-manager.idle': 'vllm'}},
            },
        ]
        images = [
            {'Id': img_run, 'RepoTags': ['vllm/vllm-openai:nightly'], 'Size': 25 * 1024 ** 3, 'Created': _iso(self.now - 10 * day)},
            {'Id': img_idle, 'RepoTags': ['vllm/vllm-openai:v0.33.0'], 'Size': 24 * 1024 ** 3, 'Created': _iso(self.now - 20 * day)},
            {'Id': img_recent_c, 'RepoTags': ['recent/job:v2'], 'Size': 2 * 1024 ** 3, 'Created': _iso(self.now - 10 * day)},
            {'Id': img_old_unused, 'RepoTags': ['old/unused:1.0'], 'Size': 5 * 1024 ** 3, 'Created': _iso(self.now - 10 * day)},
            {'Id': img_fresh_unused, 'RepoTags': ['fresh/pulled:new'], 'Size': 3 * 1024 ** 3, 'Created': _iso(self.now - 2 * hour)},
            {'Id': img_pulling, 'RepoTags': ['vllm/vllm-openai:latest'], 'Size': 4 * 1024 ** 3, 'Created': _iso(self.now - 10 * day)},
            {'Id': img_pattern, 'RepoTags': ['myorg/base:cuda12'], 'Size': 6 * 1024 ** 3, 'Created': _iso(self.now - 10 * day)},
            {'Id': img_multi_tag, 'RepoTags': ['unused/a:1', 'unused/b:2'], 'Size': 1 * 1024 ** 3, 'Created': _iso(self.now - 10 * day)},
            {'Id': img_freed_by_c, 'RepoTags': ['legacy/job:v1'], 'Size': 2 * 1024 ** 3, 'Created': _iso(self.now - 15 * day)},
        ]
        return FakeDockerEnv(containers, images)

    def test_parse_docker_time(self):
        self.assertIsNone(parse_docker_time('0001-01-01T00:00:00Z'))
        self.assertIsNone(parse_docker_time(''))
        ts = parse_docker_time('2026-11-20T16:33:15.987654321Z')
        self.assertIsNotNone(ts)
        self.assertAlmostEqual(ts, datetime(2026, 11, 20, 16, 33, 15, 987654, tzinfo=timezone.utc).timestamp(), places=4)

    def test_preview_and_safe_cleanup_respects_all_protections(self):
        env = self._sample_env()
        on_done = Mock()
        mgr = DockerCleanupManager(
            self.store,
            now_fn=lambda: self.now,
            run_cmd=env.run,
            idle_image_fn=lambda: 'vllm/vllm-openai:v0.33.0',
            active_pulls_fn=lambda: ['vllm/vllm-openai:latest'],
            on_complete=on_done,
        )
        mgr.update_policy(self.admin, {
            'auto_prune_exited_containers': True,
            'exited_container_days': 7,
            'auto_prune_unused_images': True,
            'unused_image_min_age_hours': 24,
            'protect_idle_image': True,
            'protected_patterns': 'myorg/*',
        })

        state = mgr.get_state(self.admin)
        pv = state['preview']
        # Only old exited non-idle container is eligible (running, recent <7d, and idle vLLM are excluded!)
        self.assertEqual([c['name'] for c in pv['exited_containers']], ['old-run'])
        # Eligible images: old/unused:1.0, unused/a:1+unused/b:2, and legacy/job:v1 (freed once old-run is pruned)
        self.assertEqual(
            sorted(x['display_name'] for x in pv['unused_images']),
            ['legacy/job:v1', 'old/unused:1.0', 'unused/a:1, unused/b:2'],
        )
        prot_reasons = {x['display_name']: x['reason'] for x in pv['protected_images']}
        self.assertIn('运行中容器', prot_reasons['vllm/vllm-openai:nightly'])
        self.assertIn('空闲 vLLM', prot_reasons['vllm/vllm-openai:v0.33.0'])
        self.assertIn('未过期', prot_reasons['recent/job:v2'])
        self.assertIn('新镜像保护期', prot_reasons['fresh/pulled:new'])
        self.assertIn('正在拉取中', prot_reasons['vllm/vllm-openai:latest'])
        self.assertIn('受保护镜像规则', prot_reasons['myorg/base:cuda12'])

        # Execute combined cleanup
        res = mgr.run_cleanup(
            actor='admin', trigger='manual',
            prune_exited_containers=True, prune_unused_images=True, user=self.admin,
        )
        self.assertEqual(res['removed_containers'], 1)
        self.assertEqual(res['removed_images'], 3)
        self.assertEqual(res['reclaimed_bytes'], (5 + 1 + 2) * 1024 ** 3)
        self.assertEqual(res['error'], '')
        on_done.assert_called_once()

        # Verify surviving containers & images in FakeDockerEnv
        self.assertEqual(sorted(env.containers.keys()), ['c_exited_recent', 'c_idle_exited_10d', 'c_running_0001'])
        surviving_tags = sorted(t for img in env.images.values() for t in img['RepoTags'])
        self.assertEqual(surviving_tags, [
            'fresh/pulled:new',
            'myorg/base:cuda12',
            'recent/job:v2',
            'vllm/vllm-openai:latest',
            'vllm/vllm-openai:nightly',
            'vllm/vllm-openai:v0.33.0',
        ])
        # Multi-tag image removed by tag refs without -f
        self.assertIn(['docker', 'image', 'rm', 'unused/a:1', 'unused/b:2'], env.calls)

    def test_scheduled_tick_respects_enabled_flags_and_interval(self):
        env = self._sample_env()
        clock = [self.now]
        mgr = DockerCleanupManager(
            self.store,
            now_fn=lambda: clock[0],
            run_cmd=env.run,
            idle_image_fn=lambda: 'vllm/vllm-openai:v0.33.0',
        )
        # Disabled by default -> tick does nothing
        self.assertIsNone(mgr.tick())
        self.assertEqual(len(env.containers), 4)

        # Enable only exited container cleanup every 60 minutes
        mgr.update_policy(self.admin, {
            'auto_prune_exited_containers': True,
            'exited_container_days': 7,
            'auto_prune_unused_images': False,
            'interval_minutes': 60,
        })
        r1 = mgr.tick()
        self.assertIsNotNone(r1)
        self.assertEqual((r1['removed_containers'], r1['removed_images']), (1, 0))

        # Before 60 min passes -> skipped
        clock[0] += 30 * 60
        self.assertIsNone(mgr.tick())

        # Advance 5 more days so `c_exited_recent` (was 3 days old -> now 8 days old) expires!
        clock[0] += 5 * 86400
        r2 = mgr.tick()
        self.assertIsNotNone(r2)
        self.assertEqual(r2['removed_containers'], 1)
        self.assertNotIn('c_exited_recent', env.containers)
        self.assertEqual(len(mgr.recent_runs()), 2)

    def test_http_api_routes_and_admin_only_permissions(self):
        app = App(self.root / 'state', Path(__file__).resolve().parents[1] / 'static', weights_dir=self.root / 'weights')
        env = self._sample_env()
        app.docker_cleanup.run_cmd = env.run
        app.docker_cleanup.now_fn = lambda: self.now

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
            # Regular user can view state/preview, cannot modify policy or run cleanup (HTTP 403)
            st, code = call('GET', '/api/docker/cleanup', user=self.alice)
            self.assertEqual(code, 200)
            self.assertFalse(st['can_manage'])
            self.assertEqual(len(st['preview']['exited_containers']), 1)

            _, code = call('POST', '/api/docker/cleanup/policy', {'auto_prune_exited_containers': True}, user=self.alice)
            self.assertEqual(code, 403)
            _, code = call('POST', '/api/docker/cleanup/run', {'prune_exited_containers': True}, user=self.alice)
            self.assertEqual(code, 403)

            # Admin can save policy & trigger cleanup
            upd, code = call('POST', '/api/docker/cleanup/policy', {
                'auto_prune_exited_containers': True,
                'exited_container_days': 7,
                'auto_prune_unused_images': True,
            }, user=self.admin)
            self.assertEqual(code, 200)
            self.assertTrue(upd['policy']['auto_prune_exited_containers'])
            self.assertTrue(upd['policy']['auto_prune_unused_images'])

            run_resp, code = call('POST', '/api/docker/cleanup/run', {
                'prune_exited_containers': True,
                'prune_unused_images': False,
            }, user=self.admin)
            self.assertEqual(code, 200)
            self.assertEqual(run_resp['run']['removed_containers'], 1)
            self.assertEqual(len(run_resp['runs']), 1)
        finally:
            app.weights.shutdown()
            app.docker_images.shutdown()
            app.store.db.close()


if __name__ == '__main__':
    unittest.main()
