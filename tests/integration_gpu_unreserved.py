import pathlib,subprocess,time
source=pathlib.Path('integration_gpu.py').read_text(encoding='utf-8-sig')
exec(compile(source.split('# Driver API')[0],'integration_gpu.py','exec'))
opts=mcp('get_backfill_options')['options']; card=next(o for o in opts if len(o['cards'])==1)['cards'][0]
unit='gmtestgpu-unreserved-'+str(int(time.time()))
subprocess.run(['systemd-run','--unit='+unit,'--uid=gmtestgpu','--working-directory=/home/gmtestgpu/work','--property=RuntimeMaxSec=25','--setenv=GPU_MANAGER_CARDS='+str(card),'python3','-u','/home/gmtestgpu/work/unauthorized_probe.py'],check=True)
time.sleep(12)
state=subprocess.check_output(['systemctl','show',unit,'-p','ActiveState','-p','ExecMainStatus'],text=True)
print(state,flush=True); assert 'ExecMainStatus=9' in state,state
print('NO_RESERVATION_CLEANUP_PASS',flush=True)
