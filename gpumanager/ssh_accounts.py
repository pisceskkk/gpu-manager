"""Manage only Linux accounts created by this application; never adopt existing users."""
import os,pathlib,subprocess,json,tempfile,re


def validate_key(value):
    value=value.strip()
    if '\n' in value or '\r' in value or len(value)>16384:
        raise ValueError('每次提交一行 OpenSSH 公钥')
    parts=value.split()
    if len(parts)<2 or parts[0] not in ('ssh-ed25519','ssh-rsa','ecdsa-sha2-nistp256','ecdsa-sha2-nistp384','ecdsa-sha2-nistp521','sk-ssh-ed25519@openssh.com','sk-ecdsa-sha2-nistp256@openssh.com'):
        raise ValueError('需要 OpenSSH 公钥，不能提交私钥或 authorized_keys 选项')
    with tempfile.NamedTemporaryFile(mode='w',suffix='.pub',delete=False) as f:
        f.write(value+'\n'); name=f.name
    try:
        r=subprocess.run(['ssh-keygen','-l','-f',name],capture_output=True,text=True,timeout=5)
        if r.returncode: raise ValueError('SSH 公钥格式无效')
        fingerprint=r.stdout.split()[1]
    finally: os.unlink(name)
    return ' '.join(parts[:2]),fingerprint


class SSHAccounts:
    def __init__(self,store,state_dir):
        self.store=store; self.state=pathlib.Path(state_dir)
        with store.lock,store.db:
            store.db.executescript('''CREATE TABLE IF NOT EXISTS ssh_keys(
              fingerprint TEXT PRIMARY KEY,owner TEXT,key TEXT,label TEXT,created REAL);
              CREATE TABLE IF NOT EXISTS linux_users(owner TEXT PRIMARY KEY,uid INTEGER);''')

    def ensure(self,owner):
        import pwd
        with self.store.lock:
            registered=self.store.db.execute('SELECT uid FROM linux_users WHERE owner=?',(owner,)).fetchone()
            try: existing=pwd.getpwnam(owner)
            except KeyError: existing=None
            if registered:
                if not existing or existing.pw_uid!=registered[0]: raise ValueError('系统账号身份发生变化，需要管理员检查')
                return existing
            if existing: raise ValueError('工号与已有 Linux 账号冲突，不能接管')
            if not re.fullmatch(r'[a-z][a-z0-9_-]{2,31}',owner): raise ValueError('SSH 工号必须使用小写字母、数字、下划线或连字符')
            home=pathlib.Path('/home')/owner
            if home.exists() or home.is_symlink(): raise ValueError('该工号主目录已存在，需管理员处理后注册')
            subprocess.run(['useradd','--create-home','--shell','/bin/bash','--password','*',owner],check=True,capture_output=True)
            existing=pwd.getpwnam(owner)
            subprocess.run(['usermod','--append','--groups','docker,gpu-data',owner],check=True,capture_output=True)
            with self.store.db: self.store.db.execute('INSERT INTO linux_users VALUES(?,?)',(owner,existing.pw_uid))
            work=home/'work'; work.mkdir(mode=0o750); os.chown(work,existing.pw_uid,existing.pw_gid)
            return existing

    def sync(self,owner,disabled=False):
        account=self.ensure(owner)
        subprocess.run(['usermod','--append','--groups','docker,gpu-data',owner],check=True,capture_output=True)
        home=pathlib.Path(account.pw_dir)
        if home!=pathlib.Path('/home')/owner or home.is_symlink(): raise ValueError('用户主目录不安全')
        ssh=home/'.ssh'
        if ssh.is_symlink(): raise ValueError('.ssh 不能是符号链接')
        ssh.mkdir(mode=0o700,exist_ok=True)
        os.chmod(ssh,0o700); os.chown(ssh,account.pw_uid,account.pw_gid)
        with self.store.lock:
            keys=[r[0] for r in self.store.db.execute('SELECT key FROM ssh_keys WHERE owner=?',(owner,))]
        target=ssh/'authorized_keys'
        if target.is_symlink(): raise ValueError('authorized_keys 不能是符号链接')
        # The application owns this authorized_keys file for its managed accounts.
        fd,name=tempfile.mkstemp(prefix='.gpu-manager-',dir=ssh)
        try:
            with os.fdopen(fd,'w') as f:
                f.write('' if disabled else '\n'.join(keys)+'\n')
                f.flush(); os.fsync(f.fileno())
            os.chmod(name,0o600); os.chown(name,account.pw_uid,account.pw_gid)
            os.replace(name,target)
        finally:
            if os.path.exists(name): os.unlink(name)
        subprocess.run(['usermod','--expiredate','1970-01-02' if disabled else '',
                        '--shell','/usr/sbin/nologin' if disabled else '/bin/bash',owner],check=True,capture_output=True)

    def add(self,owner,value,label):
        import time
        key,fp=validate_key(value)
        with self.store.lock,self.store.db:
            old=self.store.db.execute('SELECT owner FROM ssh_keys WHERE fingerprint=?',(fp,)).fetchone()
            if old and old[0]!=owner: raise ValueError('公钥已被其他工号登记')
            self.store.db.execute('INSERT OR REPLACE INTO ssh_keys VALUES(?,?,?,?,?)',(fp,owner,key,label[:100],time.time()))
        self.sync(owner,bool(self.store.user(owner)['disabled']))
        self.store.log(owner,'ssh_key_added',{'fingerprint':fp})
        return fp

    def remove(self,owner,fp):
        with self.store.lock,self.store.db:
            count=self.store.db.execute('SELECT COUNT(*) FROM ssh_keys WHERE owner=?',(owner,)).fetchone()[0]
            if count<=1 and not self.store.user(owner)['disabled']: raise ValueError('启用中的用户至少保留一把 SSH 公钥')
            self.store.db.execute('DELETE FROM ssh_keys WHERE owner=? AND fingerprint=?',(owner,fp))
        self.sync(owner,bool(self.store.user(owner)['disabled']))
        self.store.log(owner,'ssh_key_removed',{'fingerprint':fp})
