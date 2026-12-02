"""Opt-in deployed scheduling smoke test. Creates and disables two test users."""
import concurrent.futures
import http.cookiejar
import json
import math
import pathlib
import secrets
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request


def main():
    context = ssl.create_default_context(cafile='/etc/gpu-manager/server.crt')
    url = 'https://127.0.0.1:8792'
    results = []

    def client():
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), urllib.request.HTTPSHandler(context=context))

    def call(c, path, body=None):
        req = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
        try:
            with c.open(req, timeout=30) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def check(name, condition, detail=None):
        results.append({'test': name, 'passed': bool(condition), 'detail': detail})
        print(json.dumps(results[-1], ensure_ascii=False), flush=True)

    admin = client()
    uid, password = pathlib.Path('/var/lib/gpu-manager/initial-admin.txt').read_text().splitlines()[:2]
    assert call(admin, '/api/login', {'id': uid, 'password': password})[0] == 200
    users = []
    leases = []
    try:
        with tempfile.TemporaryDirectory(prefix='gpu-manager-scheduling-') as temp:
            for name in ('gmtestsched1', 'gmtestsched2'):
                key = str(pathlib.Path(temp) / name)
                subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key], check=True)
                public = pathlib.Path(key + '.pub').read_text()
                c = client()
                pw = secrets.token_urlsafe(24)
                status, data = call(c, '/api/register', {'id': name, 'password': pw, 'public_key': public})
                if status == 400 and data.get('error') == '工号已注册':
                    status, data = call(admin, '/api/admin/user', {'id': name, 'password': pw, 'disabled': False})
                assert status == 200, (status, data)
                users.append(name)
                assert call(c, '/api/login', {'id': name, 'password': pw})[0] == 200
                assert call(c, '/api/ssh-keys', {'public_key': public, 'label': 'integration test'})[0] == 200
                if len(users) == 1: a = c
                else: b = c
        start = math.ceil((time.time() + 86400) / 1800) * 1800
        form = dict(start=start, end=start+3600, count=1, cards=[0], exclusive=True, purpose='integration scheduling private purpose')
        before = call(a, '/api/state')[1]['leases']
        status, data = call(a, '/api/reservations/preview', form)
        after = call(a, '/api/state')[1]['leases']
        check('preview_no_write', status == 200 and [x['id'] for x in before] == [x['id'] for x in after])
        status, r = call(a, '/api/reservations', form)
        assert status == 200, r
        leases.append((a, r['id']))
        check('create_future_exclusive', r['start'] == start and r['cards'] == [0])
        status, data = call(b, '/api/reservations', form)
        check('conflicting_create_rejected', status == 400, data)
        status, data = call(b, '/api/reservations/preview', form)
        check('conflicting_preview_rejected', status == 400)
        form_b = dict(form, cards=[1], purpose='integration second')
        status, rb = call(b, '/api/reservations', form_b)
        assert status == 200, rb
        leases.append((b, rb['id']))
        status, data = call(a, '/api/reservations/'+r['id']+'/update', form_b)
        current = next(x for x in call(a, '/api/state')[1]['leases'] if x['id'] == r['id'])
        check('failed_edit_preserves_original', status == 400 and current['cards'] == [0] and current['start'] == start)
        status, data = call(b, '/api/reservations/'+r['id']+'/update', dict(form, cards=[2]))
        check('other_owner_cannot_edit', status == 400)
        status, data = call(b, '/api/reservations/'+r['id']+'/cancel', {})
        check('other_owner_cannot_cancel', status == 400)
        status, data = call(a, '/api/reservations/'+r['id']+'/update', dict(form, cards=[2], end=start+5400))
        check('successful_edit_keeps_id', status == 200 and data.get('id') == r['id'] and data.get('cards') == [2] and data.get('end') == start+5400)
        seen = next(x for x in call(b, '/api/state')[1]['leases'] if x['id'] == r['id'])
        check('other_user_purpose_hidden', seen['purpose'] == '')
        check('ordinary_user_admin_denied', call(a, '/api/admin/users')[0] == 403)

        def mcp(name, args=None):
            return call(a, '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args or {}}})

        status, help_data = mcp('get_help')
        check('mcp_help', status == 200 and not help_data['result']['isError'] and 'get_backfill_options' in json.dumps(help_data))
        status, data = mcp('get_backfill_options')
        check('mcp_backfill_snapshot', status == 200 and not data['result']['isError'])
        for name, args in [('request_reservation', {'count': 0}), ('submit_script', {'id': rb['id'], 'cwd': '/tmp', 'script': 'true'}), ('get_task_logs', {'task': 'missing'}), ('unknown_tool', {})]:
            status, data = mcp(name, args)
            check('mcp_invalid_'+name, status == 200 and data['result']['isError'])
        free = dict(form, cards=[3], start=start+10800, end=start+14400)
        def read_or_preview(i):
            return call(a, '/api/state') if i % 2 else call(a, '/api/reservations/preview', free)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(read_or_preview, range(64)))
        check('concurrent_64_reads_previews', all(s == 200 for s, _ in responses), {'statuses': {s: sum(x[0] == s for x in responses) for s, _ in responses}})
        # Two simultaneous writes must not both claim the same exclusive card/time.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [(c, pool.submit(call, c, '/api/reservations', free)) for c in (a, b)]
            writes = [(c, f.result()) for c, f in futures]
        for c, (status, data) in writes:
            if status == 200: leases.append((c, data['id']))
        check('concurrent_exclusive_serialized', sorted(s for _, (s, _) in writes) == [200, 400])
        check('cancel_releases_slot', call(a, '/api/reservations/'+r['id']+'/cancel', {})[0] == 200 and call(b, '/api/reservations/preview', dict(form, cards=[2]))[0] == 200)
    finally:
        for c, rid in leases:
            call(c, '/api/reservations/'+rid+'/cancel', {})
        for name in users:
            status, data = call(admin, '/api/admin/user', {'id': name, 'disabled': True})
            check('cleanup_disable_'+name, status == 200, data)
        pathlib.Path('scheduling-results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
    if not all(r['passed'] for r in results): raise SystemExit(1)


if __name__ == '__main__':
    main()
