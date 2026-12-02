"""Opportunistic idle-GPU workload.

Preferred mode runs a root-owned vLLM OpenAI-compatible service on a stable
host port while the devices are idle, so the server can serve external traffic
outside reservations.  When the model weights, tokenizer, vLLM image or port
are not available, it falls back to the clearly labelled synthetic CUDA load
that this service used before.  Both variants yield the GPUs to reservations.
"""
import json,os,pathlib,random,re,shlex,shutil,socket,subprocess,sys,time,urllib.request
from .deepseek_api import DeepSeekProxy

PROFILES=('vllm-test-api','vllm-test-pref','vllm-test-dec','vllm-test-tp','vllm-test-kv')
VLLM_CONTAINER='gpu-manager-idle-vllm'
VLLM_LABEL='gpu-manager.idle'
VLLM_LABEL_VALUE='vllm'
DEFAULT_MODEL_CANDIDATES=('/data/weights/DeepSeek-V4.1-Flash',
                          '/data/weights/DeepSeek-V4.1-Flash-1017')
DEFAULT_IMAGE='vllm/vllm-openai:v0.33.0'
SERVED_NAME='deepseek-flash'
SERVED_ALIASES=('deepseek-flash','deepseek-v4-flash','deepseek-v4-flash-vision-exp',
                'dsv4.1flash','deepseek-v4.1-flash','dsv4.1flash+vision')


def log(message):
    print('gpu-manager idle: '+message,file=sys.stderr,flush=True)


def model_ready(path):
    """Return (ready, reason).  A partially downloaded checkpoint must never
    start vLLM; it intentionally falls back to synthetic load instead."""
    root=pathlib.Path(path)
    try:
        if not root.is_dir(): return False,'model directory missing'
        if not (root/'config.json').is_file(): return False,'missing config.json'
        if not ((root/'tokenizer.json').is_file() or
                (root/'tokenizer_config.json').is_file()): return False,'missing tokenizer'
        if any(root.glob('*.aria2')) or any(root.glob('*.incomplete')) or any(root.glob('*.part')):
            return False,'download in progress'
        index=root/'model.safetensors.index.json'
        if index.is_file():
            try:
                data=json.loads(index.read_text())
                shards=sorted(set(data['weight_map'].values()))
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                return False,'unreadable weight index'
            if not shards: return False,'empty weight index'
            for name in shards:
                parts=pathlib.PurePosixPath(name).parts
                if not parts or '..' in parts or pathlib.PurePosixPath(name).is_absolute():
                    return False,'unsafe weight path'
                item=root.joinpath(*parts)
                if not item.is_file() or item.stat().st_size<=0:
                    return False,'incomplete weight shards'
            return True,'complete'
        shards=list(root.glob('model-*-of-*.safetensors'))
        if shards:
            numbers=set(); totals=set()
            for item in shards:
                match=re.fullmatch(r'model-(\d+)-of-(\d+)\.safetensors',item.name)
                if not match: continue
                totals.add(int(match.group(2)))
                if item.stat().st_size>0: numbers.add(int(match.group(1)))
            if len(totals)!=1: return False,'inconsistent weight shards'
            total=next(iter(totals))
            if numbers!=set(range(1,total+1)): return False,'incomplete weight shards'
            return True,'complete'
        weights=[p for pattern in ('*.safetensors','*.bin') for p in root.glob(pattern)
                 if p.is_file() and p.stat().st_size>0]
        if not weights: return False,'missing weights'
        return True,'complete'
    except OSError:
        return False,'unreadable model directory'


def _model_paths(value):
    paths=[]
    for item in value.replace(',',os.pathsep).split(os.pathsep):
        item=item.strip()
        if item and item not in paths: paths.append(item)
    return paths


class IdleLoad:
    def __init__(self,rng=None):
        self.enabled=os.environ.get('GPU_MANAGER_IDLE_LOAD','0')=='1'
        self.binary=os.environ.get('GPU_MANAGER_IDLE_BINARY','/opt/gpu-manager/gpu-idle-test')
        self.mode=(os.environ.get('GPU_MANAGER_IDLE_MODE') or 'auto').strip().lower()
        if self.mode not in ('auto','random','vllm'): self.mode='auto'
        configured=os.environ.get('GPU_MANAGER_IDLE_VLLM_MODEL')
        self.vllm_models=_model_paths(configured or os.pathsep.join(DEFAULT_MODEL_CANDIDATES))
        self.vllm_image=os.environ.get('GPU_MANAGER_IDLE_VLLM_IMAGE') or DEFAULT_IMAGE
        self.vllm_name=os.environ.get('GPU_MANAGER_IDLE_VLLM_SERVED_NAME') or SERVED_NAME
        self.vllm_port=self._int_env('GPU_MANAGER_IDLE_VLLM_PORT',8799)
        self.vllm_internal_port=self._int_env('GPU_MANAGER_IDLE_VLLM_INTERNAL_PORT',8800)
        self.vllm_min_cards=self._int_env('GPU_MANAGER_IDLE_VLLM_MIN_CARDS',8)
        self.vllm_max_tp=self._int_env('GPU_MANAGER_IDLE_VLLM_MAX_TP',8)
        self.vllm_max_model_len=self._int_env('GPU_MANAGER_IDLE_VLLM_MAX_MODEL_LEN',1048576)
        self.vllm_memory=self._float_env('GPU_MANAGER_IDLE_VLLM_GPU_MEMORY_UTILIZATION',0.92)
        self.vllm_api_key=(os.environ.get('GPU_MANAGER_IDLE_VLLM_API_KEY') or '').strip()
        try: self.vllm_extra=shlex.split(os.environ.get('GPU_MANAGER_IDLE_VLLM_EXTRA_ARGS') or '')
        except ValueError:
            self.vllm_extra=[]; log('ignoring malformed GPU_MANAGER_IDLE_VLLM_EXTRA_ARGS')
        self.vllm_start_lead=self._float_env('GPU_MANAGER_IDLE_VLLM_START_LEAD',900)
        self.vllm_stop_lead=self._float_env('GPU_MANAGER_IDLE_VLLM_STOP_LEAD',60)
        self.vllm_start_timeout=self._float_env('GPU_MANAGER_IDLE_VLLM_START_TIMEOUT',3600)
        self.vllm_retry=self._float_env('GPU_MANAGER_IDLE_VLLM_RETRY',600)
        self.vllm_recheck=self._float_env('GPU_MANAGER_IDLE_VLLM_RECHECK',300)
        self.workers={}
        self.rng=rng if rng is not None else random.Random()
        self.deadline=None
        self._batch=None
        self.vllm=None
        self.proxy=None
        self.vllm_next_try=0.0
        self._model_check_at=0.0
        self._model_path=None
        self._model_reason='not checked'
        self._runtime_ok=None
        self._runtime_at=0.0
        self._stale_check_at=0.0
        self._notices=set()

    @staticmethod
    def _int_env(name,default):
        try: return int(os.environ.get(name,default))
        except (TypeError,ValueError): return default

    @staticmethod
    def _float_env(name,default):
        try: return float(os.environ.get(name,default))
        except (TypeError,ValueError): return default

    def _notice(self,key,message):
        if key in self._notices: return
        self._notices.add(key); log(message)

    def _busy_cards(self,now,scheduler,lead):
        busy=set()
        for r in scheduler.live():
            start=r.get('start')
            if start is None: continue
            end=r.get('hard_end') or r.get('end')
            if end is None or end<=now: continue
            if start<=now+lead: busy.update(r['cards'])
        return busy

    def _available_cards(self,now,scheduler,lead):
        busy=self._busy_cards(now,scheduler,lead)
        return [c for c in range(scheduler.gpu_count) if c not in busy]

    def _vllm_model(self):
        now=time.monotonic()
        if now<self._model_check_at+self.vllm_recheck:
            return self._model_path,self._model_reason
        path=None; reason='model directory missing'
        for candidate in self.vllm_models:
            ready,why=model_ready(candidate)
            if ready: path=candidate; reason='complete'; break
            reason=why
        self._model_path=path; self._model_reason=reason; self._model_check_at=now
        if path: self._notice('model:'+path,'vLLM model ready: '+path)
        else: self._notice('model-missing:'+reason,
                           'vLLM unavailable ('+reason+'); falling back to synthetic idle load')
        return path,reason

    def _vllm_runtime_ok(self):
        if self._runtime_ok is True: return True
        now=time.monotonic()
        if self._runtime_ok is False and now<self._runtime_at+self.vllm_recheck: return False
        self._runtime_at=now
        ok=False
        if shutil.which('docker'):
            try:
                r=subprocess.run(['docker','image','inspect','--format','{{.Id}}',self.vllm_image],
                                 capture_output=True,text=True,timeout=10)
                ok=r.returncode==0 and bool(r.stdout.strip())
            except (OSError,subprocess.TimeoutExpired):
                ok=False
        self._runtime_ok=ok
        if not ok:
            self._notice('runtime:'+self.vllm_image,
                         'vLLM image '+self.vllm_image+' unavailable; falling back to synthetic idle load')
        return ok

    def _port_free(self,port):
        try:
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
                sock.settimeout(.2)
                return sock.connect_ex(('127.0.0.1',port))!=0
        except OSError:
            return False

    def _ports_free(self):
        return self._port_free(self.vllm_port) and self._port_free(self.vllm_internal_port)

    def _vllm_cards(self,now,scheduler,processes=()):
        free=self._available_cards(now,scheduler,self.vllm_start_lead)
        # A large multimodal model needs whole free devices, so cards that the
        # sample still shows as occupied (including root external processes)
        # are not offered to vLLM.  The synthetic fallback keeps its documented
        # behaviour of not avoiding root external occupancy.
        occupied={p['gpu'] for p in processes if not p.get('internal') and p.get('gpu') is not None}
        free=[card for card in free if card not in occupied]
        tp=0
        for candidate in (1,2,4,8,16):
            if candidate<=self.vllm_max_tp and candidate<=len(free) and 64%candidate==0: tp=candidate
        if tp<max(self.vllm_min_cards,1): return []
        for choice in scheduler.choices(tp):
            if all(card in free for card in choice): return list(choice)
        return []

    def _vllm_conflict(self,now,scheduler,cards,lead):
        for r in scheduler.live():
            start=r.get('start')
            if start is None: continue
            end=r.get('hard_end') or r.get('end')
            if end is None or end<=now: continue
            if start<=now+lead and set(cards)&set(r['cards']): return True
        return False

    def _vllm_command(self,model,cards):
        target='/models/'+self.vllm_name
        cmd=['docker','run','-d','--name',VLLM_CONTAINER,
             '--label',VLLM_LABEL+'='+VLLM_LABEL_VALUE,
             '--label',VLLM_LABEL+'.cards='+','.join(str(c) for c in cards),
             '--user','0:0',
             '--gpus','"device='+','.join(str(c) for c in cards)+'"',
             '--network','host','--ipc','host',
             '-e','HF_HUB_OFFLINE=1','-e','TRANSFORMERS_OFFLINE=1',
             '-e','VLLM_ENGINE_READY_TIMEOUT_S=3600',
             '-e','VLLM_USE_V2_MODEL_RUNNER=1',
             '-e','PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True',
             '-v',str(model)+':'+target+':ro',
             '--log-driver','local','--log-opt','max-size=20m','--log-opt','max-file=2',
             self.vllm_image,
             '--model',target,
             '--served-model-name',self.vllm_name,
             *[name for name in SERVED_ALIASES if name!=self.vllm_name],
             '--tensor-parallel-size',str(len(cards)),
             '--host','127.0.0.1','--port',str(self.vllm_internal_port),
             '--tokenizer-mode','deepseek_v41',
             '--engram-config','{"cpu_offload":true}',
             '--max-num-batched-tokens','4096',
             '--mm-encoder-tp-mode','data',
             '--gpu-memory-utilization',str(self.vllm_memory),
             '--max-model-len',str(self.vllm_max_model_len),
             '--enable-prefix-caching',
             '--reasoning-parser','deepseek_v41',
             '--enable-auto-tool-choice','--tool-call-parser','deepseek_v41',
             '--limit-mm-per-prompt','{"image":64}']
        if self.vllm_api_key: cmd+=['--api-key',self.vllm_api_key]
        return cmd+self.vllm_extra

    def _vllm_alive(self):
        if not self.vllm: return False
        try:
            r=subprocess.run(['docker','inspect','--format','{{.State.Running}}',
                              self.vllm['container']],capture_output=True,text=True,timeout=5)
        except (OSError,subprocess.TimeoutExpired):
            return False
        return r.returncode==0 and r.stdout.strip()=='true'

    def _vllm_healthy(self):
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/health'%self.vllm_internal_port,timeout=1) as response:
                return 200<=response.getcode()<300
        except Exception:
            return False

    def _cgroup_contains(self,pid,container):
        try: text=(pathlib.Path('/proc')/str(pid)/'cgroup').read_text()
        except OSError: return False
        return container in text

    def _named_container(self):
        try:
            r=subprocess.run(['docker','inspect','--format',
                              '{{.Id}}|{{.State.Running}}|{{index .Config.Labels "'+VLLM_LABEL+'"}}|{{index .Config.Labels "'+VLLM_LABEL+'.cards"}}',
                              VLLM_CONTAINER],capture_output=True,text=True,timeout=10)
        except (OSError,subprocess.TimeoutExpired):
            return None
        if r.returncode or not (r.stdout or '').strip(): return None
        parts=r.stdout.strip().split('|')
        if len(parts)!=4: return None
        cards=[]
        try: cards=[int(item) for item in parts[3].split(',') if item.strip()]
        except ValueError: return None
        return {'container':parts[0].strip(),'running':parts[1].strip()=='true',
                'label':parts[2].strip(),'cards':cards}

    def _remove_container(self,container):
        try: subprocess.run(['docker','rm','-f',container],capture_output=True,timeout=10)
        except (OSError,subprocess.TimeoutExpired): pass

    def _check_stale(self,now,scheduler):
        self._stale_check_at=time.monotonic()
        if self.mode=='random' or not self.enabled or self.vllm: return
        if self._vllm_model()[0] is None or not shutil.which('docker'): return
        info=self._named_container()
        if info is None: return
        if not info['running']:
            self._notice('stale-stopped:'+info['container'][:12],
                         'removing stopped idle vLLM container '+info['container'][:12])
            self._remove_container(info['container']); return
        if info['label']==VLLM_LABEL_VALUE and info['cards']:
            self.vllm={'container':info['container'],'cards':info['cards'],'started':now,
                       'ready':False,'model':'adopted','tp':len(info['cards'])}
            log('adopted running vLLM container %s on GPU %s'%(info['container'][:12],info['cards']))
        else:
            self._notice('unmanaged:'+info['container'][:12],
                         'removing container with reserved idle name but no valid label')
            self._remove_container(info['container'])

    def _ensure_proxy(self,now):
        if self.proxy is not None and self.proxy.alive(): return True
        if self.proxy is not None:
            self.proxy.stop(); self.proxy=None
        try:
            proxy=DeepSeekProxy('0.0.0.0',self.vllm_port,'127.0.0.1',
                                self.vllm_internal_port,self.vllm_name)
            proxy.start(); self.proxy=proxy
            log('DeepSeek-compatible API listening on 0.0.0.0:%d -> 127.0.0.1:%d'
                %(self.vllm_port,self.vllm_internal_port))
            return True
        except Exception as error:
            self._vllm_failed(now,'proxy start failed: '+str(error))
            return False

    def _start_vllm(self,now,model,cards):
        cmd=self._vllm_command(model,cards)
        try:
            r=subprocess.run(cmd,capture_output=True,text=True,timeout=90)
        except (OSError,subprocess.TimeoutExpired) as error:
            self._remove_container(VLLM_CONTAINER)
            self._vllm_failed(now,'start error: '+str(error)); return
        container=(r.stdout or '').strip().splitlines()
        container=container[-1].strip() if container else ''
        if r.returncode or not container:
            detail=(r.stderr or '').strip().splitlines()
            self._remove_container(VLLM_CONTAINER)
            self._vllm_failed(now,'start failed: '+(detail[-1] if detail else 'docker run returned no container'))
            return
        try:
            state=subprocess.run(['docker','inspect','--format','{{.State.Running}}|{{.State.Error}}',container],
                                 capture_output=True,text=True,timeout=10)
            running,_,error=state.stdout.strip().partition('|')
        except (OSError,subprocess.TimeoutExpired) as inspect_error:
            self._remove_container(container)
            self._vllm_failed(now,'state check failed: '+str(inspect_error)); return
        if state.returncode or running!='true':
            self._remove_container(container)
            self._vllm_failed(now,'container failed to start: '+(error or 'unknown')); return
        self.vllm={'container':container,'cards':list(cards),'started':now,
                   'ready':False,'model':str(model),'tp':len(cards)}
        log('started vLLM container %s on GPU %s, internal port %d'
            %(container[:12],cards,self.vllm_internal_port))

    def _stop_vllm(self,reason=''):
        if self.proxy is not None:
            self.proxy.stop(); self.proxy=None
        vllm=self.vllm; self.vllm=None
        if not vllm: return
        log('stopping vLLM container %s%s'%(vllm['container'][:12],(' ('+reason+')') if reason else ''))
        try: subprocess.run(['docker','stop','--time','5',vllm['container']],
                            capture_output=True,timeout=15)
        except (OSError,subprocess.TimeoutExpired): pass
        self._remove_container(vllm['container'])

    def _vllm_failed(self,now,reason):
        self._notice('failure:'+reason,
                     'vLLM service failed ('+reason+'); falling back to synthetic idle load')
        if self.vllm:
            try:
                r=subprocess.run(['docker','logs','--tail','40',self.vllm['container']],
                                 capture_output=True,text=True,timeout=10)
                lines=(r.stdout+r.stderr).strip().splitlines()[-20:]
                for line in lines: log('vLLM: '+line)
            except (OSError,subprocess.TimeoutExpired): pass
        self._stop_vllm('failure: '+reason)
        self._remove_container(VLLM_CONTAINER)
        self.vllm_next_try=now+self.vllm_retry

    def stop_cards(self,cards):
        # Stop only the workers whose cards are no longer idle.  A reservation
        # on one card must not disturb the placeholder experiment on the others.
        targets=[card for card in cards if card in self.workers]
        for card in targets:
            proc=self.workers.pop(card)
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=2)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=2)
        if not self.workers:
            self.deadline=None
            self._batch=None

    def stop_all(self):
        self.stop_cards(list(self.workers))
        self._stop_vllm('service shutdown')

    def annotate(self,processes):
        pids={p.pid for p in self.workers.values() if p.poll() is None}
        container=self.vllm['container'] if self.vllm else None
        for p in processes:
            p['internal']=(p['pid'] in pids or
                           bool(container and self._cgroup_contains(p['pid'],container)))

    def tick(self,now,scheduler,processes):
        if self.enabled and self.mode!='random' and not self.vllm:
            if time.monotonic()>=self._stale_check_at+15:
                self._check_stale(now,scheduler)
        busy=self._busy_cards(now,scheduler,10)
        self.stop_cards(busy)
        if (not self.enabled or
                any(p.poll() is not None for p in self.workers.values()) or
                self.deadline is not None and now>=self.deadline):
            self.stop_cards(list(self.workers))
        if self.vllm:
            if not self.enabled:
                self._stop_vllm('disabled')
            elif self._vllm_conflict(now,scheduler,self.vllm['cards'],self.vllm_stop_lead):
                self._stop_vllm('reservation preemption')
            elif not self._vllm_alive():
                self._vllm_failed(now,'container exited')
        if self.vllm and not self.vllm['ready']:
            if self._vllm_healthy():
                if self._ensure_proxy(now):
                    self.vllm['ready']=True; self.vllm['ready_at']=now
                    log('vLLM service ready on %d (GPU %s), public port %d'
                        %(self.vllm_internal_port,self.vllm['cards'],self.vllm_port))
            elif now-self.vllm['started']>self.vllm_start_timeout:
                self._vllm_failed(now,'startup timeout')
        if self.vllm and self.vllm['ready'] and not (self.proxy is not None and self.proxy.alive()):
            self._ensure_proxy(now)
        if self.enabled and not self.vllm and self.mode!='random' and now>=self.vllm_next_try:
            model,_=self._vllm_model()
            cards=self._vllm_cards(now,scheduler,processes)
            if model and not cards:
                self._notice('waiting-cards',
                             'vLLM model ready but no whole-free GPUs or sufficient reservation window; waiting')
            if model and cards:
                if self._vllm_runtime_ok() and self._ports_free():
                    self.stop_cards(list(self.workers))
                    self._start_vllm(now,model,cards)
                elif not self._ports_free():
                    self._notice('ports:%d,%d'%(self.vllm_port,self.vllm_internal_port),
                                 'public/internal port already in use; falling back to synthetic idle load')
        if (self.vllm or not self.enabled or
                not pathlib.Path(self.binary).is_file()): return
        available=self._available_cards(now,scheduler,10)
        if not available: return
        missing=[card for card in available if card not in self.workers]
        if not missing: return
        if self._batch is None or not self.deadline:
            seconds=self.rng.randint(1800,7200)
            self._batch={'compute':self.rng.randint(73,77),
                         'memory':self.rng.randint(71,90),
                         'name':self.rng.choice(PROFILES)}
            self.deadline=now+seconds
        batch=self._batch
        seconds=max(1,int(self.deadline-now))
        try:
            for card in missing:
                self.workers[card]=subprocess.Popen(
                    [self.binary,str(card),str(seconds),str(batch['compute']),
                     str(batch['memory']),batch['name']],
                    cwd=str(pathlib.Path(self.binary).parent),stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        except OSError:
            self.stop_cards(list(self.workers))
            raise
