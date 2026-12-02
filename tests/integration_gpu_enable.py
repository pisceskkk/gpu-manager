import pathlib
source=pathlib.Path('integration_gpu.py').read_text(encoding='utf-8-sig')
exec(compile(source.split('secret=ROOT')[0],'integration_gpu.py','exec'))
admin,password=pathlib.Path('/var/lib/gpu-manager/initial-admin.txt').read_text().splitlines()[:2]
call('/api/login',{'id':admin,'password':password})
print(call('/api/admin/user',{'id':'gmtestgpu','disabled':False}))
