"""Shared persistent proxy pool and multi-proxy parallel striping scheduler.

Supports:
- Combining server environment proxies (GPU_MANAGER_WEIGHT_PROXY / HTTPS_PROXY / HTTP_PROXY)
  with user-saved proxies persisted in SQLite (inside mode-0700 state dir).
- Strict credential redaction: raw passwords are never returned by APIs or written to audit logs.
- Multi-proxy parallel load balancing with adaptive throughput weighting, per-proxy concurrency
  caps, temporary cooldown on failures, and automatic cross-proxy failover.
"""

import base64
import ipaddress
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


USER_AGENT = 'gpu-manager/0.1 (cooperative-proxy-pool)'
ENV_PREFIX_RE = re.compile(r'^(?:export\s+)?(?:https?_proxy|all_proxy)\s*=\s*', re.I)


class ExplicitProxyHandler(urllib.request.ProxyHandler):
    """ProxyHandler that honors explicitly selected proxies without ambient NO_PROXY bypass."""

    def proxy_open(self, req, proxy, type):
        orig_type = req.type
        parsed = urllib.parse.urlsplit(proxy)
        proxy_type = (parsed.scheme or orig_type).lower()
        host = parsed.hostname or ''
        if ':' in host and not host.startswith('['):
            host = '[' + host + ']'
        hostport = f'{host}:{parsed.port}' if parsed.port else host
        if parsed.username is not None or parsed.password is not None:
            user_pass = '%s:%s' % (
                urllib.parse.unquote(parsed.username or ''),
                urllib.parse.unquote(parsed.password or ''),
            )
            creds = base64.b64encode(user_pass.encode('utf-8')).decode('ascii')
            req.add_header('Proxy-authorization', 'Basic ' + creds)
        req.set_proxy(hostport, proxy_type)
        if orig_type == proxy_type or orig_type == 'https':
            return None
        return self.parent.open(req, timeout=req.timeout)


def build_proxy_handler(proxy_url=None):
    """Return a urllib ProxyHandler forcing direct connection or honoring an explicit proxy URL."""
    if proxy_url and str(proxy_url).strip().lower() != 'direct':
        u = str(proxy_url).strip()
        return ExplicitProxyHandler({'http': u, 'https': u})
    return urllib.request.ProxyHandler({})


def redact_proxy_url(proxy_url):
    if not proxy_url:
        return ''
    if str(proxy_url).strip().lower() == 'direct':
        return 'direct'
    try:
        parsed = urllib.parse.urlsplit(str(proxy_url).strip())
        host = parsed.hostname or ''
        if ':' in host and not host.startswith('['):
            host = '[' + host + ']'
        port = f':{parsed.port}' if parsed.port else ''
        auth = '***@' if (parsed.username is not None or parsed.password is not None) else ''
        return f'{parsed.scheme.lower()}://{auth}{host}{port}'
    except ValueError:
        return '<invalid-proxy>'


def _is_loopback_or_link_local(host):
    h = (host or '').strip().lower()
    if h in ('localhost', 'localhost.localdomain', '0.0.0.0', '::'):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast


def normalize_proxy_url(raw, allow_loopback=False):
    """Validate and normalize a single proxy URL string (optionally stripping HTTP_PROXY= prefix)."""
    text = (raw or '').strip().strip('"\' ')
    text = ENV_PREFIX_RE.sub('', text).strip().strip('"\' ')
    if not text:
        raise ValueError('代理地址不能为空')
    if text.lower() == 'direct':
        if not allow_loopback:
            raise ValueError('请提供完整的 http:// 或 https:// 代理地址')
        return {
            'url': 'direct',
            'redacted_url': 'direct',
            'scheme': 'direct',
            'host': 'direct',
            'port': 0,
            'has_auth': False,
        }
    if '://' not in text:
        text = 'http://' + text
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or '').lower()
    if scheme not in ('http', 'https'):
        raise ValueError(f'仅支持 http:// 或 https:// 代理协议：{redact_proxy_url(text)}')
    host = (parsed.hostname or '').strip()
    if not host or any(c.isspace() for c in host):
        raise ValueError('代理主机名无效')
    try:
        port = parsed.port or (443 if scheme == 'https' else 80)
    except ValueError:
        raise ValueError('代理端口号无效')
    if not (1 <= port <= 65535):
        raise ValueError('代理端口号须在 1–65535 之间')
    if not allow_loopback and _is_loopback_or_link_local(host):
        raise ValueError(f'不允许添加本机回环或链路本地代理地址：{host}')
    if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('代理地址不应包含路径或查询参数')

    has_auth = parsed.username is not None or parsed.password is not None
    host_fmt = f'[{host}]' if (':' in host and not host.startswith('[')) else host
    if has_auth:
        user_part = parsed.username or ''
        pass_part = parsed.password or ''
        netloc = f'{user_part}:{pass_part}@{host_fmt}:{port}'
    else:
        netloc = f'{host_fmt}:{port}'
    canonical = f'{scheme}://{netloc}'
    return {
        'url': canonical,
        'redacted_url': redact_proxy_url(canonical),
        'scheme': scheme,
        'host': host.lower(),
        'port': port,
        'has_auth': has_auth,
    }


def parse_proxy_inputs(raw_input, allow_loopback=False):
    """Parse newline- or comma-separated proxy inputs (or list of strings) into normalized dicts."""
    if not raw_input:
        return []
    if isinstance(raw_input, str):
        tokens = []
        for line in raw_input.replace(';', '\n').splitlines():
            for part in line.split(','):
                s = part.strip()
                if s:
                    tokens.append(s)
    elif isinstance(raw_input, (list, tuple)):
        tokens = [str(x).strip() for x in raw_input if str(x).strip()]
    else:
        raise ValueError('代理列表格式无效')

    seen = set()
    result = []
    for tok in tokens:
        info = normalize_proxy_url(tok, allow_loopback=allow_loopback)
        key = (info['scheme'], info['host'], info['port'])
        if key not in seen:
            seen.add(key)
            result.append(info)
    return result


def env_proxy_entries():
    """Read server-configured environment proxies (allowed to include SSH -R loopback tunnels)."""
    raw = (os.environ.get('GPU_MANAGER_WEIGHT_PROXY')
           or os.environ.get('GPU_MANAGER_WEIGHT_PROXIES') or '').strip()
    if not raw:
        for key in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
            val = (os.environ.get(key) or '').strip()
            if val:
                raw = val
                break
    if not raw:
        return []
    entries = []
    for idx, item in enumerate(parse_proxy_inputs(raw, allow_loopback=True)):
        entries.append({
            'id': f'env:{idx}',
            'label': '系统环境代理' if idx == 0 else f'系统备用代理 {idx + 1}',
            'source': 'env',
            'owner': 'system',
            'enabled': True,
            'created': None,
            'last_used': None,
            'last_ok': None,
            'last_latency_ms': None,
            'last_error': '',
            **item,
        })
    return entries


class MultiProxyPool:
    """Adaptive parallel proxy scheduler for striping concurrent requests across multiple proxies."""

    def __init__(self, proxy_entries, per_proxy_cap=8):
        self.lock = threading.Lock()
        self.per_proxy_cap = max(1, int(per_proxy_cap))
        self._nodes = []
        if not proxy_entries:
            self._nodes.append(self._make_node({
                'id': 'direct', 'label': '直连', 'url': None, 'redacted_url': 'direct',
            }))
        else:
            seen = set()
            for entry in proxy_entries:
                u = entry.get('url')
                key = 'direct' if (not u or str(u).lower() == 'direct') else str(u)
                if key in seen:
                    continue
                seen.add(key)
                self._nodes.append(self._make_node(entry))
        self._rr = 0

    @staticmethod
    def _make_node(entry):
        u = entry.get('url')
        is_direct = (not u) or (str(u).lower() == 'direct')
        return {
            'id': entry.get('id') or ('direct' if is_direct else uuid.uuid4().hex[:8]),
            'label': entry.get('label') or ('直连' if is_direct else entry.get('redacted_url') or '代理'),
            'url': None if is_direct else u,
            'redacted_url': 'direct' if is_direct else (entry.get('redacted_url') or redact_proxy_url(u)),
            'in_flight': 0,
            'bytes': 0,
            'ema_bps': 0.0,
            'ok': 0,
            'errors': 0,
            'consecutive_errs': 0,
            'cooldown_until': 0.0,
            'last_error': '',
        }

    def count(self):
        return len(self._nodes)

    def has_proxy(self):
        return any(n['url'] is not None for n in self._nodes)

    def acquire(self, exclude_ids=None):
        exclude = set(exclude_ids or ())
        now = time.monotonic()
        with self.lock:
            candidates = [n for n in self._nodes if n['id'] not in exclude]
            if not candidates:
                candidates = list(self._nodes)
            healthy = [n for n in candidates if now >= n['cooldown_until']]
            pool = healthy if healthy else [min(candidates, key=lambda n: n['cooldown_until'])]

            under_cap = [n for n in pool if n['in_flight'] < self.per_proxy_cap]
            eligible = under_cap if under_cap else pool

            # Weighted least-loaded: idle cold proxies get immediate parallel work;
            # warmed proxies attract chunks proportionally to ema_bps / (in_flight + 1),
            # with round-robin tie-breaking across equal-speed proxies.
            n_total = len(self._nodes)

            def rr_rank(n):
                return (self._nodes.index(n) - self._rr) % n_total

            def score(n):
                if n['ok'] == 0:
                    return (0, n['in_flight'], rr_rank(n))
                weight = max(n['ema_bps'], 256 * 1024.0) / (n['in_flight'] + 1)
                return (1, -weight, n['in_flight'], rr_rank(n))

            cold_idle = [n for n in eligible if n['ok'] == 0 and n['in_flight'] == 0]
            if cold_idle:
                chosen = min(cold_idle, key=rr_rank)
            else:
                chosen = min(eligible, key=score)
            self._rr = (self._nodes.index(chosen) + 1) % n_total

            chosen['in_flight'] += 1
            return {
                'id': chosen['id'],
                'label': chosen['label'],
                'url': chosen['url'],
                'redacted_url': chosen['redacted_url'],
            }

    def release(self, proxy_id, bytes_transferred=0, duration_s=0.0, error=None):
        now = time.monotonic()
        with self.lock:
            node = next((n for n in self._nodes if n['id'] == proxy_id), None)
            if not node:
                return
            node['in_flight'] = max(0, node['in_flight'] - 1)
            if bytes_transferred > 0:
                node['bytes'] += int(bytes_transferred)
            if error is None:
                node['ok'] += 1
                node['consecutive_errs'] = 0
                node['cooldown_until'] = 0.0
                node['last_error'] = ''
                if bytes_transferred > 0 and duration_s > 0.02:
                    inst = bytes_transferred / duration_s
                    node['ema_bps'] = inst if node['ema_bps'] <= 0 else (0.65 * node['ema_bps'] + 0.35 * inst)
            else:
                node['errors'] += 1
                node['consecutive_errs'] += 1
                node['last_error'] = str(error)[:160]
                if len(self._nodes) > 1:
                    cooldown = min(30.0, 3.0 * (2 ** (node['consecutive_errs'] - 1)))
                    node['cooldown_until'] = now + cooldown

    def record_bytes(self, proxy_id, delta_bytes):
        if delta_bytes <= 0:
            return
        with self.lock:
            node = next((n for n in self._nodes if n['id'] == proxy_id), None)
            if node:
                node['bytes'] += int(delta_bytes)

    def snapshot(self):
        now = time.monotonic()
        with self.lock:
            return [{
                'id': n['id'],
                'label': n['label'],
                'redacted_url': n['redacted_url'],
                'in_flight': n['in_flight'],
                'bytes': n['bytes'],
                'speed_bps': round(n['ema_bps'], 1),
                'ok': n['ok'],
                'errors': n['errors'],
                'cooling_down': now < n['cooldown_until'],
                'last_error': n['last_error'],
            } for n in self._nodes]


class ProxyManager:
    """Manages persistent saved proxies + server env proxies with strict credential redaction."""

    def __init__(self, store, now_fn=None, allow_loopback=False, explicit_env_proxies=None):
        self.store = store
        self.now_fn = now_fn or time.time
        self.allow_loopback = allow_loopback
        self._explicit_env_proxies = list(explicit_env_proxies) if explicit_env_proxies is not None else None
        self.lock = threading.RLock()
        self._env_disabled = set()

        with self.store.lock, self.store.db:
            self.store.db.execute('''
                CREATE TABLE IF NOT EXISTS proxy_endpoints(
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    url TEXT NOT NULL,
                    redacted_url TEXT NOT NULL,
                    scheme TEXT NOT NULL,
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    has_auth INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    owner TEXT NOT NULL,
                    created REAL NOT NULL,
                    last_used REAL,
                    last_ok INTEGER,
                    last_latency_ms INTEGER,
                    last_error TEXT NOT NULL DEFAULT ''
                )
            ''')

    def _env_entries(self):
        if self._explicit_env_proxies is not None:
            out = []
            for idx, raw in enumerate(self._explicit_env_proxies):
                info = normalize_proxy_url(raw, allow_loopback=True)
                pid = f'env:{idx}'
                out.append({
                    'id': pid,
                    'label': '系统环境代理' if idx == 0 else f'系统备用代理 {idx + 1}',
                    'source': 'env',
                    'owner': 'system',
                    'enabled': pid not in self._env_disabled,
                    'created': None,
                    'last_used': None,
                    'last_ok': None,
                    'last_latency_ms': None,
                    'last_error': '',
                    **info,
                })
            return out
        entries = env_proxy_entries()
        for e in entries:
            e['enabled'] = e['id'] not in self._env_disabled
        return entries

    def _saved_rows(self):
        with self.store.lock:
            rows = self.store.db.execute(
                'SELECT * FROM proxy_endpoints ORDER BY created ASC'
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _public_entry(entry, user=None):
        is_env = entry.get('source') == 'env'
        can_manage = (not is_env) and (
            user is None or user['role'] in ('admin', 'initial_admin') or entry.get('owner') == user['id']
        )
        return {
            'id': entry['id'],
            'label': entry['label'],
            'redacted_url': entry['redacted_url'],
            'scheme': entry['scheme'],
            'host': entry['host'],
            'port': int(entry['port']),
            'has_auth': bool(entry['has_auth']),
            'enabled': bool(entry['enabled']),
            'source': entry.get('source', 'saved'),
            'owner': entry.get('owner', ''),
            'created': entry.get('created'),
            'last_used': entry.get('last_used'),
            'last_ok': None if entry.get('last_ok') is None else bool(entry['last_ok']),
            'last_latency_ms': entry.get('last_latency_ms'),
            'last_error': entry.get('last_error') or '',
            'can_manage': can_manage,
        }

    def list_proxies(self, user=None):
        items = []
        seen_keys = set()
        for e in self._env_entries():
            seen_keys.add((e['scheme'], e['host'], int(e['port'])))
            items.append(self._public_entry(e, user))
        for r in self._saved_rows():
            r['source'] = 'saved'
            key = (r['scheme'], r['host'], int(r['port']))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            items.append(self._public_entry(r, user))
        enabled_proxies = [x for x in items if x['enabled'] and x['scheme'] != 'direct']
        mode = 'multi_proxy' if len(enabled_proxies) > 1 else ('proxy' if len(enabled_proxies) == 1 else 'direct')
        return {'mode': mode, 'proxies': items, 'enabled_count': len(enabled_proxies)}

    def add_proxies(self, user, raw_proxies, label='', enabled=True):
        parsed = parse_proxy_inputs(raw_proxies, allow_loopback=self.allow_loopback)
        if not parsed:
            raise ValueError('请提供至少一个有效的代理地址')
        clean_label = str(label or '').strip()[:60]
        now = self.now_fn()
        saved = []
        with self.lock, self.store.lock, self.store.db:
            for idx, info in enumerate(parsed):
                existing = self.store.db.execute(
                    'SELECT * FROM proxy_endpoints WHERE scheme=? AND host=? AND port=?',
                    (info['scheme'], info['host'], info['port']),
                ).fetchone()
                entry_label = clean_label if (clean_label and len(parsed) == 1) else (
                    f'{clean_label} #{idx + 1}' if clean_label else f"{info['host']}:{info['port']}"
                )
                if existing:
                    ex = dict(existing)
                    if ex['owner'] != user['id'] and user['role'] not in ('admin', 'initial_admin'):
                        # Reuse existing record safely without overwriting another user's credentials
                        saved.append(self._public_entry({**ex, 'source': 'saved'}, user))
                        continue
                    self.store.db.execute(
                        '''UPDATE proxy_endpoints
                           SET label=?, url=?, redacted_url=?, has_auth=?, enabled=?
                           WHERE id=?''',
                        (
                            clean_label or ex['label'],
                            info['url'],
                            info['redacted_url'],
                            1 if info['has_auth'] else 0,
                            1 if enabled else 0,
                            ex['id'],
                        ),
                    )
                    row = dict(self.store.db.execute('SELECT * FROM proxy_endpoints WHERE id=?', (ex['id'],)).fetchone())
                    row['source'] = 'saved'
                    saved.append(self._public_entry(row, user))
                else:
                    pid = uuid.uuid4().hex[:12]
                    self.store.db.execute(
                        '''INSERT INTO proxy_endpoints VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,'')''',
                        (
                            pid, entry_label, info['url'], info['redacted_url'],
                            info['scheme'], info['host'], info['port'],
                            1 if info['has_auth'] else 0, 1 if enabled else 0,
                            user['id'], now,
                        ),
                    )
                    row = dict(self.store.db.execute('SELECT * FROM proxy_endpoints WHERE id=?', (pid,)).fetchone())
                    row['source'] = 'saved'
                    saved.append(self._public_entry(row, user))
        self.store.log(user['id'], 'proxy_saved', {'proxies': [s['redacted_url'] for s in saved]})
        return saved

    def update_proxy(self, user, proxy_id, enabled=None, label=None):
        with self.lock:
            if proxy_id.startswith('env:'):
                env_list = self._env_entries()
                target = next((e for e in env_list if e['id'] == proxy_id), None)
                if not target:
                    raise ValueError('代理不存在')
                if enabled is not None:
                    if enabled:
                        self._env_disabled.discard(proxy_id)
                    else:
                        self._env_disabled.add(proxy_id)
                    target['enabled'] = bool(enabled)
                return self._public_entry(target, user)

            with self.store.lock, self.store.db:
                row = self.store.db.execute('SELECT * FROM proxy_endpoints WHERE id=?', (proxy_id,)).fetchone()
                if not row:
                    raise ValueError('代理不存在')
                d = dict(row)
                if d['owner'] != user['id'] and user['role'] not in ('admin', 'initial_admin'):
                    raise ValueError('只能管理自己添加的代理')
                new_enabled = int(bool(enabled)) if enabled is not None else d['enabled']
                new_label = str(label).strip()[:60] if (label is not None and str(label).strip()) else d['label']
                self.store.db.execute(
                    'UPDATE proxy_endpoints SET enabled=?, label=? WHERE id=?',
                    (new_enabled, new_label, proxy_id),
                )
                updated = dict(self.store.db.execute('SELECT * FROM proxy_endpoints WHERE id=?', (proxy_id,)).fetchone())
                updated['source'] = 'saved'
                return self._public_entry(updated, user)

    def remove_proxy(self, user, proxy_id):
        if proxy_id.startswith('env:'):
            raise ValueError('系统环境代理不可删除，可在服务环境配置中修改')
        with self.lock, self.store.lock, self.store.db:
            row = self.store.db.execute('SELECT * FROM proxy_endpoints WHERE id=?', (proxy_id,)).fetchone()
            if not row:
                raise ValueError('代理不存在')
            d = dict(row)
            if d['owner'] != user['id'] and user['role'] not in ('admin', 'initial_admin'):
                raise ValueError('只能删除自己添加的代理')
            self.store.db.execute('DELETE FROM proxy_endpoints WHERE id=?', (proxy_id,))
        self.store.log(user['id'], 'proxy_removed', {'id': proxy_id, 'redacted_url': d['redacted_url']})
        return {'ok': True, 'removed': proxy_id}

    def resolve_runtime_proxies(self, user=None, proxy_ids=None, extra_proxies=None, save_extra=False, include_env=True):
        """Build deduplicated runtime proxy descriptors (with real URLs kept strictly server-side)."""
        extra_parsed = parse_proxy_inputs(extra_proxies, allow_loopback=self.allow_loopback) if extra_proxies else []
        saved_extra_ids = []
        if extra_parsed and save_extra and user is not None:
            saved_list = self.add_proxies(user, [x['url'] for x in extra_parsed], enabled=True)
            saved_extra_ids = [s['id'] for s in saved_list]

        all_known = {}
        if include_env:
            for e in self._env_entries():
                all_known[e['id']] = e
        for r in self._saved_rows():
            r['source'] = 'saved'
            all_known[r['id']] = r

        selected = []
        if proxy_ids is not None:
            wanted = list(proxy_ids) + saved_extra_ids
            for pid in wanted:
                entry = all_known.get(pid)
                if entry:
                    selected.append(entry)
        else:
            for entry in all_known.values():
                if entry.get('enabled'):
                    selected.append(entry)

        # Append any unsaved ad-hoc extra proxies
        if extra_parsed and not save_extra:
            for idx, info in enumerate(extra_parsed):
                selected.append({
                    'id': f'adhoc:{idx}',
                    'label': f"临时代理 {info['host']}:{info['port']}",
                    'source': 'adhoc',
                    **info,
                })

        # Deduplicate by (scheme, host, port) while marking last_used on saved proxies
        deduped = []
        seen = set()
        used_saved_ids = []
        for item in selected:
            key = (item['scheme'], item['host'], int(item['port']))
            if key in seen:
                continue
            seen.add(key)
            deduped.append({
                'id': item['id'],
                'label': item['label'],
                'url': None if item['scheme'] == 'direct' else item['url'],
                'redacted_url': item['redacted_url'],
            })
            if item.get('source') == 'saved':
                used_saved_ids.append(item['id'])

        if used_saved_ids:
            now = self.now_fn()
            with self.store.lock, self.store.db:
                for pid in used_saved_ids:
                    self.store.db.execute('UPDATE proxy_endpoints SET last_used=? WHERE id=?', (now, pid))
        return deduped

    def test_proxies(self, user=None, proxy_ids=None, extra_proxies=None,
                     test_url='https://www.modelscope.cn/api/v1/models/Qwen/Qwen2.5-0.5B-Instruct'):
        """Probe each proxy in parallel and persist health/latency metrics for saved proxies."""
        runtime = self.resolve_runtime_proxies(
            user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_extra=False,
        )
        if not runtime:
            runtime = [{'id': 'direct', 'label': '直连', 'url': None, 'redacted_url': 'direct'}]

        results = [None] * len(runtime)

        def probe_one(idx, entry):
            t0 = time.monotonic()
            opener = urllib.request.build_opener(build_proxy_handler(entry['url']))
            req = urllib.request.Request(test_url, headers={'User-Agent': USER_AGENT})
            ok = False
            status = 0
            err_msg = ''
            try:
                with opener.open(req, timeout=8) as resp:
                    resp.read(256)
                    status = resp.status
                    ok = 200 <= status < 400
            except urllib.error.HTTPError as e:
                status = e.code
                try:
                    e.close()
                except Exception:
                    pass
                ok = 200 <= status < 400
                if not ok:
                    err_msg = f'HTTP {status}'
            except Exception as e:
                err_msg = str(e)[:180]
            latency = int((time.monotonic() - t0) * 1000)
            results[idx] = {
                'id': entry['id'],
                'label': entry['label'],
                'redacted_url': entry['redacted_url'],
                'ok': ok,
                'status': status,
                'latency_ms': latency,
                'error': err_msg,
            }
            if not str(entry['id']).startswith(('env:', 'adhoc:', 'direct')):
                with self.store.lock, self.store.db:
                    self.store.db.execute(
                        'UPDATE proxy_endpoints SET last_ok=?, last_latency_ms=?, last_error=? WHERE id=?',
                        (1 if ok else 0, latency, err_msg, entry['id']),
                    )

        threads = []
        for idx, entry in enumerate(runtime):
            t = threading.Thread(target=probe_one, args=(idx, entry), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=10)
        return {'probes': [r for r in results if r is not None]}
