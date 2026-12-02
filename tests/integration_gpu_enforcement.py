import ast,pathlib,subprocess,time,json,os,pwd
source=pathlib.Path('integration_gpu.py').read_text(encoding='utf-8-sig')
exec(compile(source.split('# Driver API')[0],'integration_gpu.py','exec'))
cuda=next(ast.literal_eval(n.value) for n in ast.parse(source).body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='cuda' for t in n.targets))
script="python3 -u - <<'GPU_PY'\n"+cuda+'\nGPU_PY\n'
r=mcp('request_reservation',{'count':1,'duration_minutes':1,'grace_minutes':0,'purpose':'same UID authorized and unauthorized enforcement regression','cwd':'/home/gmtestgpu/work','script':script,'start_policy':'immediate'})
card=r['cards'][0]; normal=r['initial_task']; time.sleep(8)
path=pathlib.Path('/home/gmtestgpu/work/unauthorized_probe.py'); path.write_text(cuda); p=pwd.getpwnam('gmtestgpu'); os.chown(path,p.pw_uid,p.pw_gid)
unit='gmtestgpu-unauthorized-'+str(int(time.time()))
subprocess.run(['systemd-run','--unit='+unit,'--uid=gmtestgpu','--working-directory=/home/gmtestgpu/work','--property=RuntimeMaxSec=25','--setenv=GPU_MANAGER_CARDS='+str(card),'python3','-u',str(path)],check=True)
time.sleep(12)
state=subprocess.check_output(['systemctl','show',unit,'-p','ActiveState','-p','ExecMainStatus'],text=True)
print('UNAUTHORIZED_STATE',state,flush=True); assert 'ActiveState=active' not in state,state
if normal:
    task=next(j for j in mcp('get_tasks') if j['id']==normal); print('NORMAL_TASK',json.dumps(task),flush=True); assert task['status']=='running',task
else: print('NO_RESERVATION_CLEANUP_PASS',flush=True)

mcp('release_reservation',{'id':r['id']}); time.sleep(7)
print('SAME_UID_PROTECTION_PASS',flush=True)

