import sqlite3, threading, json, time, secrets, hashlib, hmac, re, math
from contextlib import contextmanager


# Browser login sessions last one month; server.py sends the same Max-Age in Set-Cookie.
SESSION_TTL = 30 * 86400


class Store:
    def __init__(self,path):
        self.lock=threading.RLock()
        self.db=sqlite3.connect(path,check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,password TEXT,role TEXT,disabled INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY,owner TEXT,kind TEXT,label TEXT,expires REAL,created REAL);
        CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY,data TEXT);
        CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY,at REAL,actor TEXT,event TEXT,data TEXT);
        CREATE TABLE IF NOT EXISTS metrics(bucket INTEGER PRIMARY KEY,samples INTEGER,util REAL,hbm REAL,internal REAL);
        CREATE TABLE IF NOT EXISTS metric_rollups(grain TEXT,bucket INTEGER,samples INTEGER,util REAL,hbm REAL,internal REAL,
            PRIMARY KEY(grain,bucket));
        ''')
        # Transfer legacy hourly sums once; never manufacture minute observations.
        with self.db:
            for row in self.db.execute('SELECT * FROM metrics').fetchall():
                for grain,bucket in [('hour',row['bucket']),('day',int((row['bucket']+28800)//86400)*86400-28800)]:
                    self.db.execute('''INSERT INTO metric_rollups VALUES(?,?,?,?,?,?) ON CONFLICT(grain,bucket) DO UPDATE SET
                        samples=samples+excluded.samples,util=util+excluded.util,hbm=hbm+excluded.hbm,internal=internal+excluded.internal''',
                        (grain,bucket,row['samples'],row['util'],row['hbm'],row['internal']))
            self.db.execute('DELETE FROM metrics')
            self._prune_metrics(time.time())
        self.db.commit()

    def password(self,password,salt=None):
        salt=salt or secrets.token_hex(16)
        digest=hashlib.scrypt(password.encode(),salt=salt.encode(),n=16384,r=8,p=1).hex()
        return salt+':'+digest

    def create_user(self,uid,password,role='user'):
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{2,31}',uid):
            raise ValueError('工号须为 3–32 位字母、数字、下划线或连字符，且以字母开头')
        if len(password)>1024: raise ValueError('密码过长')
        with self.lock,self.db:
            self.db.execute('INSERT INTO users VALUES(?,?,?,0)',(uid,self.password(password),role))

    def bootstrap(self):
        with self.lock:
            if self.db.execute("SELECT 1 FROM users WHERE role='initial_admin'").fetchone(): return None
            password=secrets.token_urlsafe(20)
            self.create_user('q00946761',password,'initial_admin')
            return password

    def user(self,uid):
        with self.lock:
            r=self.db.execute('SELECT id,role,disabled FROM users WHERE id=?',(uid,)).fetchone()
            return dict(r) if r else None

    def login(self,uid,password):
        with self.lock:
            r=self.db.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            # Equal-cost password hashing for unknown users.
            stored=r['password'] if r else '00000000000000000000000000000000:invalid'
            candidate=self.password(password,stored.split(':')[0])
            if not hmac.compare_digest(stored,candidate) or not r or r['disabled']:
                raise ValueError('工号、密码错误或账号已停用')
            return self.token(uid,'session','browser',time.time()+SESSION_TTL)

    def token(self,uid,kind,label,expires=None):
        value=secrets.token_urlsafe(32)
        with self.lock,self.db:
            self.db.execute('INSERT INTO tokens VALUES(?,?,?,?,?,?)',
                            (hashlib.sha256(value.encode()).hexdigest(),uid,kind,label,expires,time.time()))
        return value

    def auth(self,value):
        if not value: return None
        with self.lock:
            r=self.db.execute('''SELECT users.id,users.role,users.disabled,tokens.kind FROM tokens JOIN users
                ON tokens.owner=users.id WHERE tokens.hash=? AND (expires IS NULL OR expires>?)''',
                (hashlib.sha256(value.encode()).hexdigest(),time.time())).fetchone()
            return dict(r) if r and not r['disabled'] else None

    def update_user(self,uid,changes,actor,cli=False):
        target=self.user(uid)
        if not target: raise ValueError('用户不存在')
        if 'role' in changes and changes['role'] not in ('user','admin'):
            raise ValueError('初始管理员不可被分配')
        if target['role']=='initial_admin' and any(k in changes for k in ('role','disabled')):
            raise ValueError('初始管理员身份不可修改或停用')
        if target['role']=='initial_admin' and actor!=uid and not cli:
            raise ValueError('其他管理员不能修改初始管理员密码')
        with self.lock,self.db:
            if 'password' in changes:
                self.db.execute('UPDATE users SET password=? WHERE id=?',(self.password(changes['password']),uid))
            if 'role' in changes:
                self.db.execute('UPDATE users SET role=? WHERE id=?',(changes['role'],uid))
            if 'disabled' in changes:
                self.db.execute('UPDATE users SET disabled=? WHERE id=?',(int(changes['disabled']),uid))
            self.db.execute('DELETE FROM tokens WHERE owner=?',(uid,))
        self.log(actor,'user_changed',{'id':uid,'fields':list(changes)})

    def log(self,actor,event,data):
        with self.lock,self.db:
            self.db.execute('INSERT INTO logs(at,actor,event,data) VALUES(?,?,?,?)',
                            (time.time(),actor,event,json.dumps(data,ensure_ascii=False)))

    def load(self):
        with self.lock:
            r=self.db.execute('SELECT data FROM state WHERE id=1').fetchone()
            return json.loads(r[0]) if r else []

    def save(self,leases):
        with self.lock,self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(json.dumps(leases),))

    def metric(self,now,util,hbm,internal=0):
        with self.lock,self.db:
            for grain,step in [('minute',60),('hour',3600),('day',86400)]:
                offset=28800 if grain=='day' else 0
                bucket=int((now+offset)//step)*step-offset
                self.db.execute('''INSERT INTO metric_rollups VALUES(?,?,1,?,?,?) ON CONFLICT(grain,bucket) DO UPDATE SET
                    samples=samples+1,util=util+excluded.util,hbm=hbm+excluded.hbm,internal=internal+excluded.internal''',
                    (grain,bucket,util,hbm,internal))
            self._prune_metrics(now)

    def _prune_metrics(self,now):
        self.db.execute("DELETE FROM metric_rollups WHERE (grain='minute' AND bucket+60<=?) OR (grain='hour' AND bucket+3600<=?)",
                        (now-86400,now-7*86400))

    def history(self,grain,start,end,now=None):
        steps={'minute':60,'hour':3600,'day':86400}
        if grain not in steps: raise ValueError('请选择分钟、小时或天粒度')
        if not all(math.isfinite(x) for x in (start,end)) or start>=end: raise ValueError('开始时间须早于结束时间')
        now=time.time() if now is None else now
        cutoff={'minute':now-86400,'hour':now-7*86400,'day':0}[grain]
        with self.lock,self.db:
            self._prune_metrics(now)
            rows=self.db.execute('''SELECT bucket,samples,util/samples AS util,hbm/samples AS hbm,internal/samples AS internal
                FROM metric_rollups WHERE grain=? AND bucket<? AND bucket+?>? ORDER BY bucket LIMIT 10001''',
                (grain,min(end,now+1),steps[grain],max(start,cutoff))).fetchall()
        if len(rows)>10000: raise ValueError('时间范围过大，请缩小范围')
        return {'grain':grain,'step':steps[grain],'start':start,'end':end,'retained_since':cutoff,
                'points':[dict(r) for r in rows]}
