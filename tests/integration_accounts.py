"""Opt-in deployed-host account integration test; run as root on the test host."""
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

OWNER = 'gmtestacct'
BASE = 'https://127.0.0.1:8792'
STATE = Path('/var/lib/gpu-manager')
CTX = ssl.create_default_context(cafile='/etc/gpu-manager/server.crt')


def client():
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=CTX),
                                      urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def request(c, path, body=None, token=None, expect=200):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(BASE + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        with c.open(req, timeout=30) as response:
            status, result = response.status, json.load(response)
    except urllib.error.HTTPError as error:
        status, result = error.code, json.load(error)
    assert status == expect, (path, status, result)
    return result


def run(argv):
    return subprocess.run(argv, capture_output=True, text=True)


def main():
    admin, user, bearer = client(), client(), client()
    aid, password = (STATE / 'initial-admin.txt').read_text().splitlines()[:2]
    request(admin, '/api/login', {'id': aid, 'password': password})
    registered = False
    with tempfile.TemporaryDirectory(prefix='gpu-manager-account-test-') as tmp:
        temp = Path(tmp)
        for name in ('key1', 'key2'):
            p = run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(temp / name)])
            assert p.returncode == 0, p.stderr
        known = temp / 'known_hosts'
        known.write_text(''.join('127.0.0.1 ' + p.read_text() for p in Path('/etc/ssh').glob('ssh_host_*_key.pub')))

        def ssh(key):
            return run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=yes',
                        '-o', 'UserKnownHostsFile=' + str(known), '-o', 'IdentitiesOnly=yes', '-i', str(temp / key),
                        OWNER + '@127.0.0.1', 'id -un'])

        try:
            pw = secrets.token_urlsafe(24)
            request(user, '/api/register', {'id': OWNER, 'password': pw, 'public_key': (temp / 'key1.pub').read_text()})
            registered = True
            request(user, '/api/login', {'id': OWNER, 'password': pw})
            print('PASS registration and password login')
            request(user, '/api/admin/users', expect=403)
            print('PASS ordinary user cannot read admin users')
            token = request(user, '/api/keys', {'label': 'integration-account-test'})['key']
            help_result = request(bearer, '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                                   'params': {'name': 'get_help', 'arguments': {}}}, token)
            assert 'result' in help_result and not help_result['result'].get('isError'), help_result
            print('PASS API key authenticates MCP get_help')
            groups = run(['id', '-nG', OWNER]).stdout.split()
            assert {'docker', 'gpu-data'} <= set(groups), groups
            result = run(['runuser', '-u', OWNER, '--', 'docker', 'ps', '--format', '{{.ID}}'])
            assert result.returncode == 0, result.stderr
            for folder in ('/data', '/home/' + OWNER):
                target = folder + '/.gmtestacct-permission-check'
                result = run(['runuser', '-u', OWNER, '--', 'python3', '-c',
                              'from pathlib import Path; p=Path(' + repr(target) + '); p.write_text("test"); p.unlink()'])
                assert result.returncode == 0, result.stderr
            print('PASS Docker access, /data write, own home write')
            assert ssh('key1').returncode == 0, 'initial SSH key rejected'
            fp2 = request(user, '/api/ssh-keys', {'public_key': (temp / 'key2.pub').read_text(), 'label': 'second test key'})['fingerprint']
            assert ssh('key2').returncode == 0, 'second SSH key rejected'
            request(user, '/api/ssh-keys/revoke', {'fingerprint': fp2})
            assert ssh('key2').returncode != 0, 'revoked SSH key accepted'
            first = request(user, '/api/ssh-keys')[0]['fingerprint']
            request(user, '/api/ssh-keys/revoke', {'fingerprint': first}, expect=400)
            print('PASS SSH multiple keys, revoke, retain last key')
            request(admin, '/api/admin/user', {'id': OWNER, 'disabled': True})
            request(user, '/api/state', expect=401)
            request(bearer, '/api/state', token=token, expect=401)
            assert ssh('key1').returncode != 0, 'disabled SSH user accepted'
            assert not Path('/home/' + OWNER + '/.ssh/authorized_keys').read_text().strip()
            print('PASS disabled account revokes session, API key, SSH access')
            request(admin, '/api/admin/user', {'id': OWNER, 'disabled': False})
            request(user, '/api/login', {'id': OWNER, 'password': pw})
            assert ssh('key1').returncode == 0, 'reenabled SSH user rejected'
            request(bearer, '/api/state', token=token, expect=401)
            print('PASS reenable restores SSH/password; old API key stays revoked')
        finally:
            if registered:
                request(admin, '/api/admin/user', {'id': OWNER, 'disabled': True})
                sys.path.insert(0, '/opt/gpu-manager')
                from gpumanager.storage import Store
                from gpumanager.ssh_accounts import SSHAccounts
                store = Store(STATE / 'manager.sqlite3')
                accounts = SSHAccounts(store, STATE)
                fingerprints = [r[0] for r in store.db.execute('SELECT fingerprint FROM ssh_keys WHERE owner=?', (OWNER,))]
                for fingerprint in fingerprints:
                    accounts.remove(OWNER, fingerprint)
                print('CLEANUP disabled gmtestacct and revoked all test SSH keys')


if __name__ == '__main__':
    main()
