import pathlib
source=pathlib.Path('integration_gpu.py').read_text(encoding='utf-8-sig')
exec(compile(source.split('# Driver API')[0],'integration_gpu.py','exec'))
key=call('/api/keys',{'label':'temporary integration API'})['key']
jar.clear(); op.addheaders=[('Authorization','Bearer '+key)]
help_result=mcp('get_help')
print('API_KEY_MCP_HELP_OK',bool(help_result),flush=True)
print('FINAL_TASKS',json.dumps(mcp('get_tasks')),flush=True)
# Retire only this test account after all task tests finish.
op.addheaders=[]
admin,password=pathlib.Path('/var/lib/gpu-manager/initial-admin.txt').read_text().splitlines()[:2]
call('/api/login',{'id':admin,'password':password})
print('DISABLED',call('/api/admin/user',{'id':'gmtestgpu','disabled':True}),flush=True)
