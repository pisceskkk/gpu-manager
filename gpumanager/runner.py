"""Trusted Agent scripts run as the requesting Linux user in systemd task units."""
import os,json,pathlib,posixpath,subprocess,time,uuid
try: import pwd
except ImportError: pwd=None
from .scheduler import TERMINAL


def _home_owner(path):
    parts=(path or '').rstrip('/').split('/')
    return parts[2] if len(parts)>=3 and parts[1]=='home' and parts[2] and parts[2]!='root' else None


def _uid_name(uid):
    if not isinstance(uid,int) or uid<=0 or uid>=4294967295 or pwd is None:
        return None
    try:
        name=pwd.getpwuid(uid).pw_name
        return name if name and name!='root' else None
    except KeyError:
        return None


def _proc_login_owner(pid):
    try:
        raw=(pathlib.Path('/proc')/str(pid)/'loginuid').read_text().strip()
        return _uid_name(int(raw))
    except (OSError,ValueError):
        return None


def _mount_mapped_owner(path,mounts):
    if not path or not isinstance(mounts,list):
        return None
    norm=posixpath.normpath(path)
    best=None
    for m in mounts:
        if not isinstance(m,dict): continue
        src=m.get('Source'); dst=m.get('Destination')
        if not src or not dst: continue
        dst_norm=posixpath.normpath(dst)
        if dst_norm=='/':
            rel=norm.lstrip('/')
        elif norm==dst_norm:
            rel=''
        elif norm.startswith(dst_norm+'/'):
            rel=norm[len(dst_norm)+1:]
        else:
            continue
        if best is None or len(dst_norm)>best[0]:
            best=(len(dst_norm),posixpath.join(src,rel) if rel else src)
    return _home_owner(best[1]) if best else None


def _env_owner(env):
    if not isinstance(env,list):
        return None
    values={}
    for entry in env:
        if isinstance(entry,str) and '=' in entry:
            k,v=entry.split('=',1)
            values[k]=v.strip()
    for key in ('GPU_MANAGER_OWNER','SUDO_USER'):
        val=values.get(key,'')
        if val and val!='root': return val
    home_owner=_home_owner(values.get('HOME'))
    if home_owner: return home_owner
    for key in ('USER','LOGNAME'):
        val=values.get(key,'')
        if val and val!='root': return val
    return None


def _container_owner(labels,mounts,workdir,user,env=None):
    if isinstance(labels,dict):
        explicit=(labels.get('gpu-manager.owner') or '').strip()
        if explicit and explicit!='root': return explicit
    if isinstance(mounts,list):
        owners={_home_owner(m.get('Source')) for m in mounts if isinstance(m,dict)}-{None}
        if len(owners)==1: return next(iter(owners))
    owner=_mount_mapped_owner(workdir,mounts) or _home_owner(workdir)
    if owner: return owner
    owner=_env_owner(env)
    if owner: return owner
    spec=(user or '').split(':',1)[0].strip()
    if spec and spec not in ('0','root'):
        if spec.isdigit():
            return _uid_name(int(spec))
        return spec
    return None


class Runner:
    def __init__(self,store,scheduler):
        self.store=store; self.scheduler=scheduler; self.containers={}
        with store.lock,store.db:
            store.db.execute('''CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,reservation TEXT,
                owner TEXT,cwd TEXT,script TEXT,status TEXT,created REAL,started REAL,ended REAL,result TEXT)''')

    def validate(self,owner,cwd,script):
        if not isinstance(script,str) or not script.strip() or len(script.encode())>48000:
            raise ValueError('必须提交可执行脚本，大小不超过 48 KiB')
        path=pathlib.Path(cwd)
        home=pathlib.Path('/home')/owner
        if not path.is_absolute() or not path.is_dir() or (path.resolve()!=home and home not in path.resolve().parents):
            raise ValueError('工作目录必须是已存在的 /home/工号 或其子目录')
        return str(path.resolve())

    def submit(self,r,cwd,script,now=None):
        now=now or time.time()
        if self.scheduler.ended(r,now) or (r['start'] is not None and now>=r['end']):
            raise ValueError('排期已结束或进入超时宽限，不能启动新任务')
        cwd=self.validate(r['owner'],cwd,script)
        jid=uuid.uuid4().hex
        with self.store.lock,self.store.db:
            self.store.db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)',
                                  (jid,r['id'],r['owner'],cwd,script,'queued',now))
        r['tasks'].append(jid); r['managed']=True
        return jid

    def jobs(self,rid=None):
        with self.store.lock:
            if rid: rows=self.store.db.execute('SELECT * FROM jobs WHERE reservation=? ORDER BY created',(rid,)).fetchall()
            else: rows=self.store.db.execute('SELECT * FROM jobs ORDER BY created').fetchall()
            return [dict(r) for r in rows]

    def set(self,jid,status,result=None):
        with self.store.lock,self.store.db:
            self.store.db.execute('UPDATE jobs SET status=?,result=?,ended=? WHERE id=?',(status,result,time.time() if status in ('completed','failed','cancelled','timeout') else None,jid))

    def unit(self,jid): return 'gpu-manager-job-'+jid+'.service'

    def inspect_containers(self):
        self.containers={}
        ids=[]
        for args in (['docker','ps','-q','--no-trunc'],
                     ['docker','ps','-a','-q','--no-trunc','--filter','label=gpu-manager.task']):
            r=subprocess.run(args,capture_output=True,text=True,timeout=5)
            if r.returncode==0:
                for cid in r.stdout.split():
                    if cid not in ids: ids.append(cid)
        if not ids: return
        fmt=('{"id":{{json .Id}},"running":{{json .State.Running}},'
             '"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}},'
             '"workdir":{{json .Config.WorkingDir}},"user":{{json .Config.User}},'
             '"privileged":{{json .HostConfig.Privileged}},"env":{{json .Config.Env}}}')
        out=subprocess.run(['docker','inspect','--format',fmt,*ids],
                           capture_output=True,text=True,timeout=5)
        for line in out.stdout.splitlines():
            try:
                info=json.loads(line)
                cid=info['id']
                labels=info.get('labels') or {}
                mount_list=info.get('mounts') or []
                explicit=(labels.get('gpu-manager.owner') or '').strip() if isinstance(labels,dict) else ''
                if explicit=='root': explicit=''
                self.containers[cid]={
                    'task':labels.get('gpu-manager.task') if isinstance(labels,dict) else None,
                    'running':bool(info.get('running')),
                    'owner':_container_owner(labels,mount_list,info.get('workdir'),info.get('user'),info.get('env')),
                    'explicit_owner':explicit or None,
                    'privileged':bool(info.get('privileged')),
                    'mounts':mount_list,
                }
            except (ValueError,TypeError,KeyError): continue

    def _resolve_container_process_owner(self,p,item):
        if item.get('privileged'):
            # Privileged containers often run as root with broad/host mounts; prefer explicit label,
            # then real launching user (loginuid/uid), then process cwd (mount-mapped or direct pwd),
            # and finally container-level owner.
            return (item.get('explicit_owner')
                    or _proc_login_owner(p['pid'])
                    or _uid_name(p.get('uid'))
                    or _mount_mapped_owner(p.get('cwd'),item.get('mounts'))
                    or _home_owner(p.get('cwd'))
                    or item.get('owner'))
        return (item.get('owner')
                or _mount_mapped_owner(p.get('cwd'),item.get('mounts'))
                or _proc_login_owner(p['pid'])
                or _uid_name(p.get('uid')))

    def annotate(self,processes):
        known={j['id']:j for j in self.jobs() if j['status']=='running'}
        for p in processes:
            if p.get('internal'): continue
            try: cgroup=(pathlib.Path('/proc')/str(p['pid'])/'cgroup').read_text()
            except OSError: continue
            for jid,job in known.items():
                if self.unit(jid) in cgroup:
                    p['task']=jid; p['task_owner']=job['owner']; break
            for cid,item in self.containers.items():
                if cid in cgroup:
                    p['container']=cid[:12]
                    docker_owner=self._resolve_container_process_owner(p,item)
                    if docker_owner: p['docker_owner']=docker_owner
                    if not p.get('task') and item.get('task') in known:
                        p['task']=item['task']; p['task_owner']=known[item['task']]['owner']
                    break

    def stop_job(self,j,status):
        subprocess.run(['systemctl','stop',self.unit(j['id'])],capture_output=True,timeout=15)
        # Only containers explicitly labelled with this exact job ID are stopped.
        ids=[cid for cid,c in self.containers.items() if c['task']==j['id'] and c['running']]
        if ids: subprocess.run(['docker','stop','--timeout','3',*ids],capture_output=True,timeout=15)
        self.set(j['id'],status)
        self.store.log('runner','task_stopped',{'task':j['id'],'reason':status})

    def tick(self,now):
        try: self.inspect_containers()
        except (OSError,subprocess.TimeoutExpired): self.containers={}
        for r in self.scheduler.live(): r['running_tasks']=[]
        for j in self.jobs():
            if j['status'] not in ('queued','running','starting'): continue
            r=self.scheduler.get(j['reservation'])
            if not r or r['status'] in TERMINAL or now>=(r.get('hard_end') or r['end']) or (r['revoke_at'] and now>=r['revoke_at']):
                if j['status'] in ('running','starting'): self.stop_job(j,'timeout' if r and now>=(r.get('hard_end') or r['end']) else 'cancelled')
                else: self.set(j['id'],'cancelled')
                continue
            if j['status']=='queued' and r['start']<=now:
                if now>=r['end']: self.set(j['id'],'cancelled'); continue
                self.validate(j['owner'],j['cwd'],j['script'])
                # Crash-safe marker: a restarted service inspects the deterministic unit and never replays a script.
                self.set(j['id'],'starting')
                cmd=['systemd-run','--quiet','--unit='+self.unit(j['id']),
                     '--uid='+j['owner'],'--working-directory='+j['cwd'],
                     '--property=KillMode=control-group','--property=TimeoutStopSec=3',
                     '--property=RuntimeMaxSec='+str(max(1,int(r['hard_end']-now))),
                     '--setenv=CUDA_VISIBLE_DEVICES='+','.join(map(str,r['cards'])),
                     '--setenv=GPU_MANAGER_TASK_ID='+j['id'],
                     '--setenv=GPU_MANAGER_RESERVATION_ID='+r['id'],
                     '--setenv=GPU_MANAGER_CARDS='+','.join(map(str,r['cards'])),
                     '--','/bin/bash','--noprofile','--norc','-c',j['script']]
                out=subprocess.run(cmd,capture_output=True,text=True,timeout=10)
                if out.returncode:
                    self.set(j['id'],'failed',out.stderr[:2000]); continue
                r['status']='active'
                with self.store.lock,self.store.db:
                    self.store.db.execute('UPDATE jobs SET status=?,started=? WHERE id=?',('running',now,j['id']))
                self.store.log('runner','task_started',{'task':j['id'],'owner':j['owner'],'reservation':r['id']})
            out=subprocess.run(['systemctl','show',self.unit(j['id']),'-p','ActiveState','-p','Result','-p','ExecMainStatus','-p','LoadState'],capture_output=True,text=True,timeout=5)
            values=dict(x.split('=',1) for x in out.stdout.splitlines() if '=' in x)
            running=values.get('ActiveState') in ('active','activating','deactivating')
            running=running or any(c['task']==j['id'] and c['running'] for c in self.containers.values())
            if running: r['running_tasks'].append(j['id'])
            else:
                good=values.get('Result')=='success' and values.get('ExecMainStatus')=='0'
                self.set(j['id'],'completed' if good else 'failed',json.dumps(values))

    def logs(self,jid):
        return subprocess.run(['journalctl','-u',self.unit(jid),'--no-pager','-n','200','-o','cat'],capture_output=True,text=True,timeout=10).stdout[-32000:]
