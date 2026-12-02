import os,sys,json,time,threading,pathlib,secrets,ssl,signal,hashlib,sqlite3,copy,socket,subprocess
from datetime import datetime,timezone,timedelta
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from http.cookies import SimpleCookie
from urllib.parse import urlparse,parse_qs
from .storage import Store,SESSION_TTL
from .scheduler import Scheduler,Conflict,TERMINAL,process_owner
from . import probe
from .ssh_accounts import SSHAccounts,validate_key
from .runner import Runner
from .help import service_help
from .idle import IdleLoad
from .proxies import ProxyManager
from .weights import WeightDownloader
from .docker_images import DockerImageManager
from .docker_cleanup import DockerCleanupManager


SHANGHAI_TZ = timezone(timedelta(hours=8))


def format_kill_notice(p, reason, scheduler, sample, now, host=None):
    host_label = (host or os.environ.get('GPU_MANAGER_HOST') or '<服务器IP>').strip()
    active_items = []
    occupied_cards = set()
    for r in scheduler.live():
        if r.get('start') is None:
            continue
        end = r.get('hard_end') or r.get('end')
        if end is None or not (r['start'] <= now < end):
            continue
        if r.get('revoke_at') is not None and now >= r['revoke_at']:
            continue
        cards = sorted(r.get('cards') or [])
        occupied_cards.update(cards)
        kind = '人工/独占' if r['kind'] == 'human' and r.get('exclusive') else ('人工/共享' if r['kind'] == 'human' else 'Agent')
        end_str = datetime.fromtimestamp(end, tz=SHANGHAI_TZ).strftime('%H:%M')
        active_items.append(f"GPU {','.join(map(str, cards))}: {r['owner']}({kind}, 至 {end_str})")
    total_cards = [c['index'] for c in (sample.get('cards') or [])] or list(range(scheduler.gpu_count))
    free_cards = [c for c in total_cards if c not in occupied_cards]
    occupancy = '; '.join(active_items) if active_items else '当前无活跃排期'
    free_text = ','.join(map(str, free_cards)) if free_cards else '无'
    owner = p.get('owner') or '未识别'
    proc_desc = f"PID {p['pid']} ({p.get('name') or 'unknown'})，GPU {p['gpu']}，归属: {owner}"
    if p.get('cwd'):
        proc_desc += f"，目录: {p['cwd']}"
    if p.get('container'):
        proc_desc += f"，容器: {p['container']}"
    lines = [
        f"GPU Manager: 已终止违规 GPU 进程 — {proc_desc}",
        f"终止原因: {reason}",
        "排期规则: 除系统内部空闲负载外，所有 GPU 进程（含 Docker/root 进程）须归属有效排期并使用分配卡号；工作目录须在 /home/<工号> 或其子目录下，Agent 任务须通过系统脚本执行。",
        f"当前占用: {occupancy} | 无排期空闲卡: {free_text}",
        f"预约方式: Web 面板 https://{host_label}:8792/?view=schedule (或 http://{host_label}:8792/?view=schedule) 申请人工排期；Agent 请在账号页生成 API key 后通过 https://{host_label}:8792/mcp 提交任务。",
    ]
    return '\n'.join(lines) + '\n'


class WebServer(ThreadingHTTPServer):
    """Accept HTTP and TLS on one port; inspect connections in worker threads."""
    tls_context = None

    def finish_request(self, request, client_address):
        request.settimeout(30)
        if self.tls_context and request.recv(1, socket.MSG_PEEK) == b'\x16':
            with self.tls_context.wrap_socket(request, server_side=True) as secure:
                self.RequestHandlerClass(secure, client_address, self)
        else:
            self.RequestHandlerClass(request, client_address, self)


class App:
    def __init__(self,state_dir,static_dir,enforce=False,gpu_count=8,cert=None,weights_dir=None):
        self.dir=pathlib.Path(state_dir); self.dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.cert_path=pathlib.Path(cert) if cert else None
        self.store=Store(self.dir/'manager.sqlite3')
        self.lock=threading.RLock(); self.stop=threading.Event()
        self.scheduler=Scheduler(gpu_count,self.store.load())
        self.runner=Runner(self.store,self.scheduler)
        self.idle=IdleLoad()
        self.static=pathlib.Path(static_dir)
        self.enforce=enforce
        self.sample={'at':None,'cards':[],'processes':[],'error':'等待首次采集'}
        self.inventory={'at':None,'root':[],'home':[],'weights':[],'images':[],'containers':[],
                        'weights_dir':str(weights_dir or probe.weights_dir())}
        self._inv_refreshing=threading.Lock()
        self.proxies=ProxyManager(self.store)
        self.weights=WeightDownloader(self.store,weights_dir=weights_dir,proxy_manager=self.proxies,on_complete=self.refresh_inventory_async)
        self.docker_images=DockerImageManager(self.store,proxy_manager=self.proxies,staging_dir=self.dir/'docker-staging',on_complete=self.refresh_inventory_async)
        self.docker_cleanup=DockerCleanupManager(
            self.store,
            idle_image_fn=lambda: self.idle.vllm_image,
            active_pulls_fn=self.docker_images.active_pull_refs,
            on_complete=self.refresh_inventory_async,
        )
        password=self.store.bootstrap()
        self.ssh=SSHAccounts(self.store,self.dir)
        initial_key=os.environ.get('GPU_MANAGER_INITIAL_PUBLIC_KEY')
        if initial_key:
            with self.store.lock:
                registered=self.store.db.execute("SELECT 1 FROM ssh_keys WHERE owner='q00946761'").fetchone()
            if not registered: self.ssh.add('q00946761',pathlib.Path(initial_key).read_text(),'initial workstation')
        if password:
            cred=self.dir/'initial-admin.txt'
            cred.write_text('q00946761\n'+password+'\n')
            os.chmod(cred,0o600)
        self.store.log('system','service_started',{'pid':os.getpid(),'enforce':enforce})

    def audit(self,user,event,data): self.store.log(user['id'],event,data)
    def save(self): self.store.save(self.scheduler.leases)

    def own_tasks(self,user,reservation=None,scope='mine'):
        import posixpath
        if scope not in ('mine','all'): raise ValueError('无效任务范围')
        if scope=='all' and user['role'] not in ('admin','initial_admin'):
            raise ValueError('仅管理员可查看全部任务')
        home_dir='/home/'+user['id']
        prefix=home_dir+'/'
        return [{k:v for k,v in job.items() if k!='script'} for job in self.runner.jobs(reservation)
                if scope=='all' or job['owner']==user['id']
                or posixpath.normpath(job.get('cwd') or '')==home_dir
                or posixpath.normpath(job.get('cwd') or '').startswith(prefix)]

    def own_task_logs(self,user,jid,scope='mine'):
        if not any(job['id']==jid for job in self.own_tasks(user,scope=scope)):
            raise ValueError('任务不存在或无权限')
        return self.runner.logs(jid)

    def backfill(self, now=None):
        with self.lock:
            now=time.time() if now is None else now
            observed=self.sample.get('at')
            if observed is None or not 0<=now-observed<=15 or self.sample.get('error'):
                raise Conflict('设备采样不可用或超过 15 秒，请稍后重试')
            snapshot=Scheduler(self.scheduler.gpu_count,copy.deepcopy(self.scheduler.leases))
            snapshot.plan(now)
            busy={p['gpu'] for p in self.sample['processes'] if not p.get('internal') and
                  snapshot.allowed(process_owner(p),p['gpu'],p.get('pid'),now,p.get('task'))}
            result=snapshot.backfill_options(now,busy)
            result['observed_at']=observed
            return result

    def public_leases(self,user):
        result=[]
        for r in self.scheduler.leases:
            item=dict(r)
            item['readonly']=self.scheduler.ended(r,time.time()) or bool(r.get('external'))
            if user['role']=='user' and r['owner']!=user['id']:
                item['purpose']=''; item['seen_pids']=[]
            result.append(item)
        return result

    def sample_loop(self):
        while not self.stop.is_set():
            started=time.monotonic()
            try:
                sample=probe.gpu_sample()
                with self.lock:
                    now=time.time()
                    self.idle.annotate(sample['processes'])
                    self.scheduler.retire_external(now)
                    self.scheduler.plan(now)
                    self.idle.tick(now,self.scheduler,sample['processes'])
                    # Disabling a user withdraws process protection even for retained leases.
                    for r in self.scheduler.live():
                        if r.get('external'): continue
                        u=self.store.user(r['owner'])
                        if not u or u['disabled']: r.update(status='cancelled',ended_at=now)
                    self.runner.tick(now)
                    self.runner.annotate(sample['processes'])
                    for p in sample['processes']:
                        if not p.get('internal'):
                            p['owner']=process_owner(p)
                    previous={r['id']:(r['status'],r['exclusive']) for r in self.scheduler.leases}
                    illegal=self.scheduler.tick(now,[p for p in sample['processes'] if not p.get('internal')])
                    self.save() # Never kill when lease persistence fails.
                    for r in self.scheduler.leases:
                        if previous.get(r['id'])!=(r['status'],r['exclusive']):
                            self.store.log('scheduler','lease_transition',{'id':r['id'],'status':r['status'],'exclusive':r['exclusive']})
                    self.sample=sample
                    for p in {p['pid']:p for p in illegal}.values():
                        if self.enforce:
                            reason=self.scheduler.denial_reason(p.get('owner'),p['gpu'],p['pid'],now,p.get('task'))
                            try: outcome=probe.terminate(p)
                            except ProcessLookupError: outcome='already_exited'
                            except OSError as e: outcome=str(e)
                            self.store.log('enforcer','process_action',{**p,'outcome':outcome,'reason':reason})
                            if outcome=='killed':
                                try:
                                    notice=format_kill_notice(p,reason,self.scheduler,sample,now)
                                    subprocess.run(['wall','-n'],input=notice,text=True,capture_output=True,timeout=2)
                                except Exception: pass
                    if sample['cards']:
                        g=sample['cards']
                        internal_cards={p['gpu'] for p in sample['processes'] if p.get('internal')}
                        self.store.metric(now,sum(x['util'] for x in g if x['index'] not in internal_cards)/len(g),
                                          100*sum(x['used_mb'] for x in g)/sum(x['total_mb'] for x in g),
                                          sum(x['util'] for x in g if x['index'] in internal_cards)/len(g))
            except Exception as e:
                self.sample={**self.sample,'error':str(e),'failed_at':time.time()}
                self.store.log('collector','sample_failed',{'error':str(e)})
            self.stop.wait(max(.1,5-(time.monotonic()-started)))

    def inventory_loop(self):
        while not self.stop.is_set():
            try: self.docker_cleanup.tick()
            except Exception as e: self.store.log('docker_cleanup','tick_failed',{'error':str(e)})
            try: self.inventory=probe.inventory()
            except Exception as e: self.store.log('inventory','inventory_failed',{'error':str(e)})
            self.stop.wait(300)

    def refresh_inventory_async(self):
        if self.stop.is_set() or not self._inv_refreshing.acquire(blocking=False):
            return
        def _worker():
            try:
                self.inventory=probe.inventory()
            except Exception as e:
                self.store.log('inventory','inventory_failed',{'error':str(e)})
            finally:
                self._inv_refreshing.release()
        threading.Thread(target=_worker,daemon=True,name='inventory-refresh').start()

    def create(self,user,body,kind):
        now=time.time()
        count=int(body.get('count',1)); purpose=str(body.get('purpose',''))[:2000]
        owner=user['id']
        if body.get('owner') and body['owner']!=owner:
            if user['role'] not in ('admin','initial_admin') or kind!='human': raise ValueError('不能代替其他工号申请')
            owner=body['owner']
            if not self.store.user(owner) or self.store.user(owner)['disabled']: raise ValueError('目标用户不可用')
        with self.lock:
            if kind=='agent':
                duration=int(body.get('duration_minutes',30))*60
                grace=int(body.get('grace_minutes',body.get('duration_minutes',30)))*60
                cwd=self.runner.validate(owner,str(body.get('cwd','')),body.get('script',''))
                policy=body.get('start_policy','queue')
                if policy not in ('queue','immediate'): raise Conflict('start_policy 必须为 queue 或 immediate')
                option=None
                if policy=='immediate':
                    options=[o for o in self.backfill(now)['options']
                             if o['count']==count and o['max_expected_seconds']>=duration]
                    if not options: raise Conflict('当前没有满足预计时长的插空窗口；未创建排队任务')
                    option=options[0]
                r=self.scheduler.agent(owner,count,duration,purpose,now,grace)
                if option:
                    r.update(cards=option['cards'],start=now,end=now+duration,
                             hard_end=min(now+duration+grace,option['hard_deadline']),status='active')
                try:
                    jid=self.runner.submit(r,cwd,body['script'],now)
                    r['initial_task']=jid
                except Exception:
                    self.scheduler.leases.remove(r); self.scheduler.plan(now); raise
            else:
                start=float(body.get('start',now)); end=float(body['end'])
                if body.get('start_now'):
                    duration=end-start; start=now; end=now+duration
                r=self.scheduler.human(owner,count,start,end,bool(body.get('exclusive',False)),purpose,now,body.get('cards'))
            self.save(); self.audit(user,'reservation_created',r)
            return dict(r)

    def control(self,user,rid,action):
        with self.lock:
            r=self.scheduler.get(rid)
            if not r: raise ValueError('排期不存在')
            if r.get('external'): raise ValueError('root 外部占用由采集器维护，不可修改')
            if r['owner']!=user['id'] and user['role']=='user': raise ValueError('只能管理自己的排期')
            result=self.scheduler.control(rid,action,time.time())
            self.save(); self.audit(user,'reservation_'+action,{'id':rid})
            return result

    def human_form(self,user,body,preview=False,rid=None):
        """Validate against an isolated schedule; publish only successful edits."""
        with self.lock:
            now=time.time()
            schedule=Scheduler(self.scheduler.gpu_count,copy.deepcopy(self.scheduler.leases))
            old=schedule.get(rid) if rid else None
            if rid and (not old or old.get('external') or old['kind']!='human' or schedule.ended(old,now)):
                raise Conflict('仅可修改尚未结束的人工排期')
            if old and old['owner']!=user['id'] and user['role']=='user': raise Conflict('只能修改自己的排期')
            owner=old['owner'] if old else body.get('owner') or user['id']
            if owner!=user['id'] and user['role']=='user': raise Conflict('不能代其他用户申请')
            target=self.store.user(owner)
            if not target or target['disabled']: raise Conflict('目标用户不可用')
            position=schedule.leases.index(old) if old else len(schedule.leases)
            if old: schedule.leases.remove(old)
            start=float(body['start']); end=float(body['end'])
            if body.get('start_now'): end=now+(end-start); start=now
            # Keep an active reservation's original start while validating its edit.
            r=schedule.human(owner,int(body['count']),start,end,bool(body.get('exclusive',False)),
                             str(body.get('purpose',''))[:2000],now,body.get('cards'),bool(old and old['start']==start))
            if end<=now: raise Conflict('结束时间必须晚于现在')
            if old:
                r.update(id=old['id'],created=old['created'],ever_used=old['ever_used'],
                         seen_pids=old['seen_pids'],last_seen=old['last_seen'])
                schedule.leases.remove(r); schedule.leases.insert(position,r)
                schedule.plan(now)
            if not preview:
                self.store.save(schedule.leases)
                self.scheduler.leases=schedule.leases
                self.audit(user,'reservation_updated' if old else 'reservation_created',r)
            return {'available':True,'reservation':r,'checked_at':now,'preview':preview}

    def mcp(self,user,body):
        method=body.get('method'); rid=body.get('id'); params=body.get('params',{})
        if rid is None: return None
        if method=='initialize':
            result={'protocolVersion':'2025-11-25','capabilities':{'tools':{}},
                    'serverInfo':{'name':'gpu-manager','version':'0.1.0'},
                    'instructions':'首次使用请调用 get_help 获取完整接口列表、参数说明、工作流程和 Agent 约束。工号由 API key 绑定。先调用 get_backfill_options 查询插空窗口，再用 start_policy=immediate 提交脚本；资源变化时提交失败，不自动排队。任务必须在 /home/工号/ 子目录由系统执行。预计窗口内可追加脚本，超时只保护最后运行批次，到硬截止强制结束。'}
        elif method=='ping': result={}
        elif method=='tools/list': result={'tools':tools_schema()}
        elif method=='tools/call':
            name=params.get('name'); args=params.get('arguments',{})
            try:
                if name=='request_reservation': value=self.create(user,args,'agent')
                elif name=='get_help': value=service_help(tools_schema())
                elif name=='get_backfill_options': value=self.backfill()
                elif name=='release_reservation': value=self.control(user,args['id'],'complete')
                elif name=='submit_script':
                    with self.lock:
                        r=self.scheduler.get(args['id'])
                        if not r or r['owner']!=user['id'] or r['kind']!='agent': raise ValueError('只能向自己的 Agent 排期提交脚本')
                        value={'task':self.runner.submit(r,args['cwd'],args['script'])}
                        self.save()
                elif name=='get_tasks':
                    value=self.own_tasks(user,args.get('reservation'),args.get('scope','mine'))
                elif name=='get_task_logs':
                    value={'task':args['task'],'logs':self.own_task_logs(user,args['task'],args.get('scope','mine'))}
                elif name=='get_schedule': value=self.public_leases(user)
                elif name=='get_resources': value=self.sample
                elif name in ('get_weights','get_images','get_containers','get_disks'):
                    if name=='get_disks': value={k:self.inventory.get(k) for k in ('at','root','home','disk','mounts','errors')}
                    else:
                        key={'get_weights':'weights','get_images':'images','get_containers':'containers'}[name]
                        value=self.inventory.get(key,[])
                        if args.get('query'): value=[r for r in value if args['query'].lower() in json.dumps(r,ensure_ascii=False).lower()]
                        value={'observed_at':self.inventory.get('at'),'items':value}
                else: raise ValueError('未知工具')
                result={'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False)}],'isError':False}
            except (ValueError,KeyError) as e:
                result={'content':[{'type':'text','text':str(e)}],'isError':True}
        else:
            return {'jsonrpc':'2.0','id':rid,'error':{'code':-32601,'message':'Method not found'}}
        return {'jsonrpc':'2.0','id':rid,'result':result}


def tools_schema():
    definitions=[
        ('get_help','首次使用必读：获取完整接口列表、参数说明、示例及 Agent 使用服务的约束。无需参数，不依赖设备采样。',{},[]),
        ('get_backfill_options','查询当前可用卡号、各卡数组合的最长预计时长及强制截止时间（秒/Unix时间）。仅为快照；人工共享排期仍可收回资源。用 immediate 提交会再次检查，失败不会排队。',{},[]),
        ('request_reservation','提交可信脚本与目的，由系统到点执行。先提交的任务优先，允许不延误前序任务的限时插空。预计最多6小时、总计最多12小时。',
         {'start_policy':{'type':'string','enum':['queue','immediate'],'default':'queue'},'count':{'type':'integer','minimum':1,'maximum':8},'duration_minutes':{'type':'integer','minimum':1,'maximum':360},'grace_minutes':{'type':'integer','minimum':0,'maximum':360},'purpose':{'type':'string','minLength':1},'cwd':{'type':'string'},'script':{'type':'string'}},['count','duration_minutes','purpose','cwd','script']),
        ('submit_script','在自己排期的预计时段内继续提交可信脚本；进入超时宽限后不接受新任务。',{'id':{'type':'string'},'cwd':{'type':'string'},'script':{'type':'string'}},['id','cwd','script']),
        ('get_tasks','默认查看自己的任务，管理员可选择全部任务',{'reservation':{'type':'string'},'scope':{'type':'string','enum':['mine','all'],'default':'mine'}},[]),
        ('get_task_logs','查看任务日志，管理员可显式选择全部任务范围',{'task':{'type':'string'},'scope':{'type':'string','enum':['mine','all'],'default':'mine'}},['task']),
        ('release_reservation','释放自己的排期',{'id':{'type':'string'}},['id']),
        ('get_schedule','查看排期和排队情况',{},[]),('get_resources','查看 GPU 与进程最新采样',{},[]),
        ('get_weights','搜索权重目录及磁盘占用',{'query':{'type':'string'}},[]),
        ('get_images','查看镜像名称、tag、日期和大小',{},[]),('get_containers','查看容器状态',{},[]),
        ('get_disks','查看磁盘、挂载、根目录与 home 占用',{},[])]
    descriptions={
        'scope':'mine 查看自己提交或自己 home 子目录中的任务；all 仅限管理员。',
        'start_policy':'queue 允许排队；immediate 仅申请当前可用窗口，失败不排队。',
        'count':'申请 GPU 卡数；物理卡号由系统分配。',
        'duration_minutes':'预计占用时长，整数分钟，1–360。',
        'grace_minutes':'超时宽限，整数分钟；省略时等于预计时长，不得大于预计时长，可能被前序排期截短。',
        'purpose':'任务使用目的，必填非空，例如特性开发或验证。',
        'cwd':'服务器上已经存在的 /home/工号/ 下子目录绝对路径。',
        'script':'可信 Bash 脚本文本，非文件路径；非空且不超过 48 KiB。',
        'id':'排期 ID，即 request_reservation 响应的 id。',
        'reservation':'可选排期 ID；省略时列出所有有权查看的任务。',
        'task':'任务 ID，来自 initial_task、submit_script 或 get_tasks。',
        'query':'权重检索关键词，不区分大小写。',
    }
    for _,_,properties,_ in definitions:
        for name,schema in properties.items(): schema['description']=descriptions[name]
    return [{'name':n,'description':d,'inputSchema':{'type':'object','properties':p,'required':r,'additionalProperties':False},
             'annotations':{'readOnlyHint':n.startswith('get_'),'destructiveHint':n=='release_reservation'}} for n,d,p,r in definitions]


class Handler(BaseHTTPRequestHandler):
    server_version='GPUManager'
    def log_message(self,*args): pass
    @property
    def app(self): return self.server.app

    def send(self,data,status=200,cookie=None):
        payload=json.dumps(data,ensure_ascii=False).encode() if data is not None else b''
        self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(payload))); self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        if cookie: self.send_header('Set-Cookie',cookie)
        self.end_headers(); self.wfile.write(payload)

    def user(self):
        value=self.headers.get('Authorization','').removeprefix('Bearer ')
        if not value:
            c=SimpleCookie(); c.load(self.headers.get('Cookie','')); name=self.session_cookie()
            value=c[name].value if name in c else ''
        return self.app.store.auth(value)

    def mcp_transport(self):
        return isinstance(self.connection,ssl.SSLSocket) and self.server.server_address[1]==8792

    def session_cookie(self):
        return 'session' if isinstance(self.connection,ssl.SSLSocket) else 'session_http'

    def session_cookie_header(self,token):
        secure='; Secure' if isinstance(self.connection,ssl.SSLSocket) else ''
        return self.session_cookie()+'='+token+'; Path=/; HttpOnly; SameSite=Strict; Max-Age='+str(SESSION_TTL)+secure

    def do_GET(self):
        path=urlparse(self.path).path
        if path=='/mcp' and not self.mcp_transport():
            return self.send({'error':'MCP requires HTTPS on port 8792'},403)
        if path=='/health': return self.send({'ok':True,'enforce':self.app.enforce,'observed_at':self.app.sample['at']})
        if path=='/server.crt':
            cert_path=getattr(self.app,'cert_path',None)
            if not cert_path or not cert_path.is_file(): return self.send({'error':'Not found'},404)
            try: data=public_cert_pem(cert_path)
            except (OSError,ValueError): return self.send({'error':'Not found'},404)
            self.send_response(200)
            self.send_header('Content-Type','application/x-pem-file')
            self.send_header('Content-Disposition','attachment; filename="server.crt"')
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if not path.startswith('/api/'):
            name={'/':'index.html','/app.js':'app.js','/booking.js':'booking.js','/ui.js':'ui.js','/history.js':'history.js','/weights.js':'weights.js','/docker.js':'docker.js','/style.css':'style.css'}.get(path)
            if not name: return self.send({'error':'Not found'},404)
            data=(self.app.static/name).read_bytes()
            self.send_response(200)
            self.send_header('Content-Type',{'html':'text/html; charset=utf-8','js':'application/javascript','css':'text/css'}[name.split('.')[-1]])
            self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        user=self.user()
        if not user: return self.send({'error':'请先登录'},401)
        if path=='/api/proxies':
            return self.send(self.app.proxies.list_proxies(user))
        if path=='/api/weights/downloads':
            return self.send(self.app.weights.list_jobs(user))
        if path.startswith('/api/weights/downloads/'):
            parts=path.split('/')
            if len(parts)==5 and parts[4]:
                try: return self.send(self.app.weights.get_job(user,parts[4]))
                except ValueError as e: return self.send({'error':str(e)},404)
            return self.send({'error':'Not found'},404)
        if path=='/api/weights/network':
            return self.send(self.app.weights.network_status(user))
        if path=='/api/docker/pulls':
            return self.send(self.app.docker_images.list_state(user))
        if path.startswith('/api/docker/pulls/'):
            parts=path.split('/')
            if len(parts)==5 and parts[4]:
                try: return self.send(self.app.docker_images.get_pull(user,parts[4]))
                except ValueError as e: return self.send({'error':str(e)},404)
            return self.send({'error':'Not found'},404)
        if path=='/api/docker/vllm-tags':
            return self.send(self.app.docker_images.list_vllm_tags(user))
        if path=='/api/docker/cleanup':
            return self.send(self.app.docker_cleanup.get_state(user))
        with self.app.lock,self.app.store.lock:
            if path=='/api/state':
                return self.send({'user':user,'sample':self.app.sample,'leases':self.app.public_leases(user),
                                  'enforce':self.app.enforce,'server_time':time.time()})
            if path=='/api/history':
                try:
                    q=parse_qs(urlparse(self.path).query); now=time.time()
                    return self.send(self.app.store.history(q.get('grain',['hour'])[0],float(q.get('start',[now-86400])[0]),float(q.get('end',[now])[0])))
                except (ValueError,OverflowError) as e: return self.send({'error':str(e)},400)
            if path=='/api/inventory': return self.send(self.app.inventory)
            if path=='/api/tasks':
                scope=parse_qs(urlparse(self.path).query).get('scope',['mine'])[0]
                try: return self.send(self.app.own_tasks(user,scope=scope))
                except ValueError as e: return self.send({'error':str(e)},403)
            if path.startswith('/api/tasks/') and path.endswith('/logs'):
                jid=path.split('/')[3]
                scope=parse_qs(urlparse(self.path).query).get('scope',['mine'])[0]
                try: return self.send({'logs':self.app.own_task_logs(user,jid,scope)})
                except ValueError: return self.send({'error':'任务不存在或无权限'},403)
            if path=='/api/keys':
                return self.send([dict(r) for r in self.app.store.db.execute("SELECT hash,label,created FROM tokens WHERE owner=? AND kind='api'",(user['id'],))])
            if path=='/api/ssh-keys':
                return self.send([dict(r) for r in self.app.store.db.execute('SELECT fingerprint,label,created FROM ssh_keys WHERE owner=?',(user['id'],))])
            if path.startswith('/api/admin/'):
                if user['role']=='user': return self.send({'error':'需要管理员权限'},403)
                if path=='/api/admin/users': return self.send([dict(r) for r in self.app.store.db.execute('SELECT id,role,disabled FROM users')])
                if path=='/api/admin/logs': return self.send([dict(r) for r in self.app.store.db.execute('SELECT * FROM logs ORDER BY id DESC LIMIT 300')])
            return self.send({'error':'Not found'},404)

    def do_POST(self):
        try:
            if urlparse(self.path).path=='/mcp' and not self.mcp_transport():
                return self.send({'error':'MCP requires HTTPS on port 8792'},403)
            # Same-origin browser requests; API key clients need no Origin header.
            origin=self.headers.get('Origin')
            if origin and urlparse(origin).netloc!=self.headers.get('Host'):
                return self.send({'error':'跨站请求被拒绝'},403)
            length=int(self.headers.get('Content-Length','0'))
            if length>65536: return self.send({'error':'请求过大'},413)
            body=json.loads(self.rfile.read(length) or b'{}')
            if not isinstance(body,dict): raise ValueError('请求必须为对象')
            path=urlparse(self.path).path
            if path in ('/api/login','/api/register'):
                now=time.time(); ip=self.client_address[0]
                with self.server.rate_lock:
                    attempts=[v for v in self.server.attempts.get(ip,[]) if now-v<60]
                    if len(attempts)>=15: return self.send({'error':'请求过于频繁，请稍后重试'},429)
                    self.server.attempts[ip]=attempts+[now]
                if path=='/api/register':
                    uid=str(body['id']); key=str(body.get('public_key',''))
                    _,fingerprint=validate_key(key)
                    with self.app.lock:
                        if self.app.store.user(uid): raise ValueError('工号已注册')
                        import re,pwd
                        if not re.fullmatch(r'[a-z][a-z0-9_-]{2,31}',uid): raise ValueError('工号须以小写字母开头，仅使用小写字母、数字、下划线或连字符')
                        with self.app.store.lock:
                            if self.app.store.db.execute('SELECT 1 FROM ssh_keys WHERE fingerprint=?',(fingerprint,)).fetchone():
                                raise ValueError('公钥已被其他工号登记')
                        try: pwd.getpwnam(uid)
                        except KeyError: pass
                        else: raise ValueError('工号与已有 Linux 账号冲突，不能接管')
                        home=pathlib.Path('/home')/uid
                        if home.exists() or home.is_symlink(): raise ValueError('该工号主目录已存在')
                        self.app.store.create_user(uid,str(body.get('password','')))
                        with self.app.store.lock,self.app.store.db:
                            self.app.store.db.execute('UPDATE users SET disabled=1 WHERE id=?',(uid,))
                        self.app.ssh.add(uid,key,'registration')
                        self.app.ssh.sync(uid,False)
                        with self.app.store.lock,self.app.store.db:
                            self.app.store.db.execute('UPDATE users SET disabled=0 WHERE id=?',(uid,))
                    self.app.store.log(body['id'],'registered',{'ip':ip})
                    return self.send({'ok':True})
                token=self.app.store.login(str(body['id']),str(body.get('password','')))
                self.app.store.log(body['id'],'login',{'ip':ip})
                return self.send({'ok':True},cookie=self.session_cookie_header(token))
            user=self.user()
            if not user: return self.send({'error':'请先登录或提供有效 API key'},401)
            if path=='/mcp':
                result=self.app.mcp(user,body)
                return self.send(result,200 if result is not None else 202)
            if path=='/api/logout': return self.send({'ok':True},cookie=self.session_cookie()+'=; Path=/; HttpOnly; Max-Age=0')
            if path=='/api/keys':
                key=self.app.store.token(user['id'],'api',str(body.get('label','Agent'))[:80])
                self.app.audit(user,'api_key_created',{})
                return self.send({'key':key,'owner':user['id'],'note':'仅此一次显示，请妥善保存'})
            if path=='/api/ssh-keys':
                return self.send({'fingerprint':self.app.ssh.add(user['id'],str(body['public_key']),str(body.get('label','SSH key')))})
            if path=='/api/ssh-keys/revoke':
                self.app.ssh.remove(user['id'],body['fingerprint'])
                return self.send({'ok':True})
            if path=='/api/keys/revoke':
                with self.app.store.lock,self.app.store.db:
                    self.app.store.db.execute("DELETE FROM tokens WHERE hash=? AND owner=? AND kind='api'",(body['hash'],user['id']))
                return self.send({'ok':True})
            if path=='/api/reservations/preview':
                return self.send(self.app.human_form(user,body,True,body.get('id')))
            if path=='/api/reservations': return self.send(self.app.human_form(user,body)['reservation'])
            if path.startswith('/api/reservations/'):
                parts=path.split('/')
                if len(parts)!=5: raise ValueError('无效排期操作')
                if parts[4]=='update': return self.send(self.app.human_form(user,body,False,parts[3])['reservation'])
                return self.send(self.app.control(user,parts[3],parts[4]))
            if path=='/api/password':
                self.app.store.update_user(user['id'],{'password':body['password']},user['id'])
                return self.send({'ok':True})
            if path=='/api/proxies':
                saved=self.app.proxies.add_proxies(
                    user,
                    body.get('proxies') if body.get('proxies') is not None else body.get('url',''),
                    label=str(body.get('label','')),
                    enabled=bool(body.get('enabled',True)),
                )
                return self.send({'saved':saved,**self.app.proxies.list_proxies(user)})
            if path=='/api/proxies/test':
                return self.send(self.app.proxies.test_proxies(
                    user,
                    proxy_ids=body.get('proxy_ids') if isinstance(body.get('proxy_ids'),list) else None,
                    extra_proxies=body.get('extra_proxies'),
                ))
            if path.startswith('/api/proxies/'):
                parts=path.split('/')
                if len(parts)!=5 or not parts[3] or not parts[4]: raise ValueError('无效的代理操作')
                if parts[4]=='toggle':
                    return self.send(self.app.proxies.update_proxy(user,parts[3],enabled=body.get('enabled'),label=body.get('label')))
                if parts[4]=='remove':
                    return self.send(self.app.proxies.remove_proxy(user,parts[3]))
                raise ValueError('无效的代理操作')
            if path=='/api/weights/resolve':
                return self.send(self.app.weights.resolve(
                    user,
                    query=str(body.get('query','')),
                    source=str(body.get('source','auto')),
                    revision=str(body.get('revision','')),
                    endpoint=str(body.get('endpoint','')),
                    target_dir=str(body.get('target_dir','')),
                    token=str(body.get('token','')),
                    proxy_ids=body.get('proxy_ids') if isinstance(body.get('proxy_ids'),list) else None,
                    extra_proxies=body.get('extra_proxies'),
                    save_proxies=bool(body.get('save_proxies',False)),
                ))
            if path=='/api/weights/assess-path':
                return self.send(self.app.weights.assess_path(
                    user,
                    target_dir=str(body.get('target_dir','')),
                    files=body.get('files',[]),
                    repo_id=str(body.get('repo_id','')),
                    config_sha256=str(body.get('config_sha256','')),
                    config_arch_sig=body.get('config_arch_sig'),
                ))
            if path=='/api/weights/network-check':
                return self.send(self.app.weights.check_network())
            if path=='/api/weights/downloads':
                return self.send(self.app.weights.start(user,body))
            if path.startswith('/api/weights/downloads/'):
                parts=path.split('/')
                if len(parts)!=6 or not parts[4] or not parts[5]: raise ValueError('无效的权重下载操作')
                return self.send(self.app.weights.control(user,parts[4],parts[5],body))
            if path=='/api/docker/pulls':
                return self.send(self.app.docker_images.start_pull(user,body))
            if path.startswith('/api/docker/pulls/'):
                parts=path.split('/')
                if len(parts)!=6 or not parts[4] or not parts[5]: raise ValueError('无效的镜像拉取操作')
                return self.send(self.app.docker_images.control_pull(user,parts[4],parts[5],body))
            if path=='/api/docker/mirrors':
                added=self.app.docker_images.add_mirror(
                    user,
                    str(body.get('host','')),
                    label=str(body.get('label','')),
                    prefix_mode=str(body.get('prefix_mode','direct')),
                )
                return self.send({'added':added,'mirrors':self.app.docker_images.list_mirrors(user)})
            if path=='/api/docker/mirrors/check':
                return self.send(self.app.docker_images.check_mirrors(
                    user,
                    image=str(body.get('image') or 'vllm/vllm-openai:latest'),
                    proxy_ids=body.get('proxy_ids') if isinstance(body.get('proxy_ids'),list) else None,
                    extra_proxies=body.get('extra_proxies'),
                ))
            if path.startswith('/api/docker/mirrors/'):
                parts=path.split('/')
                if len(parts)!=6 or not parts[4] or not parts[5]: raise ValueError('无效的镜像源操作')
                if parts[5]=='toggle':
                    return self.send(self.app.docker_images.update_mirror(user,parts[4],enabled=body.get('enabled')))
                if parts[5]=='remove':
                    return self.send(self.app.docker_images.remove_mirror(user,parts[4]))
                raise ValueError('无效的镜像源操作')
            if path=='/api/docker/cleanup/policy':
                self.app.docker_cleanup.update_policy(user,body)
                return self.send(self.app.docker_cleanup.get_state(user))
            if path=='/api/docker/cleanup/run':
                res=self.app.docker_cleanup.run_cleanup(
                    actor=user['id'],
                    trigger='manual',
                    prune_exited_containers=body.get('prune_exited_containers'),
                    prune_unused_images=body.get('prune_unused_images'),
                    exited_container_days=body.get('exited_container_days'),
                    unused_image_min_age_hours=body.get('unused_image_min_age_hours'),
                    ignore_min_age=bool(body.get('ignore_min_age',False)),
                    user=user,
                )
                return self.send({'run':res,**self.app.docker_cleanup.get_state(user)})
            if path=='/api/admin/user':
                if user['role']=='user': return self.send({'error':'需要管理员权限'},403)
                changes={k:body[k] for k in ('password','role','disabled') if k in body}
                if 'disabled' in changes:
                    target=self.app.store.user(body['id'])
                    if not target or target['role']=='initial_admin': raise ValueError('目标不存在或为初始管理员')
                    self.app.ssh.sync(body['id'],bool(changes['disabled']))
                self.app.store.update_user(body['id'],changes,user['id'])
                return self.send({'ok':True})
            return self.send({'error':'Not found'},404)
        except PermissionError as e: self.send({'error':str(e)},403)
        except (ValueError,KeyError,TypeError,sqlite3.IntegrityError) as e: self.send({'error':str(e)},400)
        except Exception as e:
            self.app.store.log('http','request_failed',{'path':urlparse(self.path).path,'error':str(e)})
            self.send({'error':'服务内部错误，请查看管理日志'},500)


def sender_info(pid):
    info={'sender_pid':pid,'ancestors':[],'ssh_connection':None,'terminal':None}
    for _ in range(12):
        if pid<=1: break
        try:
            p=pathlib.Path('/proc')/str(pid)
            stat=(p/'stat').read_text().rsplit(')',1)[1].split()
            info['ancestors'].append({'pid':pid,'name':(p/'comm').read_text().strip()})
            env=(p/'environ').read_bytes().split(b'\0')
            for entry in env:
                if entry.startswith(b'SSH_CONNECTION='): info['ssh_connection']=entry.decode(errors='replace').split('=',1)[1]
            try:
                tty=os.readlink(p/'fd/0')
                if tty.startswith('/dev/pts/'): info['terminal']=tty
            except OSError: pass
            pid=int(stat[1])
        except OSError: break
    return info


def public_cert_pem(cert_path):
    import re
    blocks=re.findall(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----',pathlib.Path(cert_path).read_text(),re.S)
    if not blocks: raise ValueError('No PEM certificate found')
    return ('\n'.join(blocks)+'\n').encode()


def serve(state_dir,host,port,static_dir,enforce,cert=None,key=None,http_port=0):
    app=App(state_dir,static_dir,enforce,cert=cert)
    signals={signal.SIGTERM,signal.SIGINT,signal.SIGHUP}
    signal.pthread_sigmask(signal.SIG_BLOCK,signals)
    server=WebServer((host,port),Handler)
    server.app=app; server.attempts={}; server.rate_lock=threading.Lock()
    if cert:
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.minimum_version=ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert,key); server.tls_context=context
    http_server=None
    if http_port and http_port!=port:
        http_server=ThreadingHTTPServer((host,http_port),Handler)
        http_server.app=app; http_server.attempts=server.attempts; http_server.rate_lock=server.rate_lock
        threading.Thread(target=http_server.serve_forever,daemon=True).start()
    def shutdown_watcher():
        info=signal.sigwaitinfo(signals)
        app.store.log('signal','service_stop_requested',{'signal':info.si_signo,**sender_info(info.si_pid)})
        app.stop.set()
        app.weights.shutdown()
        app.docker_images.shutdown()
        with app.lock: app.idle.stop_all()
        server.shutdown()
        if http_server: http_server.shutdown(); http_server.server_close()
    for target in (app.sample_loop,app.inventory_loop,shutdown_watcher):
        threading.Thread(target=target,daemon=True).start()
    server.serve_forever()
    server.server_close()
    app.store.log('system','service_stopped',{'pid':os.getpid()})
