import json,os,pathlib,tempfile,unittest
from unittest.mock import Mock,patch
from gpumanager.idle import IdleLoad,model_ready
from gpumanager.scheduler import Scheduler
from gpumanager import probe


def make_model(root,shards=2,complete=True):
    model=pathlib.Path(root)/'DeepSeek-V4.1-Flash'
    model.mkdir(parents=True)
    (model/'config.json').write_text('{}')
    (model/'tokenizer.json').write_text('{}')
    mapping={}
    for index in range(1,shards+1):
        name='model-%05d.safetensors'%index
        mapping['weight.%d'%index]=name
        (model/name).write_bytes(b'x' if complete or index<shards else b'')
    (model/'model.safetensors.index.json').write_text(json.dumps({'weight_map':mapping}))
    return model


def worker(pid=123):
    process=Mock(pid=pid); process.poll.return_value=None; return process


class IdleTests(unittest.TestCase):
    def setUp(self):
        # Unit tests must never adopt or stop a real container on a GPU host.
        patcher=patch.object(IdleLoad,'_check_stale',return_value=None)
        patcher.start(); self.addCleanup(patcher.stop)

    def test_reserved_card_stops_only_that_workers(self):
        idle=IdleLoad(); idle.enabled=True
        workers={i:Mock(pid=100+i) for i in range(2)}
        for p in workers.values(): p.poll.return_value=None
        idle.workers=workers.copy(); s=Scheduler(2)
        s.human('u',1,1800000000,1800001800,True,'',1800000000,[0])
        with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),patch('gpumanager.idle.subprocess.Popen') as spawn:
            idle.tick(1800000000,s,[{'pid':999,'gpu':1,'uid':0}])
        workers[0].terminate.assert_called_once()
        workers[1].terminate.assert_not_called()
        spawn.assert_not_called(); self.assertEqual(sorted(idle.workers),[1])

    def test_only_own_live_pids_classified_internal(self):
        idle=IdleLoad(); p=Mock(pid=123); p.poll.return_value=None; idle.workers={0:p}
        processes=[{'pid':123},{'pid':124}]; idle.annotate(processes)
        self.assertTrue(processes[0]['internal']); self.assertFalse(processes[1]['internal'])

    def test_root_process_does_not_displace_idle(self):
        idle=IdleLoad(); idle.enabled=True
        worker=Mock(pid=100); worker.poll.return_value=None; idle.workers={0:worker}
        with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),patch('gpumanager.idle.subprocess.Popen') as spawn:
            idle.tick(1800000000,Scheduler(1),[{'pid':999,'gpu':0,'uid':0,'cwd':'/root/work'}])
        worker.terminate.assert_not_called(); spawn.assert_not_called()
        self.assertIs(idle.workers[0],worker)

    def test_only_service_internal_exempt_at_signal_time(self):
        proc={'pid':1,'uid':0,'start_ticks':'100','cwd':'/root'}
        with patch.object(probe.os,'pidfd_open',return_value=99,create=True),patch.object(probe.os,'close'),patch.object(probe.signal,'pidfd_send_signal',create=True) as kill,patch.object(probe.signal,'SIGKILL',9,create=True),patch.object(probe,'proc_identity',return_value=dict(proc)):
            self.assertEqual(probe.terminate(proc),'killed')
            kill.assert_called_once()
        with patch.object(probe.os,'pidfd_open',return_value=99,create=True),patch.object(probe.signal,'pidfd_send_signal',create=True) as kill:
            self.assertEqual(probe.terminate({**proc,'internal':True}),'service_exempt')
            kill.assert_not_called()

class RandomIdleTests(unittest.TestCase):
    def setUp(self):
        patcher=patch.object(IdleLoad,'_check_stale',return_value=None)
        patcher.start(); self.addCleanup(patcher.stop)

    def make_idle(self, seed=0):
        import random
        idle=IdleLoad(random.Random(seed)); idle.enabled=True; idle.mode='random'
        return idle

    def test_fake_load_covers_every_idle_card_with_bounded_shared_parameters(self):
        profiles=set(); durations=set(); targets=[]
        for seed in range(40):
            idle=self.make_idle(seed)
            def worker(*args,**kwargs):
                p=Mock(); p.poll.return_value=None; return p
            with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),patch('gpumanager.idle.subprocess.Popen',side_effect=worker) as spawn:
                scheduler=Scheduler(8); scheduler.human('u',1,100,1900,True,'reserved',100,[0])
                idle.tick(100,scheduler,[{'gpu':0,'uid':0}])
                calls=[c.args[0] for c in spawn.call_args_list]
                self.assertEqual(len(calls),7)
                self.assertEqual(len({c[1] for c in calls}),7)
                self.assertNotIn('0',[c[1] for c in calls])
                self.assertEqual(len({tuple(c[2:]) for c in calls}),1)
                for c in calls:
                    self.assertTrue(1800<=int(c[2])<=7200)
                    self.assertTrue(73<=int(c[3])<=77)
                    self.assertTrue(71<=int(c[4])<=90)
                    self.assertTrue(c[5].startswith('vllm-test-'))
                    self.assertLessEqual(len(c[5]),15)
                durations.add(calls[0][2]); profiles.add(calls[0][5]); targets.append(int(calls[0][3]))
        self.assertAlmostEqual(sum(targets)/len(targets),75,delta=0.5)
        self.assertGreater(len(profiles),1); self.assertGreater(len(durations),1)

    def test_single_available_card_is_occupied(self):
        idle=self.make_idle()
        with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),patch('gpumanager.idle.subprocess.Popen') as spawn:
            scheduler=Scheduler(2); scheduler.human('u',1,100,1900,True,'reserved',100,[0])
            idle.tick(100,scheduler,[])
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][1],'1')
        self.assertEqual(list(idle.workers), [1])

    def test_new_idle_card_is_added_and_reserved_card_is_released(self):
        idle=self.make_idle()
        def worker(*args,**kwargs):
            p=Mock(); p.poll.return_value=None; return p
        with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),patch('gpumanager.idle.subprocess.Popen',side_effect=worker) as spawn:
            idle.tick(100,Scheduler(4),[])
            self.assertEqual(sorted(idle.workers),[0,1,2,3])
            scheduler=Scheduler(4); scheduler.human('u',1,100,1900,True,'reserved',100,[1])
            idle.tick(101,scheduler,[])
            self.assertEqual(sorted(idle.workers),[0,2,3])
            idle.tick(102,Scheduler(4),[])
            self.assertEqual(sorted(idle.workers),[0,1,2,3])
        self.assertEqual(spawn.call_count,5)

    def test_partial_preemption_keeps_unreserved_workers(self):
        idle=self.make_idle()
        idle.workers={i:Mock() for i in range(2)}
        idle.deadline=1000
        for proc in idle.workers.values(): proc.poll.return_value=None
        kept,stopped=idle.workers[0],idle.workers[1]
        idle.stop_cards([1])
        self.assertEqual(sorted(idle.workers),[0])
        stopped.terminate.assert_called_once()
        kept.terminate.assert_not_called()

    def test_deadline_failure_and_disable_release_batch(self):
        for reason in ('deadline','failure','disabled'):
            with self.subTest(reason=reason):
                idle=self.make_idle(); idle.deadline=100 if reason=='deadline' else 200
                idle.enabled=reason!='disabled'
                workers=[Mock(),Mock()]
                for p in workers: p.poll.return_value=None
                if reason=='failure': workers[0].poll.return_value=1
                idle.workers=dict(enumerate(workers))
                with patch('gpumanager.idle.pathlib.Path.is_file',return_value=False):
                    idle.tick(100,Scheduler(2),[])
                self.assertEqual(idle.workers,{})
                workers[1].terminate.assert_called_once()

    def test_spawn_failure_cleans_up_started_workers(self):
        idle=self.make_idle(); p=Mock(); p.poll.return_value=None
        with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),patch('gpumanager.idle.subprocess.Popen',side_effect=[p,OSError('failed')]):
            with self.assertRaises(OSError): idle.tick(100,Scheduler(2),[])
        p.terminate.assert_called_once(); self.assertEqual(idle.workers,{})


class ModelReadyTests(unittest.TestCase):
    def test_complete_checkpoint_is_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(model_ready(make_model(tmp)),(True,'complete'))

    def test_incomplete_shard_is_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            (model/'model-00002.safetensors').unlink()
            ready,reason=model_ready(model)
            self.assertFalse(ready); self.assertEqual(reason,'incomplete weight shards')

    def test_empty_shard_and_missing_config_are_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp,complete=False)
            self.assertFalse(model_ready(model)[0])
            (model/'model.safetensors.index.json').unlink()
            (model/'config.json').unlink()
            self.assertFalse(model_ready(model)[0])

    def test_index_cannot_escape_model_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            (model/'model.safetensors.index.json').write_text(
                json.dumps({'weight_map':{'w':'../outside.safetensors'}}))
            ready,reason=model_ready(model)
            self.assertFalse(ready); self.assertEqual(reason,'unsafe weight path')

    def test_active_download_is_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            (model/'model-00001.safetensors.aria2').write_text('{}')
            ready,reason=model_ready(model)
            self.assertFalse(ready); self.assertEqual(reason,'download in progress')

    def test_sharded_checkpoint_without_index_requires_every_shard(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=pathlib.Path(tmp)/'model'
            model.mkdir()
            (model/'config.json').write_text('{}')
            (model/'tokenizer_config.json').write_text('{}')
            first=model/'model-00001-of-00002.safetensors'
            second=model/'model-00002-of-00002.safetensors'
            first.write_bytes(b'x'); second.write_bytes(b'x')
            self.assertTrue(model_ready(model)[0])
            second.write_bytes(b'')
            self.assertFalse(model_ready(model)[0])
            second.unlink()
            self.assertFalse(model_ready(model)[0])


class VllmIdleTests(unittest.TestCase):
    def test_starts_vllm_in_host_network_with_stable_root_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            with patch.dict(os.environ,{'GPU_MANAGER_IDLE_MODE':'auto',
                                        'GPU_MANAGER_IDLE_VLLM_MODEL':str(model),
                                        'GPU_MANAGER_IDLE_VLLM_IMAGE':'vllm/test:latest',
                                        'GPU_MANAGER_IDLE_VLLM_MIN_CARDS':'2'}):
                idle=IdleLoad(); idle.enabled=True; idle.binary=str(pathlib.Path(tmp)/'missing')
                idle._stale_check_at=float('inf')
                idle._ports_free=lambda:True
                idle._vllm_runtime_ok=lambda:True
                with patch('gpumanager.idle.subprocess.run') as run,patch('gpumanager.idle.subprocess.Popen') as spawn:
                    def fake_run(command,*args,**kwargs):
                        if command[:2]==['docker','run']:
                            return Mock(returncode=0,stdout='deadbeef\n',stderr='')
                        if command[:2]==['docker','inspect']:
                            return Mock(returncode=0,stdout='true|\n',stderr='')
                        return Mock(returncode=0,stdout='',stderr='')
                    run.side_effect=fake_run
                    idle.tick(100,Scheduler(2),[])
            spawn.assert_not_called()
            self.assertEqual(idle.vllm['container'],'deadbeef')
            self.assertEqual(idle.vllm['cards'],[0,1])
            command=next(call.args[0] for call in run.call_args_list if call.args[0][:2]==['docker','run'])
            self.assertEqual(command[:2],['docker','run'])
            self.assertIn('gpu-manager.idle=vllm',command)
            self.assertIn('gpu-manager.idle.cards=0,1',command)
            self.assertIn('--network',command); self.assertIn('host',command)
            self.assertEqual(command[command.index('--gpus')+1],'"device=0,1"')
            self.assertEqual(command[command.index('--user')+1],'0:0')
            self.assertEqual(command[command.index('--port')+1],'8800')
            self.assertEqual(command[command.index('--host')+1],'127.0.0.1')
            self.assertEqual(command[command.index('--model')+1],'/models/deepseek-flash')
            self.assertIn(str(model)+':/models/deepseek-flash:ro',command)
            self.assertEqual(command[command.index('--tensor-parallel-size')+1],'2')
            self.assertEqual(command[command.index('--served-model-name')+1],'deepseek-flash')
            self.assertIn('deepseek-v4-flash',command)
            self.assertIn('dsv4.1flash+vision',command)
            self.assertEqual(command[command.index('--reasoning-parser')+1],'deepseek_v41')
            self.assertEqual(command[command.index('--tool-call-parser')+1],'deepseek_v41')
            self.assertIn('--enable-auto-tool-choice',command)
            self.assertEqual(command[command.index('--tokenizer-mode')+1],'deepseek_v41')
            self.assertEqual(command[command.index('--engram-config')+1],'{"cpu_offload":true}')
            self.assertEqual(command[command.index('--max-num-batched-tokens')+1],'4096')
            self.assertEqual(command[command.index('--mm-encoder-tp-mode')+1],'data')
            self.assertEqual(command[command.index('--gpu-memory-utilization')+1],'0.92')
            self.assertEqual(command[command.index('--max-model-len')+1],'1048576')
            self.assertEqual(command[command.index('--limit-mm-per-prompt')+1],'{"image":64}')
            self.assertIn('VLLM_USE_V2_MODEL_RUNNER=1',command)
            self.assertIn('PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True',command)
            self.assertIn('VLLM_ENGINE_READY_TIMEOUT_S=3600',command)
            self.assertNotIn('--trust-remote-code',command)
            self.assertIn('--enable-prefix-caching',command)

    def test_missing_weights_fall_back_to_synthetic_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ,{'GPU_MANAGER_IDLE_MODE':'auto',
                                        'GPU_MANAGER_IDLE_VLLM_MODEL':str(pathlib.Path(tmp)/'absent')}):
                idle=IdleLoad(); idle.enabled=True
                idle._stale_check_at=float('inf')
                with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),\
                     patch('gpumanager.idle.subprocess.Popen',side_effect=lambda *a,**k:worker()) as spawn:
                    idle.tick(100,Scheduler(2),[])
            self.assertEqual(spawn.call_count,2)
            for call in spawn.call_args_list:
                self.assertTrue(call.args[0][-1].startswith('vllm-test-'))

    def test_missing_runtime_does_not_pass_ready_model_to_synthetic_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            with patch.dict(os.environ,{'GPU_MANAGER_IDLE_MODE':'auto',
                                        'GPU_MANAGER_IDLE_VLLM_MODEL':str(model),
                                        'GPU_MANAGER_IDLE_VLLM_MIN_CARDS':'2'}):
                idle=IdleLoad(); idle.enabled=True; idle.binary=str(pathlib.Path(tmp)/'missing')
                idle._stale_check_at=float('inf')
                idle._vllm_runtime_ok=lambda:False
                idle._ports_free=lambda:True
                with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),\
                     patch('gpumanager.idle.subprocess.Popen',side_effect=lambda *a,**k:worker()) as spawn:
                    idle.tick(100,Scheduler(2),[])
            self.assertEqual(spawn.call_count,2)
            self.assertIsNone(idle.vllm)

    def test_occupied_port_falls_back_without_starting_vllm(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            with patch.dict(os.environ,{'GPU_MANAGER_IDLE_MODE':'auto',
                                        'GPU_MANAGER_IDLE_VLLM_MODEL':str(model),
                                        'GPU_MANAGER_IDLE_VLLM_MIN_CARDS':'2'}):
                idle=IdleLoad(); idle.enabled=True; idle.binary=str(pathlib.Path(tmp)/'missing')
                idle._stale_check_at=float('inf')
                idle._vllm_runtime_ok=lambda:True
                idle._ports_free=lambda:False
                with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),\
                     patch('gpumanager.idle.subprocess.Popen',side_effect=lambda *a,**k:worker()) as spawn:
                    idle.tick(100,Scheduler(2),[])
            self.assertIsNone(idle.vllm); self.assertEqual(spawn.call_count,2)

    def test_reservation_preempts_vllm_before_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            idle=IdleLoad(); idle.enabled=True; idle.binary=str(pathlib.Path(tmp)/'missing')
            idle._stale_check_at=float('inf')
            idle.vllm={'container':'cid','cards':[0,1],'started':1700,'ready':True,'model':'m','tp':2}
            scheduler=Scheduler(2)
            scheduler.human('u',1,1800,3600,True,'reserved',1750,[0])
            with patch('gpumanager.idle.subprocess.run') as run,patch('gpumanager.idle.subprocess.Popen') as spawn:
                run.return_value=Mock(returncode=0,stdout='',stderr='')
                idle.tick(1750,scheduler,[])
            self.assertIsNone(idle.vllm); spawn.assert_not_called()
            calls=[call.args[0] for call in run.call_args_list]
            self.assertTrue(any(call[:2]==['docker','stop'] for call in calls))

    def test_start_failure_falls_back_and_retries_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            model=make_model(tmp)
            with patch.dict(os.environ,{'GPU_MANAGER_IDLE_MODE':'auto',
                                        'GPU_MANAGER_IDLE_VLLM_MODEL':str(model),
                                        'GPU_MANAGER_IDLE_VLLM_MIN_CARDS':'2'}):
                idle=IdleLoad(); idle.enabled=True; idle.binary=str(pathlib.Path(tmp)/'missing')
                idle._stale_check_at=float('inf')
                idle._vllm_runtime_ok=lambda:True
                idle._ports_free=lambda:True
                with patch('gpumanager.idle.pathlib.Path.is_file',return_value=True),\
                     patch('gpumanager.idle.subprocess.Popen',side_effect=lambda *a,**k:worker()) as spawn,\
                     patch('gpumanager.idle.subprocess.run') as run:
                    run.return_value=Mock(returncode=1,stdout='',stderr='CUDA out of memory')
                    idle.tick(100,Scheduler(2),[])
            self.assertIsNone(idle.vllm); self.assertEqual(spawn.call_count,2)
            self.assertGreater(idle.vllm_next_try,100)

    def test_adopts_labelled_container_after_manager_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            idle=IdleLoad(); idle.enabled=True; idle.binary=str(pathlib.Path(tmp)/'missing')
            with patch.object(idle,'_vllm_model',return_value=('/models/dsv4.1flash','complete')),\
                 patch('gpumanager.idle.shutil.which',return_value='/usr/bin/docker'),\
                 patch.object(idle,'_named_container',return_value={'container':'cid','running':True,
                                                                    'label':'vllm','cards':[0,1]}),\
                 patch.object(idle,'_ensure_proxy',return_value=True),\
                 patch.object(idle,'_vllm_alive',return_value=True),\
                 patch.object(idle,'_vllm_healthy',return_value=True),\
                 patch('gpumanager.idle.subprocess.Popen') as spawn:
                idle.tick(100,Scheduler(2),[])
            self.assertIsNotNone(idle.vllm)
            self.assertEqual(idle.vllm['container'],'cid')
            self.assertTrue(idle.vllm['ready'])
            spawn.assert_not_called()

    def test_container_processes_are_marked_internal(self):
        idle=IdleLoad(); idle.vllm={'container':'container-id'}
        processes=[{'pid':7},{'pid':8}]
        with patch.object(idle,'_cgroup_contains',side_effect=lambda pid,container: pid==7):
            idle.annotate(processes)
        self.assertTrue(processes[0]['internal'])
        self.assertFalse(processes[1].get('internal',False))

    def test_vllm_cards_require_whole_free_devices(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ,{'GPU_MANAGER_IDLE_VLLM_MIN_CARDS':'2'}):
                idle=IdleLoad(); idle.enabled=True
            scheduler=Scheduler(2)
            self.assertEqual(idle._vllm_cards(100,scheduler,[{'gpu':1,'internal':False}]),[])
            self.assertEqual(idle._vllm_cards(100,scheduler,[{'gpu':1,'internal':True}]),[0,1])

    def test_malformed_extra_args_do_not_break_service_startup(self):
        with patch.dict(os.environ,{'GPU_MANAGER_IDLE_VLLM_EXTRA_ARGS':'"unclosed'}):
            idle=IdleLoad()
        self.assertEqual(idle.vllm_extra,[])
