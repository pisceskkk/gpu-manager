"""Independent auditd consumer, surviving a SIGKILL of the main service."""
import pathlib,time,re,json
from .storage import Store


def parse_record(line):
    if 'type=SYSCALL' not in line or 'gpu_manager_signals' not in line: return None
    fields=dict(re.findall(r'(\w+)=("[^"]*"|\S+)',line))
    # Linux x86_64 syscall numbers: kill=62, tkill=200, tgkill=234.
    syscall=fields.get('syscall')
    if syscall not in ('62','200','234') or fields.get('success')!='yes': return None
    target_arg='a1' if syscall=='234' else 'a0'
    sig_arg='a2' if syscall=='234' else 'a1'
    try:
        target=int(fields[target_arg],16); sig=int(fields[sig_arg],16)
        if target>=2**63: target-=2**64
        return {'target':target,'signal':sig,'sender_pid':int(fields['pid']),
                'uid':fields.get('uid'),'login_uid':fields.get('auid'),
                'session':fields.get('ses'),'terminal':fields.get('tty'),
                'command':fields.get('comm','').strip('"'),'executable':fields.get('exe','').strip('"'),
                'audit_event':re.search(r'msg=audit\(([^)]+)\)',line).group(1)}
    except (ValueError,KeyError,AttributeError): return None


def watch(state_dir):
    from .server import sender_info
    store=Store(pathlib.Path(state_dir)/'manager.sqlite3')
    audit=pathlib.Path('/var/log/audit/audit.log')
    store.log('audit','signal_auditor_started',{})
    handle=None; inode=None
    while True:
        try:
            st=audit.stat()
            if handle is None or st.st_ino!=inode:
                if handle: handle.close()
                handle=audit.open(errors='replace'); inode=st.st_ino
                handle.seek(0,2)
            line=handle.readline()
            if not line: time.sleep(.2); continue
            event=parse_record(line)
            if not event: continue
            rows=store.db.execute("SELECT data FROM logs WHERE event='service_started' ORDER BY id DESC LIMIT 100").fetchall()
            pids={json.loads(r[0]).get('pid') for r in rows}
            if event['target'] not in pids: continue
            origin=sender_info(event['sender_pid'])
            event['ssh_connection']=origin.get('ssh_connection')
            # auditd login/session records retain peer IP even after the sender exits.
            if not event['ssh_connection'] and event.get('session') not in (None,'4294967295'):
                try:
                    import subprocess
                    r=subprocess.run(['ausearch','--session',event['session'],'-m','USER_LOGIN','--raw'],capture_output=True,text=True,timeout=5)
                    peers=re.findall(r'addr=([^ ]+)',r.stdout)
                    event['remote_address']=next((a for a in reversed(peers) if a not in ('?','(null)')),None)
                except Exception: event['remote_address']=None
            store.log('audit','service_signal',event)
        except FileNotFoundError:
            time.sleep(2)

