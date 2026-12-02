import json
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from gpumanager.runner import Runner, _container_owner, _mount_mapped_owner
from gpumanager.scheduler import Scheduler, directory_owner, process_owner
from gpumanager.server import App, format_kill_notice
from gpumanager.storage import Store

NOW = 1800000000


class ProcessOwnershipTests(unittest.TestCase):
    def test_process_owner_priority_order(self):
        self.assertEqual(
            process_owner({
                'task_owner': 'alice',
                'docker_owner': 'bob',
                'owner': 'carol',
                'cwd': '/home/dave/work',
            }),
            'alice',
        )
        self.assertEqual(
            process_owner({'docker_owner': 'bob', 'cwd': '/workspace'}),
            'bob',
        )
        self.assertEqual(
            process_owner({'cwd': '/home/dave/work'}),
            'dave',
        )
        self.assertEqual(directory_owner('/home/dave'), 'dave')
        self.assertEqual(directory_owner('/home/dave/'), 'dave')
        self.assertIsNone(directory_owner('/home'))
        self.assertIsNone(directory_owner('/home/root'))
        self.assertIsNone(directory_owner('/home/root/work'))
        self.assertIsNone(process_owner({'cwd': '/root/work'}))

    def test_container_owner_resolution(self):
        # Explicit label takes precedence
        self.assertEqual(
            _container_owner({'gpu-manager.owner': 't00965291'}, [{'Source': '/home/other/work'}], '/app', '0:0'),
            't00965291',
        )
        # Single /home/<user> bind mount identifies container owner
        self.assertEqual(
            _container_owner({}, [{'Source': '/home/t00965291/bench'}], '/workspace', 'root'),
            't00965291',
        )
        # Ambiguous mounts across multiple users fall back to workdir/user
        self.assertIsNone(
            _container_owner({}, [{'Source': '/home/alice/a'}, {'Source': '/home/bob/b'}], '/workspace', '0:0'),
        )
        # Workdir under /home/<user>
        self.assertEqual(
            _container_owner({}, [], '/home/alice/work', 'root'),
            'alice',
        )
        # Non-root container user
        self.assertEqual(
            _container_owner({}, [], '/app', 'alice:users'),
            'alice',
        )
        # Root container with no /home mount or owner label returns None
        self.assertIsNone(_container_owner({}, [{'Source': '/data/weights'}], '/app', '0:0'))

    def test_runner_annotate_sets_task_and_docker_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(pathlib.Path(tmp) / 'state.db')
            try:
                s = Scheduler()
                r = s.agent('t00965291', 1, 3600, 'bench', NOW)
                r['managed'] = True
                r['tasks'] = ['job1']
                r['running_tasks'] = ['job1']
                runner = Runner(store, s)
                with store.lock, store.db:
                    store.db.execute(
                        'INSERT INTO jobs VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)',
                        ('job1', r['id'], 't00965291', '/home/t00965291/work', 'echo hi', 'running', NOW),
                    )
                cid_task = 'a' * 64
                cid_human = 'b' * 64
                runner.containers = {
                    cid_task: {'task': 'job1', 'running': True, 'owner': 't00965291'},
                    cid_human: {'task': None, 'running': True, 'owner': 'alice'},
                }
                cgroups = {
                    101: f'0::/system.slice/docker-{cid_task}.scope\n',
                    102: f'0::/system.slice/docker-{cid_human}.scope\n',
                    103: '0::/system.slice/gpu-manager-job-job1.service\n',
                    104: f'0::/system.slice/docker-{cid_task}.scope\n',
                }

                def fake_read_text(path_obj):
                    pid = int(path_obj.parent.name)
                    return cgroups[pid]

                procs = [
                    {'pid': 101, 'gpu': 0, 'uid': 0, 'cwd': '/workspace'},
                    {'pid': 102, 'gpu': 1, 'uid': 0, 'cwd': '/app'},
                    {'pid': 103, 'gpu': 0, 'uid': 1001, 'cwd': '/tmp'},
                    {'pid': 104, 'gpu': 0, 'uid': 0, 'cwd': '/root', 'internal': True},
                ]
                with patch('gpumanager.runner.pathlib.Path.read_text', fake_read_text):
                    runner.annotate(procs)

                self.assertEqual(procs[0]['task'], 'job1')
                self.assertEqual(procs[0]['task_owner'], 't00965291')
                self.assertEqual(procs[0]['docker_owner'], 't00965291')
                self.assertEqual(procs[1].get('docker_owner'), 'alice')
                self.assertNotIn('task', procs[1])
                self.assertEqual(procs[2]['task'], 'job1')
                self.assertEqual(procs[2]['task_owner'], 't00965291')
                # Internal service processes are never annotated as user tasks
                self.assertNotIn('task_owner', procs[3])
                self.assertNotIn('docker_owner', procs[3])
            finally:
                store.db.close()

    def test_root_docker_process_allowed_only_with_valid_lease(self):
        s = Scheduler()
        a = s.agent('t00965291', 1, 3600, 'bench', NOW)
        a['managed'] = True
        a['tasks'] = ['job1']
        a['running_tasks'] = ['job1']
        h = s.human('alice', 1, NOW, NOW + 3600, False, 'dev', NOW, cards=[1])

        valid_agent_root = {'pid': 10, 'gpu': 0, 'uid': 0, 'cwd': '/workspace', 'task': 'job1', 'task_owner': 't00965291'}
        valid_human_root = {'pid': 11, 'gpu': 1, 'uid': 0, 'cwd': '/app', 'docker_owner': 'alice'}
        wrong_card_root = {'pid': 12, 'gpu': 2, 'uid': 0, 'cwd': '/workspace', 'task': 'job1', 'task_owner': 't00965291'}
        unowned_root = {'pid': 13, 'gpu': 3, 'uid': 0, 'cwd': '/root'}

        illegal = s.tick(NOW, [valid_agent_root, valid_human_root, wrong_card_root, unowned_root])
        self.assertEqual(illegal, [wrong_card_root, unowned_root])
        self.assertEqual(a['seen_pids'], [10])
        self.assertEqual(h['seen_pids'], [11])

    def test_backfill_counts_valid_root_process_and_ignores_unowned_root(self):
        s = Scheduler()
        s.human('alice', 1, NOW, NOW + 1800, False, 'dev', NOW, cards=[4])
        app = App.__new__(App)
        app.scheduler = s
        app.lock = threading.RLock()
        app.sample = {
            'at': NOW,
            'processes': [
                {'gpu': 4, 'uid': 0, 'pid': 91, 'cwd': '/app', 'docker_owner': 'alice'},
                {'gpu': 5, 'uid': 0, 'pid': 92, 'cwd': '/root'},
            ],
        }
        result = app.backfill(NOW)
        self.assertNotIn(4, result['available_cards'])
        self.assertIn(5, result['available_cards'])

    def test_privileged_container_owner_resolution_and_pwd_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(pathlib.Path(tmp) / 'state.db')
            try:
                s = Scheduler()
                runner = Runner(store, s)
                cid_priv_shared = 'c' * 64
                cid_priv_mapped = 'd' * 64
                cid_priv_unowned = 'e' * 64
                runner.containers = {
                    cid_priv_shared: {
                        'task': None, 'running': True, 'owner': 'alice',
                        'explicit_owner': None, 'privileged': True,
                        'mounts': [{'Source': '/home', 'Destination': '/home'}],
                    },
                    cid_priv_mapped: {
                        'task': None, 'running': True, 'owner': None,
                        'explicit_owner': None, 'privileged': True,
                        'mounts': [
                            {'Source': '/home/alice/proj', 'Destination': '/workspace'},
                            {'Source': '/home/bob/data', 'Destination': '/data'},
                        ],
                    },
                    cid_priv_unowned: {
                        'task': None, 'running': True, 'owner': None,
                        'explicit_owner': None, 'privileged': True,
                        'mounts': [{'Source': '/data/weights', 'Destination': '/weights'}],
                    },
                }
                cgroups = {
                    201: f'0::/system.slice/docker-{cid_priv_shared}.scope\n',
                    202: f'0::/system.slice/docker-{cid_priv_shared}.scope\n',
                    203: f'0::/system.slice/docker-{cid_priv_mapped}.scope\n',
                    204: f'0::/system.slice/docker-{cid_priv_unowned}.scope\n',
                }

                def fake_read_text(path_obj):
                    pid = int(path_obj.parent.name)
                    if path_obj.name == 'cgroup':
                        return cgroups[pid]
                    raise OSError('no loginuid')

                procs = [
                    # Privileged container: real launching user (loginuid) wins over container mount owner
                    {'pid': 201, 'gpu': 0, 'uid': 0, 'cwd': '/workspace'},
                    # Privileged container with /home mount: process cwd /home/bob (home root) identifies bob
                    {'pid': 202, 'gpu': 1, 'uid': 0, 'cwd': '/home/bob'},
                    # Privileged container with multiple /home mounts: cwd /workspace/run maps to /home/alice/proj/run
                    {'pid': 203, 'gpu': 2, 'uid': 0, 'cwd': '/workspace/run'},
                    # Privileged root container with no user/mount/home cwd remains unowned
                    {'pid': 204, 'gpu': 3, 'uid': 0, 'cwd': '/root'},
                ]

                def fake_login_owner(pid):
                    return 'carol' if pid == 201 else None

                with patch('gpumanager.runner.pathlib.Path.read_text', fake_read_text), \
                     patch('gpumanager.runner._proc_login_owner', fake_login_owner), \
                     patch('gpumanager.runner._uid_name', return_value=None):
                    runner.annotate(procs)

                self.assertEqual(procs[0].get('docker_owner'), 'carol')
                self.assertEqual(procs[1].get('docker_owner'), 'bob')
                self.assertEqual(procs[2].get('docker_owner'), 'alice')
                self.assertNotIn('docker_owner', procs[3])
                self.assertIsNone(process_owner(procs[3]))
            finally:
                store.db.close()

    def test_container_owner_env_and_mount_mapping(self):
        self.assertEqual(
            _container_owner({}, [], '/app', '0:0', ['PATH=/usr/bin|extra', 'SUDO_USER=alice']),
            'alice',
        )
        self.assertEqual(
            _container_owner({}, [], '/app', '0:0', ['HOME=/home/bob']),
            'bob',
        )
        self.assertEqual(
            _mount_mapped_owner('/workspace/exp', [{'Source': '/home/alice/work', 'Destination': '/workspace'}]),
            'alice',
        )

    def test_denial_reason_and_wall_kill_notice(self):
        s = Scheduler(gpu_count=4)
        s.human('alice', 2, NOW, NOW + 3600, True, 'train', NOW, cards=[0, 1])
        a = s.agent('bob', 1, 1800, 'eval', NOW)
        a['managed'] = True
        a['running_tasks'] = ['task1']
        s.tick(NOW, [])

        # Unknown owner
        r_unknown = s.denial_reason(None, 3, 100, NOW)
        self.assertIn('无法识别归属用户', r_unknown)
        # Wrong card for alice
        r_wrong = s.denial_reason('alice', 3, 101, NOW)
        self.assertIn('未分配的 GPU 3', r_wrong)
        self.assertIn('0,1', r_wrong)
        # Unmanaged process on bob's agent card
        r_unmanaged = s.denial_reason('bob', 2, 102, NOW, task=None)
        self.assertIn('受管任务', r_unmanaged)

        sample = {'cards': [{'index': i} for i in range(4)], 'processes': []}
        proc = {'pid': 999, 'name': 'python3', 'gpu': 3, 'owner': 'alice', 'cwd': '/home/alice'}
        notice = format_kill_notice(proc, r_wrong, s, sample, NOW, host='10.0.0.8')
        self.assertIn('PID 999', notice)
        self.assertIn('终止原因:', notice)
        self.assertIn('未分配的 GPU 3', notice)
        self.assertIn('排期规则:', notice)
        self.assertIn('当前占用:', notice)
        self.assertIn('alice(人工/独占', notice)
        self.assertIn('bob(Agent', notice)
        self.assertIn('无排期空闲卡: 3', notice)
        self.assertIn('https://10.0.0.8:8792/?view=schedule', notice)
        self.assertIn('https://10.0.0.8:8792/mcp', notice)


if __name__ == '__main__':
    unittest.main()
