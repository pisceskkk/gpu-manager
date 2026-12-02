import argparse,pathlib,os,json,sys,getpass,urllib.request,urllib.error,ssl

from urllib.parse import urlsplit


def mcp_url(base):
    parsed=urlsplit(base)
    if (parsed.scheme!='https' or not parsed.hostname or parsed.port!=8792
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ('','/') or parsed.query or parsed.fragment):
        raise ValueError('GPU_MANAGER_URL must be https://HOST:8792')
    return base.rstrip('/')+'/mcp'


class NoMCPRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('MCP redirects are disabled; use https://HOST:8792 directly')


def mcp():
    url=mcp_url(os.environ['GPU_MANAGER_URL'])
    key=os.environ['GPU_MANAGER_API_KEY']
    context=ssl.create_default_context(cafile=os.environ.get('GPU_MANAGER_CA'))
    opener=urllib.request.build_opener(urllib.request.HTTPSHandler(context=context),NoMCPRedirect())
    for line in sys.stdin:
        try:
            message=json.loads(line)
            req=urllib.request.Request(url,json.dumps(message).encode(),headers={
                'Authorization':'Bearer '+key,'Content-Type':'application/json','Accept':'application/json, text/event-stream'})
            with opener.open(req,timeout=30) as response: body=response.read()
            if body: print(body.decode(),flush=True)
        except Exception as e:
            if isinstance(locals().get('message'),dict) and message.get('id') is not None:
                print(json.dumps({'jsonrpc':'2.0','id':message['id'],'error':{'code':-32000,'message':str(e)}}),flush=True)
            else: print(str(e),file=sys.stderr)


def main():
    parser=argparse.ArgumentParser(description='GPU cooperative scheduling and monitoring')
    parser.add_argument('--state-dir',default=os.environ.get('GPU_MANAGER_STATE','/var/lib/gpu-manager'))
    sub=parser.add_subparsers(dest='command',required=True)
    serve=sub.add_parser('serve'); serve.add_argument('--host',default='127.0.0.1'); serve.add_argument('--port',type=int,default=8792)
    serve.add_argument('--enforce',action='store_true'); serve.add_argument('--cert'); serve.add_argument('--key')
    serve.add_argument('--http-port',type=int,default=int(os.environ.get('GPU_MANAGER_HTTP_PORT','0')),
                       help='Optional extra Web HTTP port; TLS-enabled main port accepts both HTTP and HTTPS')
    sub.add_parser('mcp')
    passwd=sub.add_parser('passwd'); passwd.add_argument('user')
    sub.add_parser('audit')
    args=parser.parse_args()
    if args.command=='mcp': return mcp()
    if args.command=='serve':
        from .server import serve
        return serve(args.state_dir,args.host,args.port,pathlib.Path(__file__).parent.parent/'static',args.enforce,args.cert,args.key,args.http_port)
    if args.command=='audit':
        from .audit import watch
        return watch(args.state_dir)
    if args.command=='passwd':
        from .storage import Store
        if hasattr(os,'geteuid') and os.geteuid()!=0: raise SystemExit('需要 root 权限')
        password=getpass.getpass('新密码: ')
        if password!=getpass.getpass('再次输入: '): raise SystemExit('两次密码不一致')
        store=Store(pathlib.Path(args.state_dir)/'manager.sqlite3')
        store.update_user(args.user,{'password':password},'root-cli',cli=True)
        print('密码已更新，旧会话与 API key 已撤销。')


if __name__=='__main__': main()
