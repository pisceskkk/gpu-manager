"""Docker & vLLM image pull manager with free mirror fallback and multi-proxy acceleration.

Supports:
- Curated catalog of free public Docker Hub mirrors plus user-saved custom mirrors in SQLite
- Real OCI v2 manifest reachability & latency probing (rejects fake HTML 200 landing pages)
- vLLM image presets + live tag discovery for vllm/vllm-openai
- Two pull engines:
  1. `oci_proxy`: Pure-Python OCI Registry v2 puller using MultiProxyPool parallel striping,
     HTTP Range segmented layer downloads, automatic .part resume, SHA-256 layer verification,
     and direct streaming `docker load` (zero extra tar archive on disk).
  2. `docker_pull`: Native `docker pull` with automatic multi-mirror failover and automatic
     re-tagging back to canonical `vllm/vllm-openai:<tag>`.
"""

from collections import deque
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
import pathlib
import platform
import random
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .proxies import MultiProxyPool, ProxyManager, build_proxy_handler
from .weights import SafeRedirectHandler, _nearest_existing_dir


USER_AGENT = 'docker/29.1.3 gpu-manager/0.1'
OCI_ACCEPT = (
    'application/vnd.oci.image.index.v1+json, '
    'application/vnd.docker.distribution.manifest.list.v2+json, '
    'application/vnd.docker.distribution.manifest.v2+json, '
    'application/vnd.oci.image.manifest.v1+json'
)

IMAGE_REF_RE = re.compile(
    r'^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*'
    r'(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?'
    r'(?:@sha256:[0-9a-f]{64})?$'
)
HOST_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::[0-9]{1,5})?$')
REALM_RE = re.compile(r'realm="([^"]+)"')
SERVICE_RE = re.compile(r'service="([^"]+)"')
SCOPE_RE = re.compile(r'scope="([^"]+)"')

# Ordered free public Docker Hub mirrors + official Docker Hub fallback.
DEFAULT_DOCKER_MIRRORS = [
    {'id': 'builtin:1ms', 'label': '毫秒镜像 (1ms)', 'host': 'docker.1ms.run', 'prefix_mode': 'direct'},
    {'id': 'builtin:1panel-top', 'label': '1Panel 镜像源', 'host': 'docker.1panel.top', 'prefix_mode': 'direct'},
    {'id': 'builtin:gcr', 'label': 'Google Mirror (mirror.gcr.io)', 'host': 'mirror.gcr.io', 'prefix_mode': 'direct'},
    {'id': 'builtin:rat', 'label': '耗子面板镜像 (rat.dev)', 'host': 'hub.rat.dev', 'prefix_mode': 'direct'},
    {'id': 'builtin:daocloud', 'label': 'DaoCloud 镜像', 'host': 'docker.m.daocloud.io', 'prefix_mode': 'direct'},
    {'id': 'builtin:daocloud-hub', 'label': 'DaoCloud 全域代理', 'host': 'm.daocloud.io', 'prefix_mode': 'docker.io'},
    {'id': 'builtin:unsee', 'label': 'Unsee 公共镜像', 'host': 'docker-0.unsee.tech', 'prefix_mode': 'direct'},
    {'id': 'builtin:xuanyuan', 'label': '轩辕镜像 (免费)', 'host': 'docker.xuanyuan.me', 'prefix_mode': 'direct'},
    {'id': 'builtin:1panel-live', 'label': '1Panel 备用源', 'host': 'docker.1panel.live', 'prefix_mode': 'direct'},
    {'id': 'builtin:tbedu', 'label': 'TBedu 公益镜像', 'host': 'docker.tbedu.top', 'prefix_mode': 'direct'},
    {'id': 'builtin:dockerhub', 'label': 'Docker Hub 官方', 'host': 'registry-1.docker.io', 'prefix_mode': 'official'},
]

VLLM_PRESETS = [
    {'ref': 'vllm/vllm-openai:v0.33.0', 'tag': 'v0.33.0', 'note': '当前空闲服务默认镜像'},
    {'ref': 'vllm/vllm-openai:latest', 'tag': 'latest', 'note': '最新稳定版'},
    {'ref': 'vllm/vllm-openai:nightly', 'tag': 'nightly', 'note': '每日构建版'},
]

DEFAULT_LAYER_SEGMENT_THRESHOLD = 16 * 1024 * 1024
DEFAULT_LAYER_CHUNK_SIZE = 16 * 1024 * 1024
READ_BUFFER_SIZE = 256 * 1024
MAX_THREADS = 32
DEFAULT_THREADS = 8
MAX_RETRIES = 6


class PullCancelled(Exception):
    """Raised internally when a Docker image pull is cancelled."""


class OciTokenState:
    """Thread-safe OCI Bearer token holder with proactive and 401-triggered refresh."""

    def __init__(self, token='', www_auth='', repo='', expires_in=300, obtained_at=None):
        self.lock = threading.Lock()
        self.token = token or ''
        self.www_auth = www_auth or ''
        self.repo = repo or ''
        self.expires_in = max(60, int(expires_in or 300))
        self.obtained_at = time.monotonic() if obtained_at is None else obtained_at
        self.gen = 1 if self.token else 0
        self.refreshes = 0

    def get(self, refresh_fn=None):
        with self.lock:
            if (self.token and self.www_auth and refresh_fn is not None
                    and (time.monotonic() - self.obtained_at) >= max(30, self.expires_in - 120)):
                try:
                    new_tok, new_exp = refresh_fn(self.www_auth, self.repo)
                    if new_tok:
                        self.token = new_tok
                        self.expires_in = max(60, int(new_exp or self.expires_in))
                        self.obtained_at = time.monotonic()
                        self.gen += 1
                        self.refreshes += 1
                except Exception:
                    pass
            return self.token, self.gen

    def refresh_on_401(self, stale_gen, www_auth_hint, refresh_fn):
        with self.lock:
            if self.gen > stale_gen and self.token:
                return self.token, self.gen, False
            challenge = (www_auth_hint or '').strip() or self.www_auth
            if not challenge or refresh_fn is None:
                return '', self.gen, False
            new_tok, new_exp = refresh_fn(challenge, self.repo)
            if not new_tok:
                return '', self.gen, False
            self.token = new_tok
            self.www_auth = challenge
            self.expires_in = max(60, int(new_exp or 300))
            self.obtained_at = time.monotonic()
            self.gen += 1
            self.refreshes += 1
            return self.token, self.gen, True


def parse_image_ref(raw, default_repo='vllm/vllm-openai'):
    """Parse and validate a Docker image reference or bare vLLM tag."""
    text = (raw or '').strip()
    if not text or len(text) > 256:
        raise ValueError('请输入有效的镜像名称或 vLLM 标签（例如 vllm/vllm-openai:latest 或 v0.33.0）')
    if any(c in text for c in (' ', '\t', '\n', '\r', ';', '&', '|', '$', '`', '\\', '..')) or text.startswith('-'):
        raise ValueError('镜像名称包含非法字符')

    # Bare vLLM tag convenience (e.g. "latest", "nightly", "v0.33.0", "v0.10.2")
    if '/' not in text and ':' not in text and '@' not in text:
        if re.fullmatch(r'(?:latest|nightly|v[0-9][A-Za-z0-9._-]*)', text):
            text = f'{default_repo}:{text}'
        else:
            text = f'library/{text}:latest'

    registry = ''
    rest = text
    first, sep, tail = text.partition('/')
    if sep and ('.' in first or ':' in first or first == 'localhost'):
        if first.lower() in ('docker.io', 'index.docker.io', 'registry-1.docker.io'):
            rest = tail
        else:
            registry = first.lower()
            rest = tail

    digest = ''
    if '@' in rest:
        rest, digest = rest.split('@', 1)
    if ':' in rest:
        repo, tag = rest.rsplit(':', 1)
    else:
        repo, tag = rest, ('latest' if not digest else '')

    if not registry and '/' not in repo:
        repo = 'library/' + repo

    canonical = (f'{registry}/{repo}' if registry else (repo[8:] if repo.startswith('library/') else repo))
    if tag:
        canonical += ':' + tag
    if digest:
        canonical += '@' + digest

    check_target = f'{repo}:{tag}' if tag else repo
    if digest:
        check_target += '@' + digest
    if not IMAGE_REF_RE.fullmatch(check_target):
        raise ValueError(f'镜像名称格式无效：{raw}')
    if registry and not HOST_RE.fullmatch(registry):
        raise ValueError(f'镜像仓库域名无效：{registry}')

    return {
        'registry': registry,   # '' means Docker Hub
        'repo': repo,           # e.g. 'vllm/vllm-openai' or 'library/ubuntu'
        'tag': tag or 'latest',
        'digest': digest,
        'reference': digest if digest else (tag or 'latest'),
        'canonical_ref': canonical,
    }


def normalize_mirror_host(raw):
    text = (raw or '').strip().strip('"\' ')
    if not text:
        raise ValueError('镜像源地址不能为空')
    if '://' in text:
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() not in ('http', 'https'):
            raise ValueError('镜像源地址仅支持 http/https')
        host = parsed.netloc.lower().rstrip('/')
    else:
        host = text.lower().split('/', 1)[0].rstrip('/')
    if not host or not HOST_RE.fullmatch(host):
        raise ValueError(f'无效的镜像源域名：{raw}')
    return host


def mirror_pull_ref(parsed_image, mirror):
    """Build docker pull reference for a given mirror."""
    if parsed_image['registry']:
        return parsed_image['canonical_ref']
    host = mirror['host']
    mode = mirror.get('prefix_mode', 'direct')
    repo = parsed_image['repo']
    suffix = ('@' + parsed_image['digest']) if parsed_image['digest'] else (':' + parsed_image['tag'])
    if mode == 'official' or host in ('registry-1.docker.io', 'docker.io'):
        return parsed_image['canonical_ref']
    if mode == 'docker.io':
        return f'{host}/docker.io/{repo}{suffix}'
    return f'{host}/{repo}{suffix}'


def mirror_oci_repo(parsed_image, mirror):
    if parsed_image['registry']:
        return parsed_image['registry'], parsed_image['repo']
    host = mirror['host']
    mode = mirror.get('prefix_mode', 'direct')
    repo = parsed_image['repo']
    if mode == 'docker.io':
        return host, f'docker.io/{repo}'
    return host, repo


def _host_oci_arch():
    m = platform.machine().lower()
    if m in ('aarch64', 'arm64'):
        return 'arm64'
    return 'amd64'


class DockerImageManager:
    """Manages Docker mirror catalog, vLLM tag discovery, and accelerated/failover image pulls."""

    def __init__(
        self,
        store,
        proxy_manager=None,
        staging_dir=None,
        on_complete=None,
        now_fn=None,
        disk_usage_fn=None,
        allow_unsafe_endpoints=False,
        segment_threshold=DEFAULT_LAYER_SEGMENT_THRESHOLD,
        chunk_size=DEFAULT_LAYER_CHUNK_SIZE,
        docker_cmd='docker',
        retry_backoff_base=0.5,
    ):
        self.store = store
        self.proxy_manager = proxy_manager or ProxyManager(store, allow_loopback=allow_unsafe_endpoints)
        self.staging_dir = pathlib.Path(staging_dir) if staging_dir else None
        self.on_complete = on_complete
        self.now_fn = now_fn or time.time
        self.disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self.allow_unsafe_endpoints = allow_unsafe_endpoints
        self.segment_threshold = segment_threshold
        self.chunk_size = chunk_size
        self.docker_cmd = docker_cmd
        self.retry_backoff_base = retry_backoff_base

        self.lock = threading.RLock()
        self._runtime = {}
        self._job_proxies = {}
        self._builtin_disabled = set()
        self._builtin_health = {}
        self._shutdown = threading.Event()

        with self.store.lock, self.store.db:
            self.store.db.execute('''
                CREATE TABLE IF NOT EXISTS docker_mirrors(
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    host TEXT NOT NULL UNIQUE,
                    prefix_mode TEXT NOT NULL DEFAULT 'direct',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    owner TEXT NOT NULL,
                    created REAL NOT NULL,
                    last_ok INTEGER,
                    last_latency_ms INTEGER,
                    last_error TEXT NOT NULL DEFAULT ''
                )
            ''')
            self.store.db.execute('''
                CREATE TABLE IF NOT EXISTS docker_pulls(
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    image TEXT NOT NULL,
                    canonical_ref TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    active_mirror TEXT NOT NULL,
                    tried_mirrors_json TEXT NOT NULL,
                    layers_total INTEGER NOT NULL,
                    layers_done INTEGER NOT NULL,
                    total_bytes INTEGER NOT NULL,
                    downloaded_bytes INTEGER NOT NULL,
                    threads INTEGER NOT NULL,
                    log_tail TEXT NOT NULL,
                    error TEXT NOT NULL,
                    created REAL NOT NULL,
                    started REAL,
                    updated REAL NOT NULL,
                    finished REAL
                )
            ''')
            now = self.now_fn()
            self.store.db.execute(
                "UPDATE docker_pulls SET status='failed', error=?, updated=?, finished=? "
                "WHERE status IN ('queued','pulling','loading')",
                ('服务重启导致拉取中断，可重新发起拉取', now, now),
            )

    # ---------- Mirror Management ----------

    def list_mirrors(self, user=None):
        items = []
        seen_hosts = set()
        # Custom mirrors come first so user-added high-speed mirrors are prioritized!
        with self.store.lock:
            rows = self.store.db.execute('SELECT * FROM docker_mirrors ORDER BY created ASC').fetchall()
        for r in rows:
            d = dict(r)
            seen_hosts.add(d['host'])
            can_manage = user is None or user['role'] in ('admin', 'initial_admin') or d['owner'] == user['id']
            items.append({
                'id': d['id'],
                'label': d['label'],
                'host': d['host'],
                'prefix_mode': d['prefix_mode'],
                'enabled': bool(d['enabled']),
                'builtin': False,
                'owner': d['owner'],
                'last_ok': None if d['last_ok'] is None else bool(d['last_ok']),
                'last_latency_ms': d['last_latency_ms'],
                'last_error': d['last_error'] or '',
                'can_manage': can_manage,
            })
        for m in DEFAULT_DOCKER_MIRRORS:
            if m['host'] in seen_hosts:
                continue
            h = self._builtin_health.get(m['id'], {})
            items.append({
                'id': m['id'],
                'label': m['label'],
                'host': m['host'],
                'prefix_mode': m['prefix_mode'],
                'enabled': m['id'] not in self._builtin_disabled,
                'builtin': True,
                'owner': 'system',
                'last_ok': h.get('ok'),
                'last_latency_ms': h.get('latency_ms'),
                'last_error': h.get('error', ''),
                'can_manage': False,
            })
        return items

    def add_mirror(self, user, raw_host, label='', prefix_mode='direct'):
        host = normalize_mirror_host(raw_host)
        if prefix_mode not in ('direct', 'docker.io'):
            raise ValueError('prefix_mode 仅支持 direct 或 docker.io')
        clean_label = str(label or '').strip()[:60] or host
        now = self.now_fn()
        with self.lock, self.store.lock, self.store.db:
            existing = self.store.db.execute('SELECT * FROM docker_mirrors WHERE host=?', (host,)).fetchone()
            if existing:
                d = dict(existing)
                self.store.db.execute(
                    'UPDATE docker_mirrors SET label=?, prefix_mode=?, enabled=1 WHERE id=?',
                    (clean_label, prefix_mode, d['id']),
                )
                mid = d['id']
            else:
                mid = 'custom:' + uuid.uuid4().hex[:10]
                self.store.db.execute(
                    'INSERT INTO docker_mirrors VALUES(?,?,?,?,?,?,?,NULL,NULL,\'\')',
                    (mid, clean_label, host, prefix_mode, 1, user['id'], now),
                )
        self.store.log(user['id'], 'docker_mirror_added', {'host': host, 'label': clean_label})
        return next(m for m in self.list_mirrors(user) if m['id'] == mid)

    def update_mirror(self, user, mirror_id, enabled=None):
        with self.lock:
            if mirror_id.startswith('builtin:'):
                if not any(m['id'] == mirror_id for m in DEFAULT_DOCKER_MIRRORS):
                    raise ValueError('镜像源不存在')
                if enabled is not None:
                    if enabled:
                        self._builtin_disabled.discard(mirror_id)
                    else:
                        self._builtin_disabled.add(mirror_id)
                return next(m for m in self.list_mirrors(user) if m['id'] == mirror_id)
            with self.store.lock, self.store.db:
                row = self.store.db.execute('SELECT * FROM docker_mirrors WHERE id=?', (mirror_id,)).fetchone()
                if not row:
                    raise ValueError('镜像源不存在')
                d = dict(row)
                if d['owner'] != user['id'] and user['role'] not in ('admin', 'initial_admin'):
                    raise ValueError('只能管理自己添加的镜像源')
                if enabled is not None:
                    self.store.db.execute('UPDATE docker_mirrors SET enabled=? WHERE id=?', (1 if enabled else 0, mirror_id))
            return next(m for m in self.list_mirrors(user) if m['id'] == mirror_id)

    def remove_mirror(self, user, mirror_id):
        if mirror_id.startswith('builtin:'):
            raise ValueError('内置镜像源不可删除，可选择停用')
        with self.lock, self.store.lock, self.store.db:
            row = self.store.db.execute('SELECT * FROM docker_mirrors WHERE id=?', (mirror_id,)).fetchone()
            if not row:
                raise ValueError('镜像源不存在')
            d = dict(row)
            if d['owner'] != user['id'] and user['role'] not in ('admin', 'initial_admin'):
                raise ValueError('只能删除自己添加的镜像源')
            self.store.db.execute('DELETE FROM docker_mirrors WHERE id=?', (mirror_id,))
        self.store.log(user['id'], 'docker_mirror_removed', {'host': d['host']})
        return {'ok': True, 'removed': mirror_id}

    # ---------- HTTP & OCI Registry Helpers ----------

    def _build_opener(self, proxy_url=None):
        handlers = [
            SafeRedirectHandler(allow_unsafe=self.allow_unsafe_endpoints),
            build_proxy_handler(proxy_url),
        ]
        return urllib.request.build_opener(*handlers)

    def _oci_scheme(self, host):
        if self.allow_unsafe_endpoints and (host.startswith('127.0.0.1') or host.startswith('localhost')):
            return 'http'
        return 'https'

    def _oci_request(self, url, proxy_url=None, method='GET', headers=None, timeout=15):
        req_headers = {'User-Agent': USER_AGENT}
        if headers:
            req_headers.update(headers)
        opener = self._build_opener(proxy_url)
        req = urllib.request.Request(url, headers=req_headers, method=method)
        return opener.open(req, timeout=timeout)

    def _oci_fetch_token(self, www_auth, repo, proxy_url=None):
        realm = REALM_RE.search(www_auth or '')
        if not realm:
            return '', 300
        tok_url = realm.group(1)
        svc = SERVICE_RE.search(www_auth)
        scope = SCOPE_RE.search(www_auth)
        params = []
        if svc:
            params.append('service=' + urllib.parse.quote(svc.group(1), safe=''))
        if scope:
            params.append('scope=' + urllib.parse.quote(scope.group(1), safe='/:'))
        else:
            params.append('scope=' + urllib.parse.quote(f'repository:{repo}:pull', safe='/:'))
        if params:
            tok_url += ('&' if '?' in tok_url else '?') + '&'.join(params)
        with self._oci_request(tok_url, proxy_url=proxy_url, method='GET', timeout=12) as resp:
            data = json.loads(resp.read(2 * 1024 * 1024).decode('utf-8'))
            tok = data.get('token') or data.get('access_token') or ''
            try:
                exp = int(data.get('expires_in') or 300)
            except (TypeError, ValueError):
                exp = 300
            return tok, max(60, exp)

    def _oci_get_json(self, url, repo, proxy_url=None, accept=None, timeout=15):
        """Fetch an OCI Registry v2 JSON endpoint with Bearer auth & redirect-origin handling."""
        headers = {'Accept': accept} if accept else {}
        token_state = OciTokenState(repo=repo)
        final_url = url
        try:
            with self._oci_request(url, proxy_url=proxy_url, method='GET', headers=headers, timeout=timeout) as r:
                raw = r.read(8 * 1024 * 1024)
                final_url = r.geturl() or url
        except urllib.error.HTTPError as e:
            code = e.code
            www = e.headers.get('WWW-Authenticate') or ''
            final_url = e.geturl() or url
            try:
                e.close()
            except Exception:
                pass
            if code != 401 or not www:
                raise
            token, expires_in = self._oci_fetch_token(www, repo, proxy_url=proxy_url)
            if not token:
                raise ValueError('镜像源鉴权失败（未返回 Token）')
            token_state = OciTokenState(token=token, www_auth=www, repo=repo, expires_in=expires_in)
            headers['Authorization'] = 'Bearer ' + token
            # Retry against final_url (post-redirect origin that issued the 401 challenge)
            with self._oci_request(final_url, proxy_url=proxy_url, method='GET', headers=headers, timeout=timeout) as r2:
                raw = r2.read(8 * 1024 * 1024)
                final_url = r2.geturl() or final_url
        try:
            data = json.loads(raw.decode('utf-8'))
        except Exception:
            raise ValueError('镜像源返回非 JSON 内容（可能为拦截页）')
        eff_host = urllib.parse.urlsplit(final_url).netloc or urllib.parse.urlsplit(url).netloc
        return data, token_state, eff_host

    def _oci_get_manifest(self, host, repo, reference, proxy_url=None):
        """Fetch and validate an OCI/Docker v2 manifest JSON (rejects HTML landing pages)."""
        scheme = self._oci_scheme(host)
        url = f'{scheme}://{host}/v2/{repo}/manifests/{reference}'
        manifest, token_state, eff_host = self._oci_get_json(url, repo, proxy_url=proxy_url, accept=OCI_ACCEPT, timeout=15)
        if not isinstance(manifest, dict) or ('manifests' not in manifest and 'layers' not in manifest):
            raise ValueError('镜像源未返回有效的 OCI Manifest')

        # Resolve multi-arch manifest list / OCI index for host platform
        if 'manifests' in manifest and 'layers' not in manifest:
            target_arch = _host_oci_arch()
            chosen = None
            for m in manifest.get('manifests') or []:
                plat = m.get('platform') or {}
                if plat.get('os') == 'linux' and plat.get('architecture') == target_arch:
                    chosen = m
                    break
            if not chosen:
                for m in manifest.get('manifests') or []:
                    plat = m.get('platform') or {}
                    if plat.get('os') == 'linux' and plat.get('architecture') != 'unknown':
                        chosen = m
                        break
            if not chosen or not chosen.get('digest'):
                raise ValueError(f'镜像清单中未找到适配 linux/{target_arch} 的架构')
            eff_scheme = self._oci_scheme(eff_host)
            sub_url = f"{eff_scheme}://{eff_host}/v2/{repo}/manifests/{chosen['digest']}"
            sub_headers = {'Accept': OCI_ACCEPT}
            tok, _ = token_state.get()
            if tok:
                sub_headers['Authorization'] = 'Bearer ' + tok
            with self._oci_request(sub_url, proxy_url=proxy_url, method='GET', headers=sub_headers, timeout=15) as r3:
                manifest = json.loads(r3.read(8 * 1024 * 1024).decode('utf-8'))
            if not isinstance(manifest, dict) or 'layers' not in manifest:
                raise ValueError('子架构 Manifest 缺少 layers 字段')

        return manifest, token_state, eff_host

    def check_mirrors(self, user=None, image='vllm/vllm-openai:latest', proxy_ids=None, extra_proxies=None):
        """Probe all enabled mirrors in parallel against a real vLLM OCI manifest."""
        parsed = parse_image_ref(image)
        mirrors = self.list_mirrors(user)
        runtime_proxies = self.proxy_manager.resolve_runtime_proxies(
            user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_extra=False,
            include_env=not self.allow_unsafe_endpoints,
        )
        proxy_url = runtime_proxies[0]['url'] if runtime_proxies else None
        results = [None] * len(mirrors)

        def probe_one(idx, m):
            t0 = time.monotonic()
            host, repo = mirror_oci_repo(parsed, m)
            ok = False
            err = ''
            layers = 0
            total_size = 0
            try:
                manifest, _, _ = self._oci_get_manifest(host, repo, parsed['reference'], proxy_url=proxy_url)
                layer_list = manifest.get('layers') or []
                layers = len(layer_list)
                total_size = sum(int(x.get('size') or 0) for x in layer_list)
                ok = layers > 0
            except Exception as e:
                err = str(e)[:180]
            latency = int((time.monotonic() - t0) * 1000)
            results[idx] = {
                'id': m['id'],
                'label': m['label'],
                'host': m['host'],
                'ok': ok,
                'latency_ms': latency,
                'layers': layers,
                'compressed_bytes': total_size,
                'error': err,
            }
            if m['builtin']:
                self._builtin_health[m['id']] = {'ok': ok, 'latency_ms': latency, 'error': err}
            else:
                with self.store.lock, self.store.db:
                    self.store.db.execute(
                        'UPDATE docker_mirrors SET last_ok=?, last_latency_ms=?, last_error=? WHERE id=?',
                        (1 if ok else 0, latency, err, m['id']),
                    )

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(mirrors)))) as ex:
            list(ex.map(lambda pair: probe_one(*pair), enumerate(mirrors)))
        return {'image': parsed['canonical_ref'], 'probes': results, 'mirrors': self.list_mirrors(user)}

    @staticmethod
    def _vllm_tag_sort_key(tag):
        if tag == 'latest':
            return (0, (0,), '')
        if tag == 'nightly':
            return (1, (0,), '')
        m = re.fullmatch(r'v(\d+)\.(\d+)(?:\.(\d+))?(.*)', tag)
        if m:
            nums = (-int(m.group(1)), -int(m.group(2)), -int(m.group(3) or 0))
            suffix = m.group(4) or ''
            # Plain release tags (e.g. v0.33.0) sort ahead of suffixed builds (e.g. v0.33.0-cu124)
            return (2, nums, (0 if not suffix else 1, suffix))
        return (3, (0,), tag)

    def list_vllm_tags(self, user=None, proxy_ids=None, extra_proxies=None):
        """Return curated vLLM presets plus live recent tags from Docker Hub or OCI mirrors."""
        runtime_proxies = self.proxy_manager.resolve_runtime_proxies(
            user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_extra=False,
            include_env=not self.allow_unsafe_endpoints,
        )
        proxy_url = runtime_proxies[0]['url'] if runtime_proxies else None
        tags = []
        error = ''
        source = ''
        try:
            url = 'https://hub.docker.com/v2/repositories/vllm/vllm-openai/tags/?page_size=24&ordering=last_updated'
            with self._oci_request(url, proxy_url=proxy_url, method='GET', timeout=8) as resp:
                data = json.loads(resp.read(2 * 1024 * 1024).decode('utf-8'))
            for entry in data.get('results') or []:
                name = str(entry.get('name') or '').strip()
                if not name:
                    continue
                tags.append({
                    'tag': name,
                    'ref': f'vllm/vllm-openai:{name}',
                    'full_size': int(entry.get('full_size') or 0),
                    'last_updated': str(entry.get('last_updated') or ''),
                })
            if tags:
                source = 'hub.docker.com'
        except Exception as e:
            error = str(e)[:180]

        # Fallback: standard OCI Registry v2 `/v2/vllm/vllm-openai/tags/list` across enabled mirrors
        if not tags:
            parsed = parse_image_ref('vllm/vllm-openai:latest')
            for m in [x for x in self.list_mirrors(user) if x['enabled']][:5]:
                host, repo = mirror_oci_repo(parsed, m)
                scheme = self._oci_scheme(host)
                try:
                    data, _, eff_host = self._oci_get_json(
                        f'{scheme}://{host}/v2/{repo}/tags/list', repo, proxy_url=proxy_url, timeout=10,
                    )
                    raw_tags = [str(t).strip() for t in (data.get('tags') or []) if str(t).strip()]
                    if raw_tags:
                        raw_tags.sort(key=self._vllm_tag_sort_key)
                        tags = [{
                            'tag': name,
                            'ref': f'vllm/vllm-openai:{name}',
                            'full_size': 0,
                            'last_updated': '',
                        } for name in raw_tags[:32]]
                        source = eff_host
                        error = ''
                        break
                except Exception as e:
                    error = str(e)[:180]
                    continue

        return {'presets': VLLM_PRESETS, 'tags': tags, 'source': source, 'error': error}

    # ---------- Pull Jobs CRUD ----------

    def _format_job(self, row):
        jid = row['id']
        rt = self._runtime.get(jid)
        downloaded = int(row['downloaded_bytes'])
        total = int(row['total_bytes'])
        speed_bps = 0.0
        proxy_stats = []
        log_tail = row['log_tail']
        if rt:
            with rt['lock']:
                downloaded = rt['downloaded_bytes']
                speed_bps = self._compute_speed(rt)
                log_tail = '\n'.join(rt['logs'])
            if rt.get('proxy_pool'):
                proxy_stats = rt['proxy_pool'].snapshot()
        remaining = max(0, total - downloaded)
        eta = int(remaining / speed_bps) if (speed_bps > 1 and row['status'] == 'pulling') else None
        progress = (100.0 * downloaded / total) if total > 0 else (100.0 if row['status'] == 'completed' else 0.0)
        try:
            tried = json.loads(row['tried_mirrors_json'])
        except ValueError:
            tried = []
        return {
            'id': jid,
            'owner': row['owner'],
            'image': row['image'],
            'canonical_ref': row['canonical_ref'],
            'mode': row['mode'],
            'status': row['status'],
            'active_mirror': row['active_mirror'],
            'tried_mirrors': tried,
            'layers_total': int(row['layers_total']),
            'layers_done': int(row['layers_done']),
            'total_bytes': total,
            'downloaded_bytes': min(downloaded, total) if total > 0 else downloaded,
            'progress': round(min(100.0, max(0.0, progress)), 2),
            'speed_bps': round(speed_bps, 1),
            'eta_seconds': eta,
            'threads': int(row['threads']),
            'proxy_stats': proxy_stats,
            'log_tail': log_tail,
            'error': row['error'],
            'created': row['created'],
            'started': row['started'],
            'updated': row['updated'],
            'finished': row['finished'],
        }

    def _compute_speed(self, rt):
        now = time.monotonic()
        samples = rt['speed_samples']
        while samples and now - samples[0][0] > 5.0:
            samples.popleft()
        if len(samples) < 2:
            return 0.0
        dt = samples[-1][0] - samples[0][0]
        return max(0.0, (samples[-1][1] - samples[0][1]) / dt) if dt > 0.05 else 0.0

    def active_pull_refs(self):
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT canonical_ref FROM docker_pulls WHERE status IN ('queued','pulling','loading')"
            ).fetchall()
        return [r['canonical_ref'] for r in rows]

    def list_state(self, user):
        with self.store.lock:
            rows = self.store.db.execute('SELECT * FROM docker_pulls ORDER BY created DESC LIMIT 50').fetchall()
        pulls = []
        for r in rows:
            d = dict(r)
            item = self._format_job(d)
            item['can_control'] = user['role'] in ('admin', 'initial_admin') or d['owner'] == user['id']
            pulls.append(item)
        return {
            'pulls': pulls,
            'mirrors': self.list_mirrors(user),
            'presets': VLLM_PRESETS,
            'proxies': self.proxy_manager.list_proxies(user),
        }

    def get_pull(self, user, job_id):
        with self.store.lock:
            r = self.store.db.execute('SELECT * FROM docker_pulls WHERE id=?', (job_id,)).fetchone()
        if not r:
            raise ValueError('镜像拉取任务不存在')
        d = dict(r)
        item = self._format_job(d)
        item['can_control'] = user['role'] in ('admin', 'initial_admin') or d['owner'] == user['id']
        return item

    def _save_fields(self, jid, **fields):
        fields['updated'] = self.now_fn()
        cols = ', '.join(f'{k}=?' for k in fields)
        vals = list(fields.values()) + [jid]
        with self.store.lock, self.store.db:
            self.store.db.execute(f'UPDATE docker_pulls SET {cols} WHERE id=?', vals)

    def start_pull(self, user, body):
        parsed = parse_image_ref(str(body.get('image') or ''))
        mode = str(body.get('mode') or 'auto').strip().lower()
        if mode not in ('auto', 'oci_proxy', 'docker_pull'):
            raise ValueError('拉取模式须为 auto、oci_proxy 或 docker_pull')
        try:
            threads = max(1, min(MAX_THREADS, int(body.get('threads', DEFAULT_THREADS))))
        except (TypeError, ValueError):
            raise ValueError('并发线程数必须为整数')

        proxy_ids = body.get('proxy_ids') if isinstance(body.get('proxy_ids'), list) else None
        extra_proxies = body.get('extra_proxies')
        save_proxies = bool(body.get('save_proxies', True))
        runtime_proxies = self.proxy_manager.resolve_runtime_proxies(
            user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_extra=save_proxies,
            include_env=not self.allow_unsafe_endpoints,
        )

        mirror_ids = body.get('mirror_ids') if isinstance(body.get('mirror_ids'), list) else None
        all_mirrors = self.list_mirrors(user)
        if mirror_ids:
            chosen_mirrors = [m for m in all_mirrors if m['id'] in mirror_ids]
        else:
            chosen_mirrors = [m for m in all_mirrors if m['enabled']]
        if not chosen_mirrors:
            raise ValueError('请至少启用一个镜像源')

        effective_mode = mode
        if mode == 'auto':
            active_proxy_count = len([p for p in runtime_proxies if p.get('url')])
            effective_mode = 'oci_proxy' if (active_proxy_count >= 2 or extra_proxies) else 'docker_pull'

        with self.lock:
            with self.store.lock:
                conflict = self.store.db.execute(
                    "SELECT id FROM docker_pulls WHERE canonical_ref=? AND status IN ('queued','pulling','loading')",
                    (parsed['canonical_ref'],),
                ).fetchone()
            if conflict:
                raise ValueError(f"镜像 {parsed['canonical_ref']} 已有正在进行的拉取任务")

            jid = uuid.uuid4().hex
            now = self.now_fn()
            with self.store.lock, self.store.db:
                self.store.db.execute(
                    '''INSERT INTO docker_pulls VALUES(
                        ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                    )''',
                    (
                        jid, user['id'], str(body.get('image') or '').strip(), parsed['canonical_ref'],
                        effective_mode, 'queued', '', '[]', 0, 0, 0, 0, threads, '', '', now, None, now, None,
                    ),
                )
            self._job_proxies[jid] = runtime_proxies
            rt = {
                'cancel': threading.Event(),
                'lock': threading.Lock(),
                'downloaded_bytes': 0,
                'speed_samples': deque(),
                'logs': deque(maxlen=40),
                'last_persist': 0.0,
                'proc': None,
                'proxy_pool': MultiProxyPool(runtime_proxies, per_proxy_cap=8),
                'thread': None,
            }
            t = threading.Thread(
                target=self._run_pull,
                args=(jid, rt, parsed, chosen_mirrors, effective_mode, threads),
                daemon=True,
                name=f'docker-pull-{jid[:8]}',
            )
            rt['thread'] = t
            self._runtime[jid] = rt
            self.store.log(user['id'], 'docker_pull_started', {
                'id': jid, 'image': parsed['canonical_ref'], 'mode': effective_mode,
                'mirrors': [m['host'] for m in chosen_mirrors],
                'proxies': [p['redacted_url'] for p in runtime_proxies],
            })
            t.start()
            return self.get_pull(user, jid)

    def _staging_root_for(self, jid):
        return (self.staging_dir or (pathlib.Path('/tmp') / 'gpu-manager-docker-staging')) / jid

    def control_pull(self, user, job_id, action, body=None):
        body = body or {}
        if action not in ('cancel', 'retry', 'remove'):
            raise ValueError('无效的操作')
        with self.lock:
            with self.store.lock:
                r = self.store.db.execute('SELECT * FROM docker_pulls WHERE id=?', (job_id,)).fetchone()
            if not r:
                raise ValueError('镜像拉取任务不存在')
            d = dict(r)
            if d['owner'] != user['id'] and user['role'] not in ('admin', 'initial_admin'):
                raise ValueError('只能管理自己发起的拉取任务')

            if action == 'cancel':
                if d['status'] not in ('queued', 'pulling', 'loading'):
                    raise ValueError('仅进行中的任务可以取消')
                rt = self._runtime.get(job_id)
                if rt:
                    rt['cancel'].set()
                    proc = rt.get('proc')
                    if proc and proc.poll() is None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                else:
                    self._save_fields(job_id, status='cancelled', error='已取消拉取', finished=self.now_fn())
                self.store.log(user['id'], 'docker_pull_cancelled', {'id': job_id, 'image': d['canonical_ref']})
                return self.get_pull(user, job_id)

            if action == 'retry':
                if d['status'] not in ('failed', 'cancelled'):
                    raise ValueError('仅失败或已取消的任务可以重试')
                if job_id in self._runtime:
                    raise ValueError('该任务仍在运行中')
                parsed = parse_image_ref(d['image'] or d['canonical_ref'])
                with self.store.lock:
                    conflict = self.store.db.execute(
                        "SELECT id FROM docker_pulls WHERE canonical_ref=? AND id!=? AND status IN ('queued','pulling','loading')",
                        (parsed['canonical_ref'], job_id),
                    ).fetchone()
                if conflict:
                    raise ValueError(f"镜像 {parsed['canonical_ref']} 已有其他正在进行的拉取任务")

                proxy_ids = body.get('proxy_ids') if isinstance(body.get('proxy_ids'), list) else None
                extra_proxies = body.get('extra_proxies')
                save_proxies = bool(body.get('save_proxies', True))
                runtime_proxies = self.proxy_manager.resolve_runtime_proxies(
                    user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_extra=save_proxies,
                    include_env=not self.allow_unsafe_endpoints,
                )
                mirror_ids = body.get('mirror_ids') if isinstance(body.get('mirror_ids'), list) else None
                all_mirrors = self.list_mirrors(user)
                chosen_mirrors = [m for m in all_mirrors if m['id'] in mirror_ids] if mirror_ids else [m for m in all_mirrors if m['enabled']]
                if not chosen_mirrors:
                    raise ValueError('请至少启用一个镜像源')

                threads = int(d['threads'] or DEFAULT_THREADS)
                if 'threads' in body and body['threads'] is not None:
                    threads = max(1, min(MAX_THREADS, int(body['threads'])))
                effective_mode = str(body.get('mode') or d['mode'] or 'oci_proxy').strip().lower()
                if effective_mode == 'auto':
                    active_proxy_count = len([p for p in runtime_proxies if p.get('url')])
                    effective_mode = 'oci_proxy' if (active_proxy_count >= 2 or extra_proxies) else 'docker_pull'
                if effective_mode not in ('oci_proxy', 'docker_pull'):
                    effective_mode = d['mode'] if d['mode'] in ('oci_proxy', 'docker_pull') else 'oci_proxy'

                self._save_fields(
                    job_id,
                    status='queued',
                    mode=effective_mode,
                    threads=threads,
                    error='',
                    finished=None,
                )
                self._job_proxies[job_id] = runtime_proxies
                rt = {
                    'cancel': threading.Event(),
                    'lock': threading.Lock(),
                    'downloaded_bytes': 0,
                    'speed_samples': deque(),
                    'logs': deque(maxlen=60),
                    'last_persist': 0.0,
                    'proc': None,
                    'proxy_pool': MultiProxyPool(runtime_proxies, per_proxy_cap=8),
                    'thread': None,
                }
                self._log(rt, '--- 重试镜像拉取（将自动校验并跳过已完成层与分片） ---')
                t = threading.Thread(
                    target=self._run_pull,
                    args=(job_id, rt, parsed, chosen_mirrors, effective_mode, threads),
                    daemon=True,
                    name=f'docker-pull-{job_id[:8]}',
                )
                rt['thread'] = t
                self._runtime[job_id] = rt
                self.store.log(user['id'], 'docker_pull_retried', {
                    'id': job_id, 'image': parsed['canonical_ref'], 'mode': effective_mode,
                    'proxies': [p['redacted_url'] for p in runtime_proxies],
                })
                t.start()
                return self.get_pull(user, job_id)

            if action == 'remove':
                if d['status'] in ('queued', 'pulling', 'loading'):
                    raise ValueError('请先取消进行中的拉取任务后再移除记录')
                shutil.rmtree(self._staging_root_for(job_id), ignore_errors=True)
                with self.store.lock, self.store.db:
                    self.store.db.execute('DELETE FROM docker_pulls WHERE id=?', (job_id,))
                return {'ok': True, 'removed': job_id}

    def shutdown(self):
        self._shutdown.set()
        with self.lock:
            items = list(self._runtime.values())
        for rt in items:
            rt['cancel'].set()
            proc = rt.get('proc')
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        for rt in items:
            t = rt.get('thread')
            if t:
                t.join(timeout=4)

    # ---------- Execution Engines ----------

    def _log(self, rt, line):
        with rt['lock']:
            rt['logs'].append(str(line)[:300])

    def _record_bytes(self, jid, rt, delta, count_speed=True):
        now = time.monotonic()
        with rt['lock']:
            rt['downloaded_bytes'] += delta
            if count_speed:
                rt['speed_samples'].append((now, rt['downloaded_bytes']))
                while rt['speed_samples'] and now - rt['speed_samples'][0][0] > 5.0:
                    rt['speed_samples'].popleft()
            else:
                rt['speed_samples'].clear()
                rt['speed_samples'].append((now, rt['downloaded_bytes']))
            should_persist = (now - rt['last_persist']) >= 1.0
            if should_persist:
                rt['last_persist'] = now
                cur = rt['downloaded_bytes']
                tail = '\n'.join(rt['logs'])
        if should_persist:
            self._save_fields(jid, downloaded_bytes=cur, log_tail=tail)

    def _check_cancel(self, rt):
        if rt['cancel'].is_set() or self._shutdown.is_set():
            raise PullCancelled()

    def _run_pull(self, jid, rt, parsed, mirrors, mode, threads):
        try:
            self._save_fields(jid, status='pulling', started=self.now_fn(), error='')
            if mode == 'oci_proxy':
                self._pull_via_oci_proxy(jid, rt, parsed, mirrors, threads)
            else:
                self._pull_via_docker_cli(jid, rt, parsed, mirrors)

            with rt['lock']:
                tail = '\n'.join(rt['logs'])
                final_bytes = rt['downloaded_bytes']
            self._save_fields(
                jid, status='completed', downloaded_bytes=final_bytes,
                log_tail=tail, error='', finished=self.now_fn(),
            )
            self.store.log('docker', 'docker_pull_completed', {'id': jid, 'image': parsed['canonical_ref'], 'mode': mode})
            if self.on_complete:
                try:
                    self.on_complete()
                except Exception:
                    pass
        except PullCancelled:
            with rt['lock']:
                tail = '\n'.join(rt['logs'])
            self._save_fields(jid, status='cancelled', log_tail=tail, error='已取消拉取', finished=self.now_fn())
        except Exception as e:
            with rt['lock']:
                tail = '\n'.join(rt['logs'])
            self._save_fields(jid, status='failed', log_tail=tail, error=str(e)[:600], finished=self.now_fn())
            self.store.log('docker', 'docker_pull_failed', {'id': jid, 'image': parsed['canonical_ref'], 'error': str(e)[:400]})
        finally:
            with self.lock:
                self._runtime.pop(jid, None)
                self._job_proxies.pop(jid, None)

    def _pull_via_docker_cli(self, jid, rt, parsed, mirrors):
        tried = []
        # If image specifies a non-DockerHub registry, pull directly once.
        plan_mirrors = ([{'id': 'direct', 'label': parsed['registry'], 'host': parsed['registry'], 'prefix_mode': 'official'}]
                        if parsed['registry'] else mirrors)

        last_err = ''
        for mirror in plan_mirrors:
            self._check_cancel(rt)
            ref = mirror_pull_ref(parsed, mirror)
            self._log(rt, f"尝试镜像源 {mirror['label']}：{ref}")
            self._save_fields(jid, active_mirror=mirror['host'], tried_mirrors_json=json.dumps(tried, ensure_ascii=False))

            proc = subprocess.Popen(
                [self.docker_cmd, 'pull', ref],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors='replace',
            )
            rt['proc'] = proc
            err_lines = []
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    self._check_cancel(rt)
                    line = raw_line.strip()
                    if line:
                        self._log(rt, line)
                        err_lines.append(line)
                rc = proc.wait()
            except PullCancelled:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                raise
            finally:
                rt['proc'] = None

            if rc == 0:
                if ref != parsed['canonical_ref']:
                    self._log(rt, f"恢复标准标签：{ref} → {parsed['canonical_ref']}")
                    tag_res = subprocess.run([self.docker_cmd, 'tag', ref, parsed['canonical_ref']], capture_output=True, text=True, timeout=30)
                    if tag_res.returncode != 0:
                        raise RuntimeError(f"docker tag 失败：{tag_res.stderr[:300]}")
                    subprocess.run([self.docker_cmd, 'rmi', ref], capture_output=True, text=True, timeout=30)
                tried.append({'host': mirror['host'], 'label': mirror['label'], 'ok': True, 'error': ''})
                self._save_fields(jid, tried_mirrors_json=json.dumps(tried, ensure_ascii=False), layers_done=1, layers_total=1)
                return

            last_err = (err_lines[-1] if err_lines else f'exit code {rc}')[:240]
            tried.append({'host': mirror['host'], 'label': mirror['label'], 'ok': False, 'error': last_err})
            self._log(rt, f"镜像源 {mirror['host']} 失败：{last_err}，自动切换下一备用源…")
            self._save_fields(jid, tried_mirrors_json=json.dumps(tried, ensure_ascii=False))

        raise RuntimeError(f'所有镜像源均拉取失败，最后错误：{last_err}')

    def _refresh_oci_token_via_pool(self, rt, www_auth, repo):
        proxy_pool = rt['proxy_pool']
        failed = set()
        last_err = None
        for _ in range(max(2, proxy_pool.count())):
            p_entry = proxy_pool.acquire(exclude_ids=failed)
            err = None
            try:
                tok, exp = self._oci_fetch_token(www_auth, repo, proxy_url=p_entry['url'])
                if tok:
                    return tok, exp
                err = 'empty token'
                failed.add(p_entry['id'])
            except Exception as e:
                err = str(e)[:120]
                last_err = e
                failed.add(p_entry['id'])
            finally:
                proxy_pool.release(p_entry['id'], error=err)
        if last_err:
            raise last_err
        return '', 300

    def _select_oci_mirror(self, jid, rt, parsed, plan_mirrors, tried, start_idx=0):
        proxy_pool = rt['proxy_pool']
        for idx in range(start_idx, len(plan_mirrors)):
            mirror = plan_mirrors[idx]
            self._check_cancel(rt)
            host, repo = mirror_oci_repo(parsed, mirror)
            self._log(rt, f"探测镜像源 {mirror['label']} ({host}) Manifest…")
            self._save_fields(jid, active_mirror=host, tried_mirrors_json=json.dumps(tried, ensure_ascii=False))
            p_entry = proxy_pool.acquire()
            err = None
            try:
                manifest, token_state, eff_host = self._oci_get_manifest(host, repo, parsed['reference'], proxy_url=p_entry['url'])
                tried.append({'host': host, 'label': mirror['label'], 'ok': True, 'error': ''})
                self._save_fields(jid, active_mirror=eff_host or host, tried_mirrors_json=json.dumps(tried, ensure_ascii=False))
                return idx, mirror, (eff_host or host), repo, manifest, token_state
            except Exception as e:
                err = str(e)[:200]
                tried.append({'host': host, 'label': mirror['label'], 'ok': False, 'error': err})
                self._log(rt, f"镜像源 {host} 不可用：{err}")
            finally:
                proxy_pool.release(p_entry['id'], error=err)
        self._save_fields(jid, tried_mirrors_json=json.dumps(tried, ensure_ascii=False))
        return None

    def _pull_via_oci_proxy(self, jid, rt, parsed, mirrors, threads):
        tried = []
        plan_mirrors = ([{'id': 'direct', 'label': parsed['registry'], 'host': parsed['registry'], 'prefix_mode': 'official'}]
                        if parsed['registry'] else mirrors)

        picked = self._select_oci_mirror(jid, rt, parsed, plan_mirrors, tried, start_idx=0)
        if picked is None:
            raise RuntimeError('未能从任何镜像源获取有效 OCI Manifest')
        mirror_idx, selected_mirror, selected_host, selected_repo, manifest, token_state = picked

        config_desc = manifest.get('config') or {}
        layers = manifest.get('layers') or []
        if not config_desc.get('digest') or not layers:
            raise RuntimeError('Manifest 缺少 config 或 layers')

        total_bytes = int(config_desc.get('size') or 0) + sum(int(l.get('size') or 0) for l in layers)
        staging_root = self._staging_root_for(jid)
        staging_root.mkdir(parents=True, exist_ok=True)

        # Check disk free space (subtract already staged bytes for clean retry checks)
        staged_bytes = sum(p.stat().st_size for p in staging_root.iterdir() if p.is_file())
        need_bytes = max(0, total_bytes - staged_bytes)
        usage = self.disk_usage_fn(_nearest_existing_dir(staging_root))
        if int(usage.free) < int(need_bytes * 1.1):
            raise RuntimeError(f'临时空间不足：还需约 {need_bytes} B，可用 {usage.free} B')

        self._save_fields(
            jid,
            active_mirror=selected_host,
            layers_total=len(layers),
            layers_done=0,
            total_bytes=total_bytes,
        )
        scheme = self._oci_scheme(selected_host)
        self._log(rt, f"已命中 {selected_mirror['label']}：{len(layers)} 层，压缩体积 {total_bytes / 1024 / 1024:.1f} MiB，启动 {threads} 线程多代理并发拉取（令牌自动续期 + 断点续传）")

        def download_with_mirror_failover(digest, size, dst_path, blob_threads):
            nonlocal mirror_idx, selected_mirror, selected_host, selected_repo, token_state, scheme
            # Resume: skip if already downloaded and SHA-256 verified in staging_root
            expected_sha = digest.split(':', 1)[1].lower() if digest.startswith('sha256:') else ''
            if dst_path.is_file():
                try:
                    self._verify_blob_sha256(dst_path, expected_sha, size)
                    self._record_bytes(jid, rt, dst_path.stat().st_size, count_speed=False)
                    return True
                except Exception:
                    try:
                        dst_path.unlink()
                    except OSError:
                        pass

            while True:
                try:
                    self._download_oci_blob(
                        jid, rt, scheme, selected_host, selected_repo, digest,
                        size, dst_path, token_state, threads=blob_threads,
                    )
                    return False
                except PullCancelled:
                    raise
                except Exception as first_err:
                    # Try seamlessly switching to the next mirror while keeping partial chunks intact
                    next_picked = self._select_oci_mirror(jid, rt, parsed, plan_mirrors, tried, start_idx=mirror_idx + 1)
                    if next_picked is None:
                        raise first_err
                    mirror_idx, selected_mirror, selected_host, selected_repo, _, token_state = next_picked
                    scheme = self._oci_scheme(selected_host)
                    self._log(rt, f"原镜像源拉取异常（{str(first_err)[:100]}），已自动切换备用源 {selected_mirror['label']} ({selected_host}) 续传…")

        # 1. Download config JSON blob (skips automatically if already valid on retry)
        cfg_digest = config_desc['digest']
        cfg_path = staging_root / (cfg_digest.split(':', 1)[-1] + '.json')
        download_with_mirror_failover(cfg_digest, int(config_desc.get('size') or 0), cfg_path, blob_threads=1)

        # 2. Download all layer blobs with multi-proxy parallel striping + auto token refresh + chunk/layer resume
        layer_paths = []
        layers_done = 0
        for idx, layer in enumerate(layers):
            self._check_cancel(rt)
            digest = layer['digest']
            size = int(layer.get('size') or 0)
            media_type = str(layer.get('mediaType') or '')
            l_path = staging_root / f'layer_{idx:03d}_{digest.split(":", 1)[-1][:16]}.blob'
            skipped = download_with_mirror_failover(digest, size, l_path, blob_threads=threads)
            if skipped:
                self._log(rt, f"层 {idx + 1}/{len(layers)} ({size / 1024 / 1024:.1f} MiB) 已校验跳过（断点续传）")
            else:
                self._log(rt, f"层 {idx + 1}/{len(layers)} ({size / 1024 / 1024:.1f} MiB) 拉取并校验完成")
            layer_paths.append((digest, media_type, l_path))
            layers_done += 1
            self._save_fields(jid, layers_done=layers_done)

        # 3. Stream standard Docker save tar archive directly into `docker load` stdin (zero duplicate tar file!)
        self._check_cancel(rt)
        self._save_fields(jid, status='loading')
        self._log(rt, f"所有层 SHA-256 校验通过，正在流式导入 Docker：{parsed['canonical_ref']}…")
        self._stream_docker_load(rt, parsed['canonical_ref'], cfg_path, layer_paths)
        self._log(rt, f"镜像导入完成：{parsed['canonical_ref']}")
        # Clean staging only after successful import (failures/cancellations keep verified layers & chunks for retry!)
        shutil.rmtree(staging_root, ignore_errors=True)

    def _download_oci_blob(self, jid, rt, scheme, host, repo, digest, expected_size, dst_path, token_state, threads):
        url = f'{scheme}://{host}/v2/{repo}/blobs/{digest}'
        expected_sha = digest.split(':', 1)[1].lower() if digest.startswith('sha256:') else ''
        proxy_pool = rt['proxy_pool']
        part_path = dst_path.with_name(dst_path.name + '.part')
        meta_path = dst_path.with_name(dst_path.name + '.part.meta.json')

        def refresh_fn(www_auth, r_name):
            return self._refresh_oci_token_via_pool(rt, www_auth, r_name)

        def get_auth_headers():
            if isinstance(token_state, OciTokenState):
                tok, gen = token_state.get(refresh_fn=refresh_fn)
                return ({'Authorization': 'Bearer ' + tok} if tok else {}), gen
            tok = str(token_state or '')
            return ({'Authorization': 'Bearer ' + tok} if tok else {}), 0

        def handle_401(stale_gen, www_hdr):
            if not isinstance(token_state, OciTokenState):
                return False
            new_tok, _, did_fetch = token_state.refresh_on_401(stale_gen, www_hdr, refresh_fn)
            if new_tok and did_fetch:
                self._log(rt, f'OCI 镜像源鉴权令牌已过期，已自动刷新令牌（第 {token_state.refreshes} 次）并继续拉取…')
            return bool(new_tok)

        # Check if segmented Range download makes sense for this layer
        use_segmented = expected_size >= self.segment_threshold and threads > 1

        if use_segmented:
            chunk_size = max(self.chunk_size, (expected_size + 511) // 512)
            chunks = []
            off = 0
            c_idx = 0
            while off < expected_size:
                end = min(off + chunk_size - 1, expected_size - 1)
                chunks.append((c_idx, off, end))
                off = end + 1
                c_idx += 1

            # Chunk-level resume if .part + .part.meta.json match this exact digest & size
            done_chunks = set()
            if part_path.is_file() and meta_path.is_file() and part_path.stat().st_size == expected_size:
                try:
                    saved = json.loads(meta_path.read_text(encoding='utf-8'))
                    if (saved.get('digest') == digest
                            and saved.get('size') == expected_size
                            and saved.get('chunk_size') == chunk_size
                            and saved.get('total_chunks') == len(chunks)):
                        done_chunks = {int(i) for i in saved.get('done', []) if 0 <= int(i) < len(chunks)}
                except Exception:
                    done_chunks = set()

            if not done_chunks:
                with part_path.open('wb') as fh:
                    fh.truncate(expected_size)
            else:
                resumed_b = sum((chunks[i][2] - chunks[i][1] + 1) for i in done_chunks)
                if resumed_b > 0:
                    self._record_bytes(jid, rt, resumed_b, count_speed=False)

            meta_lock = threading.Lock()

            def save_meta():
                payload = json.dumps({
                    'digest': digest,
                    'size': expected_size,
                    'chunk_size': chunk_size,
                    'total_chunks': len(chunks),
                    'done': sorted(done_chunks),
                })
                tmp = meta_path.with_name(meta_path.name + '.tmp')
                tmp.write_text(payload, encoding='utf-8')
                os.replace(tmp, meta_path)

            with meta_lock:
                save_meta()

            pending_chunks = [c for c in chunks if c[0] not in done_chunks]
            range_failed = threading.Event()

            def fetch_chunk(bounds):
                cidx, start, end = bounds
                need = end - start + 1
                written = 0
                failed_proxies = set()
                auth_retries = 0
                attempt = 0
                while attempt < MAX_RETRIES:
                    self._check_cancel(rt)
                    if range_failed.is_set():
                        return
                    p_entry = proxy_pool.acquire(exclude_ids=failed_proxies)
                    t0 = time.monotonic()
                    delta = 0
                    err = None
                    penalize_proxy = True
                    auth_hdrs, tok_gen = get_auth_headers()
                    try:
                        hdrs = {**auth_hdrs, 'Range': f'bytes={start + written}-{end}'}
                        resp = self._oci_request(url, proxy_url=p_entry['url'], method='GET', headers=hdrs, timeout=30)
                        with resp:
                            if resp.status == 200:
                                range_failed.set()
                                return
                            if resp.status != 206:
                                raise IOError(f'HTTP {resp.status}')
                            with part_path.open('r+b') as fh:
                                fh.seek(start + written)
                                while written < need:
                                    self._check_cancel(rt)
                                    buf = resp.read(min(READ_BUFFER_SIZE, need - written))
                                    if not buf:
                                        break
                                    fh.write(buf)
                                    written += len(buf)
                                    delta += len(buf)
                                    proxy_pool.record_bytes(p_entry['id'], len(buf))
                                    self._record_bytes(jid, rt, len(buf))
                        if written == need:
                            with meta_lock:
                                done_chunks.add(cidx)
                                save_meta()
                            return
                        raise IOError(f'分片提前结束 {written}/{need}')
                    except PullCancelled:
                        raise
                    except urllib.error.HTTPError as e:
                        code = e.code
                        www = e.headers.get('WWW-Authenticate') or ''
                        try:
                            e.close()
                        except Exception:
                            pass
                        if code == 401 and auth_retries < 3 and handle_401(tok_gen, www):
                            auth_retries += 1
                            penalize_proxy = False
                            continue
                        err = f'HTTP {code}'
                        failed_proxies.add(p_entry['id'])
                        attempt += 1
                        if attempt >= MAX_RETRIES:
                            raise IOError(f'HTTP Error {code}: {e.reason}')
                    except Exception as e:
                        err = str(e)
                        failed_proxies.add(p_entry['id'])
                        attempt += 1
                        if attempt >= MAX_RETRIES:
                            raise
                    finally:
                        dt_s = time.monotonic() - t0
                        proxy_pool.release(p_entry['id'], duration_s=dt_s, error=(err if penalize_proxy else None))
                        if err is None and delta > 0 and dt_s > 0.02:
                            with proxy_pool.lock:
                                node = next((n for n in proxy_pool._nodes if n['id'] == p_entry['id']), None)
                                if node:
                                    inst = delta / dt_s
                                    node['ema_bps'] = inst if node['ema_bps'] <= 0 else (0.65 * node['ema_bps'] + 0.35 * inst)
                    if len(failed_proxies) >= proxy_pool.count():
                        failed_proxies.clear()
                        time.sleep(min(8.0, self.retry_backoff_base * (2 ** max(0, attempt - 1))))

            if pending_chunks:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(threads, len(pending_chunks))) as ex:
                    futs = [ex.submit(fetch_chunk, c) for c in pending_chunks]
                    for fut in concurrent.futures.as_completed(futs):
                        fut.result()

            if not range_failed.is_set():
                self._verify_blob_sha256(part_path, expected_sha, expected_size)
                os.replace(part_path, dst_path)
                try:
                    if meta_path.exists():
                        meta_path.unlink()
                except OSError:
                    pass
                return

        # Single-stream download (small blobs or mirror without Range) with multi-proxy failover & 401 auto-refresh
        failed_proxies = set()
        auth_retries = 0
        attempt = 0
        while attempt < MAX_RETRIES:
            self._check_cancel(rt)
            p_entry = proxy_pool.acquire(exclude_ids=failed_proxies)
            t0 = time.monotonic()
            delta = 0
            err = None
            penalize_proxy = True
            auth_hdrs, tok_gen = get_auth_headers()
            try:
                resp = self._oci_request(url, proxy_url=p_entry['url'], method='GET', headers=auth_hdrs, timeout=60)
                with resp, part_path.open('wb') as fh:
                    while True:
                        self._check_cancel(rt)
                        buf = resp.read(READ_BUFFER_SIZE)
                        if not buf:
                            break
                        fh.write(buf)
                        delta += len(buf)
                        proxy_pool.record_bytes(p_entry['id'], len(buf))
                        self._record_bytes(jid, rt, len(buf))
                self._verify_blob_sha256(part_path, expected_sha, expected_size)
                os.replace(part_path, dst_path)
                try:
                    if meta_path.exists():
                        meta_path.unlink()
                except OSError:
                    pass
                return
            except PullCancelled:
                raise
            except urllib.error.HTTPError as e:
                code = e.code
                www = e.headers.get('WWW-Authenticate') or ''
                try:
                    e.close()
                except Exception:
                    pass
                if code == 401 and auth_retries < 3 and handle_401(tok_gen, www):
                    auth_retries += 1
                    penalize_proxy = False
                    continue
                err = f'HTTP {code}'
                failed_proxies.add(p_entry['id'])
                attempt += 1
                if attempt >= MAX_RETRIES:
                    raise RuntimeError(f'拉取层 {digest[:19]} 失败：HTTP Error {code}: {e.reason}')
            except Exception as e:
                err = str(e)
                failed_proxies.add(p_entry['id'])
                attempt += 1
                if attempt >= MAX_RETRIES:
                    raise RuntimeError(f'拉取层 {digest[:19]} 失败：{e}')
            finally:
                proxy_pool.release(p_entry['id'], duration_s=time.monotonic() - t0, error=(err if penalize_proxy else None))
            if len(failed_proxies) >= proxy_pool.count():
                failed_proxies.clear()
                time.sleep(min(8.0, self.retry_backoff_base * (2 ** max(0, attempt - 1))))

    @staticmethod
    def _verify_blob_sha256(path, expected_sha, expected_size):
        actual_size = path.stat().st_size
        if expected_size > 0 and actual_size != expected_size:
            raise ValueError(f'层大小不符（{actual_size} != {expected_size}）')
        if expected_sha:
            h = hashlib.sha256()
            with path.open('rb') as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
            if h.hexdigest().lower() != expected_sha:
                raise ValueError(f'层 SHA-256 校验失败：{path.name}')

    def _stream_docker_load(self, rt, canonical_ref, cfg_path, layer_paths):
        """Stream a Docker-save v1.2 tar archive directly into `docker load` stdin."""
        proc = subprocess.Popen(
            [self.docker_cmd, 'load'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        rt['proc'] = proc
        try:
            assert proc.stdin is not None
            cfg_name = cfg_path.name
            manifest_layers = []
            with tarfile.open(fileobj=proc.stdin, mode='w|') as tar:
                cfg_bytes = cfg_path.read_bytes()
                cfg_info = tarfile.TarInfo(name=cfg_name)
                cfg_info.size = len(cfg_bytes)
                tar.addfile(cfg_info, io.BytesIO(cfg_bytes))

                for idx, (digest, _, l_path) in enumerate(layer_paths):
                    self._check_cancel(rt)
                    layer_entry = f'layer_{idx:03d}_{digest.split(":", 1)[-1][:16]}.tar'
                    manifest_layers.append(layer_entry)
                    info = tarfile.TarInfo(name=layer_entry)
                    info.size = l_path.stat().st_size
                    with l_path.open('rb') as lf:
                        tar.addfile(info, lf)

                manifest_bytes = json.dumps([{
                    'Config': cfg_name,
                    'RepoTags': [canonical_ref],
                    'Layers': manifest_layers,
                }]).encode('utf-8')
                m_info = tarfile.TarInfo(name='manifest.json')
                m_info.size = len(manifest_bytes)
                tar.addfile(m_info, io.BytesIO(manifest_bytes))

            proc.stdin.close()
            out_bytes, _ = proc.communicate(timeout=600)
            out_text = (out_bytes or b'').decode('utf-8', errors='replace').strip()
            if out_text:
                self._log(rt, out_text[-300:])
            if proc.returncode != 0:
                raise RuntimeError(f'docker load 失败（退出码 {proc.returncode}）：{out_text[-300:]}')
        except PullCancelled:
            if proc.poll() is None:
                proc.terminate()
            raise
        finally:
            rt['proc'] = None
