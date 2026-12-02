"""Opt-in deployed service smoke test; run only on authorized GPU host."""
import json, ssl, urllib.request, http.cookiejar, pathlib, subprocess, secrets, time, os
BASE='https://127.0.0.1:8792'
ROOT=pathlib.Path('/workspace/scripts/q00946761/gpu-manager/tests')
ctx=ssl.create_default_context(cafile='/etc/gpu-manager/server.crt')
jar=http.cookiejar.CookieJar()
op=urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx),urllib.request.HTTPCookieProcessor(jar))
def call(path,data):
    req=urllib.request.Request(BASE+path,json.dumps(data).encode(),{'Content-Type':'application/json'})
    return json.load(op.open(req,timeout=25))
def mcp(name,args={}):
    result=call('/mcp',{'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}})['result']
    if result.get('isError'): raise RuntimeError(result)
    return json.loads(result['content'][0]['text'])
def emit(tag,data): print(json.dumps({'tag':tag,'data':data}),flush=True)
secret=ROOT/'gmtestgpu.secret'
if not secret.exists():
    subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(ROOT/'gmtestgpu.key')],check=True)
    pw=secrets.token_urlsafe(20)
    call('/api/register',{'id':'gmtestgpu','password':pw,'public_key':(ROOT/'gmtestgpu.key.pub').read_text()})
    secret.write_text(pw); secret.chmod(0o600)
call('/api/login',{'id':'gmtestgpu','password':secret.read_text()})
# Driver API uses physical UUID because CUDA_VISIBLE_DEVICES applies to runtime API only.
cuda='''import ctypes as c,os,subprocess,time
lib=c.CDLL('libcuda.so.1')
def check(v):
 if v: raise RuntimeError('CUDA error '+str(v))
check(lib.cuInit(0)); dev=c.c_int(); card=os.environ['GPU_MANAGER_CARDS'].split(',')[0]
pci=subprocess.check_output(['nvidia-smi','-i',card,'--query-gpu=pci.bus_id','--format=csv,noheader'],text=True).strip()
check(lib.cuDeviceGetByPCIBusId(c.byref(dev),pci.encode())); context=c.c_void_p(); check(lib.cuCtxCreate_v2(c.byref(context),0,dev))
ptr=c.c_uint64(); check(lib.cuMemAlloc_v2(c.byref(ptr),c.c_size_t(1048576)))
print('GPU_SMOKE_READY',os.getuid(),card,os.getpid(),flush=True)
time.sleep(300)
'''
script="python3 -u - <<'GPU_PY'\n"+cuda+'\nGPU_PY\n'
r=mcp('request_reservation',{'count':1,'duration_minutes':1,'grace_minutes':0,'purpose':'authorized integration CUDA 1MiB hard cutoff test','cwd':'/home/gmtestgpu/work','script':script,'start_policy':'immediate'})
emit('reservation',{k:r[k] for k in ('id','cards','start','end','hard_end','initial_task')})
(ROOT/'gmtestgpu.current').write_text(r['id'])
time.sleep(12)
emit('tasks',mcp('get_tasks',{'reservation':r['id']})); emit('logs',mcp('get_task_logs',{'task':r['initial_task']}))
extra=mcp('submit_script',{'id':r['id'],'cwd':'/home/gmtestgpu/work','script':'echo EXTRA_SCRIPT_OK; sleep 2'})
emit('extra',extra)
assert 'GPU_SMOKE_READY' in mcp('get_task_logs',{'task':r['initial_task']})['logs']
while time.time()<r['hard_end']+9: time.sleep(4)
emit('cutoff_tasks',mcp('get_tasks',{'reservation':r['id']}))
primary=next(j for j in mcp('get_tasks',{'reservation':r['id']}) if j['id']==r['initial_task'])
assert primary['ended']>=r['hard_end']-3,('terminated before hard cutoff',primary)
for j in mcp('get_tasks',{'reservation':r['id']}):
    assert j['status'] not in ('running','starting','queued'),j
r2=mcp('request_reservation',{'count':1,'duration_minutes':1,'grace_minutes':1,'purpose':'authorized release smoke test','cwd':'/home/gmtestgpu/work','script':'echo RELEASE_READY; sleep 200','start_policy':'immediate'})
(ROOT/'gmtestgpu.current').write_text(r2['id']); time.sleep(8)
emit('release',mcp('release_reservation',{'id':r2['id']})); time.sleep(8)
emit('release_tasks',mcp('get_tasks',{'reservation':r2['id']}))
for j in mcp('get_tasks',{'reservation':r2['id']}): assert j['status'] not in ('running','starting','queued'),j
emit('PASS','CUDA context, append, hard cutoff, release')


