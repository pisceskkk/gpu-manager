"""HuggingFace & ModelScope model weight resolver and multi-threaded downloader.

Pure Python standard library implementation with:
- Automatic URL / repo-ID / keyword parsing and hub metadata resolution
- Safe HTTP redirect handling (including HTTP 308 on Python 3.10+) with
  cross-origin Authorization stripping and SSRF protections
- Server-configured proxy & fallback proxy support without leaking credentials
- Target path validation and disk free-space assessment (accounting for
  existing files, partial checkpoints, and other active downloads)
- Multi-threaded HTTP Range segmented downloads + concurrent file scheduling
- Automatic chunk-level and file-level resume (.part + .part.meta.json)
- Automatic integrity verification (size, SHA-256, Git blob SHA-1,
  safetensors shard index, config.json)
- .gpu-manager-download.incomplete marker compatible with idle.model_ready()
"""

from collections import deque
import concurrent.futures
import hashlib
import ipaddress
import json
import os
import pathlib
import posixpath
import random
import re
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .probe import (
    SOURCE_META_FILE,
    WEIGHT_FILE_EXTS,
    _infer_hub_links,
    _scan_weight_files,
    config_fingerprint,
    normalize_model_key,
)
from .proxies import MultiProxyPool, ProxyManager, build_proxy_handler, redact_proxy_url


USER_AGENT = 'gpu-manager/0.1 (cooperative-weight-downloader)'
DEFAULT_HF_ENDPOINT = 'https://huggingface.co'
HF_MIRROR_ENDPOINT = 'https://hf-mirror.com'
DEFAULT_MS_ENDPOINT = 'https://www.modelscope.cn'

HF_HOSTS = frozenset({'huggingface.co', 'www.huggingface.co', 'hf-mirror.com', 'www.hf-mirror.com'})
MS_HOSTS = frozenset({'modelscope.cn', 'www.modelscope.cn', 'modelscope.ai', 'www.modelscope.ai'})

INCOMPLETE_MARKER = '.gpu-manager-download.incomplete'
DEFAULT_SEGMENT_THRESHOLD = 8 * 1024 * 1024   # 8 MiB
DEFAULT_CHUNK_SIZE = 16 * 1024 * 1024         # 16 MiB (reduces proxy TLS/CONNECT churn while keeping fine resume granularity)
READ_BUFFER_SIZE = 256 * 1024                 # 256 KiB
MAX_MANIFEST_PAGES = 50
MAX_MANIFEST_FILES = 20000
MAX_THREADS = 32
DEFAULT_THREADS = 8
MAX_CONCURRENT_JOBS = 2
MAX_CHUNK_RETRIES = 6
MAX_VERIFY_RETRIES = 2

REPO_SEGMENT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
HEX64_RE = re.compile(r'^[0-9a-fA-F]{64}$')
HEX40_RE = re.compile(r'^[0-9a-fA-F]{40}$')
HEX32_RE = re.compile(r'^[0-9a-fA-F]{32}$')
LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?', re.I)

ACTIVE_STATUSES = frozenset({'queued', 'downloading', 'verifying'})
TERMINAL_STATUSES = frozenset({'completed', 'failed', 'cancelled'})


class DownloadPaused(Exception):
    """Raised internally when a running download is paused."""


class DownloadCancelled(Exception):
    """Raised internally when a running download is cancelled."""


class RangeUnsupported(Exception):
    """Raised internally if server ignores Range and responds with 200."""


def _redact_proxy_url(proxy_url):
    if not proxy_url:
        return ''
    if proxy_url.lower() == 'direct':
        return 'direct'
    try:
        parsed = urllib.parse.urlsplit(proxy_url)
        host = parsed.hostname or ''
        if ':' in host and not host.startswith('['):
            host = '[' + host + ']'
        port = f':{parsed.port}' if parsed.port else ''
        auth = '***@' if (parsed.username or parsed.password) else ''
        return f'{parsed.scheme}://{auth}{host}{port}'
    except ValueError:
        return '<invalid-proxy>'


def _configured_proxies():
    """Return ordered list of proxy URLs from environment (empty = default env/direct)."""
    raw = (os.environ.get('GPU_MANAGER_WEIGHT_PROXY')
           or os.environ.get('GPU_MANAGER_WEIGHT_PROXIES') or '').strip()
    if raw:
        items = [x.strip() for x in raw.split(',') if x.strip()]
        return items
    for key in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
        val = (os.environ.get(key) or '').strip()
        if val:
            return [val]
    return []


def _allowed_hub_hosts():
    hosts = set(HF_HOSTS) | set(MS_HOSTS)
    for key in ('HF_ENDPOINT', 'GPU_MANAGER_HF_ENDPOINT', 'MODELSCOPE_ENDPOINT', 'GPU_MANAGER_MS_ENDPOINT'):
        val = (os.environ.get(key) or '').strip()
        if val:
            h = (urllib.parse.urlsplit(val).hostname or '').lower()
            if h:
                hosts.add(h)
    extra = (os.environ.get('GPU_MANAGER_ALLOWED_WEIGHT_HOSTS') or '').strip()
    for item in extra.split(','):
        h = item.strip().lower()
        if h:
            hosts.add(h)
    return hosts


def _is_forbidden_ip(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (ip.is_loopback or ip.is_link_local or ip.is_private
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _validate_target_url(url, allow_unsafe=False, require_hub_host=False):
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or '').lower()
    if not host:
        raise ValueError('无效的下载地址')
    if not allow_unsafe:
        if scheme != 'https':
            raise ValueError('下载地址必须使用 HTTPS 协议')
        if host in ('localhost', 'localhost.localdomain') or _is_forbidden_ip(host):
            raise ValueError('禁止访问本地或内网地址')
        if require_hub_host and host not in _allowed_hub_hosts():
            raise ValueError(f'不支持的模型源域名：{host}')
    else:
        if scheme not in ('http', 'https'):
            raise ValueError('仅支持 HTTP/HTTPS 地址')
    return parsed


def _sanitize_rel_path(raw_path):
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip().replace('\\', '/')
    if not cleaned or '\x00' in cleaned or cleaned.startswith('/'):
        return None
    parts = [p for p in cleaned.split('/') if p and p != '.']
    if not parts or any(p == '..' for p in parts):
        return None
    if parts[0] == '.git':
        return None
    return '/'.join(parts)


def _safe_folder_name(repo_id):
    leaf = repo_id.rstrip('/').rsplit('/', 1)[-1]
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', leaf).strip('._')
    if not safe:
        safe = re.sub(r'[^A-Za-z0-9._-]+', '_', repo_id).strip('._') or 'model'
    return safe[:120]


def _normalize_sha256(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if text.startswith('sha256:'):
        text = text[7:]
    text = text.strip('"')
    return text if HEX64_RE.fullmatch(text) else None


def _normalize_git_oid(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lower().strip('"')
    return text if HEX40_RE.fullmatch(text) else None


def _normalize_md5(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lower().strip('"')
    return text if HEX32_RE.fullmatch(text) else None


def _origin_key(url):
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    port = p.port or (443 if scheme == 'https' else 80)
    return (scheme, (p.hostname or '').lower(), port)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler supporting 308 on Python 3.10, stripping cross-origin auth, blocking SSRF."""

    def __init__(self, allow_unsafe=False):
        self.allow_unsafe = allow_unsafe

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        method = req.get_method()
        if not ((code in (301, 302, 303, 307, 308) and method in ('GET', 'HEAD'))
                or (code in (301, 302, 303) and method == 'POST')):
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        _validate_target_url(newurl, allow_unsafe=self.allow_unsafe, require_hub_host=False)
        same_origin = _origin_key(req.full_url) == _origin_key(newurl)
        new_headers = {}
        for k, v in req.headers.items():
            kl = k.lower()
            if kl in ('content-length', 'content-type', 'host'):
                continue
            if not same_origin and kl in ('authorization', 'cookie', 'proxy-authorization'):
                continue
            new_headers[k] = v
        new_method = 'GET' if (code in (301, 302, 303) and method == 'POST') else method
        return urllib.request.Request(
            newurl,
            headers=new_headers,
            origin_req_host=req.origin_req_host,
            unverifiable=True,
            method=new_method,
        )

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_307


def parse_source(raw, source='auto', revision='', endpoint='', allow_unsafe=False):
    """Parse a user-supplied URL, repo ID, prefixed ID, or search keyword."""
    text = (raw or '').strip().strip('"\' ')
    if not text:
        raise ValueError('请输入权重网址或模型名称')

    src = (source or 'auto').strip().lower()
    if src not in ('auto', 'huggingface', 'hf', 'hf_mirror', 'modelscope', 'ms'):
        raise ValueError('不支持的权重来源')
    if src == 'hf':
        src = 'huggingface'
    elif src == 'ms':
        src = 'modelscope'

    rev = (revision or '').strip()
    ep = (endpoint or '').strip().rstrip('/')
    if src == 'hf_mirror':
        src = 'huggingface'
        if not ep:
            ep = HF_MIRROR_ENDPOINT

    default_hf = (os.environ.get('GPU_MANAGER_HF_ENDPOINT')
                  or os.environ.get('HF_ENDPOINT')
                  or DEFAULT_HF_ENDPOINT).strip().rstrip('/')
    default_ms = (os.environ.get('GPU_MANAGER_MS_ENDPOINT')
                  or os.environ.get('MODELSCOPE_ENDPOINT')
                  or DEFAULT_MS_ENDPOINT).strip().rstrip('/')

    # Shorthand prefixes: hf:org/model, hf-mirror:org/model, ms:org/model
    prefix_match = re.match(r'^(hf-mirror|hf|huggingface|ms|modelscope):(.+)$', text, re.I)
    if prefix_match:
        pfx = prefix_match.group(1).lower()
        text = prefix_match.group(2).strip()
        if pfx == 'hf-mirror':
            src = 'huggingface'
            if not ep:
                ep = HF_MIRROR_ENDPOINT
        elif pfx in ('hf', 'huggingface'):
            src = 'huggingface'
        else:
            src = 'modelscope'

    # Full URL parsing
    if re.match(r'^https?://', text, re.I) or any(text.lower().startswith(h + '/') for h in HF_HOSTS | MS_HOSTS):
        url_text = text if re.match(r'^https?://', text, re.I) else 'https://' + text
        parsed = _validate_target_url(url_text, allow_unsafe=allow_unsafe, require_hub_host=True)
        host = (parsed.hostname or '').lower()
        base = f'{parsed.scheme}://{parsed.netloc}'
        path_parts = [urllib.parse.unquote(p) for p in parsed.path.split('/') if p]
        qs = urllib.parse.parse_qs(parsed.query)

        is_ms = host in MS_HOSTS or (src == 'modelscope') or (len(path_parts) >= 3 and path_parts[0] == 'models' and host not in HF_HOSTS)
        if not is_ms and host not in HF_HOSTS and src == 'auto':
            # Custom configured mirror host (e.g. from HF_ENDPOINT)
            is_ms = 'modelscope' in host

        if is_ms:
            detected_source = 'modelscope'
            detected_ep = ep or base
            subpath = None
            single_file = None
            url_rev = None
            # /api/v1/models/{org}/{model}/repo?Revision=...&FilePath=...
            if len(path_parts) >= 6 and path_parts[0] == 'api' and path_parts[1] == 'v1' and path_parts[2] == 'models':
                repo_id = f'{path_parts[3]}/{path_parts[4]}'
                url_rev = (qs.get('Revision') or qs.get('revision') or [''])[0].strip() or None
                fp = (qs.get('FilePath') or qs.get('filepath') or [''])[0].strip()
                if fp:
                    single_file = _sanitize_rel_path(fp)
            else:
                if path_parts and path_parts[0] == 'models':
                    path_parts = path_parts[1:]
                if len(path_parts) < 2:
                    raise ValueError('无法从 ModelScope 链接解析模型仓库名（应包含 组织/模型名）')
                org, name = path_parts[0], path_parts[1]
                if name.endswith('.git'):
                    name = name[:-4]
                repo_id = f'{org}/{name}'
                rest = path_parts[2:]
                if rest:
                    if rest[0] in ('summary', 'files', 'feedback', 'license'):
                        pass
                    elif rest[0] == 'resolve' and len(rest) >= 3:
                        url_rev = rest[1]
                        single_file = _sanitize_rel_path('/'.join(rest[2:]))
                    elif rest[0] == 'file' and len(rest) >= 4 and rest[1] in ('view', 'download'):
                        url_rev = rest[2]
                        single_file = _sanitize_rel_path('/'.join(rest[3:]))
                    elif rest[0] == 'tree' and len(rest) >= 2:
                        url_rev = rest[1]
                        if len(rest) > 2:
                            subpath = _sanitize_rel_path('/'.join(rest[2:]))
            _validate_repo_id(repo_id)
            return {
                'mode': 'repo',
                'source': detected_source,
                'endpoint': _validate_endpoint(detected_ep, allow_unsafe),
                'repo_id': repo_id,
                'revision': rev or url_rev or '',
                'subpath': subpath,
                'single_file': single_file,
                'explicit_source': True,
            }
        else:
            detected_source = 'huggingface'
            detected_ep = ep or base
            if path_parts and path_parts[0] in ('datasets', 'spaces'):
                raise ValueError('目前仅支持下载模型权重仓库（不支持 datasets/spaces）')
            if path_parts and path_parts[0] == 'models':
                path_parts = path_parts[1:]
            if len(path_parts) < 2:
                raise ValueError('无法从 HuggingFace 链接解析模型仓库名（应包含 组织/模型名）')
            org, name = path_parts[0], path_parts[1]
            if name.endswith('.git'):
                name = name[:-4]
            repo_id = f'{org}/{name}'
            _validate_repo_id(repo_id)
            rest = path_parts[2:]
            url_rev = None
            subpath = None
            single_file = None
            if rest:
                if rest[0] == 'tree' and len(rest) >= 2:
                    url_rev = rest[1]
                    if len(rest) > 2:
                        subpath = _sanitize_rel_path('/'.join(rest[2:]))
                elif rest[0] in ('blob', 'resolve', 'raw') and len(rest) >= 3:
                    url_rev = rest[1]
                    single_file = _sanitize_rel_path('/'.join(rest[2:]))
            return {
                'mode': 'repo',
                'source': detected_source,
                'endpoint': _validate_endpoint(detected_ep, allow_unsafe),
                'repo_id': repo_id,
                'revision': rev or url_rev or '',
                'subpath': subpath,
                'single_file': single_file,
                'explicit_source': True,
            }

    # Optional @revision syntax on repo name
    inline_rev = ''
    if '@' in text and '/' in text:
        left, right = text.rsplit('@', 1)
        if left.strip() and right.strip() and '/' not in right:
            text = left.strip()
            inline_rev = right.strip()

    cleaned = text.strip('/')
    if cleaned.endswith('.git'):
        cleaned = cleaned[:-4]

    if '/' in cleaned:
        parts = [p for p in cleaned.split('/') if p]
        if len(parts) != 2:
            raise ValueError('模型名称格式应为「组织/模型名」，或粘贴完整网址')
        repo_id = f'{parts[0]}/{parts[1]}'
        _validate_repo_id(repo_id)
        if ep:
            ep = _validate_endpoint(ep, allow_unsafe)
        else:
            if src == 'huggingface':
                ep = _validate_endpoint(default_hf, allow_unsafe)
            elif src == 'modelscope':
                ep = _validate_endpoint(default_ms, allow_unsafe)
        return {
            'mode': 'repo',
            'source': src,
            'endpoint': ep,
            'repo_id': repo_id,
            'revision': rev or inline_rev,
            'subpath': None,
            'single_file': None,
            'explicit_source': src != 'auto',
        }

    # Bare keyword without '/' -> trigger hub search for candidates
    if len(cleaned) < 2 or len(cleaned) > 120:
        raise ValueError('请输入完整模型名（如 Qwen/Qwen2.5-7B-Instruct）、网址或 2–120 字符的搜索关键词')
    return {
        'mode': 'search',
        'source': src,
        'endpoint': _validate_endpoint(ep, allow_unsafe) if ep else '',
        'query': cleaned,
        'revision': rev,
        'explicit_source': src != 'auto',
    }


def _validate_repo_id(repo_id):
    parts = repo_id.split('/')
    if len(parts) != 2 or not all(REPO_SEGMENT_RE.fullmatch(p) for p in parts):
        raise ValueError(f'非法模型仓库名：{repo_id}')
    if any(p in ('.', '..') for p in parts):
        raise ValueError(f'非法模型仓库名：{repo_id}')


def _validate_endpoint(ep, allow_unsafe=False):
    parsed = _validate_target_url(ep, allow_unsafe=allow_unsafe, require_hub_host=True)
    return f'{parsed.scheme}://{parsed.netloc}'


def _parse_link_next(header_val):
    if not header_val:
        return None
    m = LINK_NEXT_RE.search(header_val)
    return m.group(1) if m else None


def _verify_file_content(path, expected_size=None, sha256=None, git_oid=None, md5=None, cancel_check=None):
    """Verify a file on disk against expected size and cryptographic checksum."""
    p = pathlib.Path(path)
    if not p.is_file():
        return False, 'missing', '文件不存在'
    actual_size = p.stat().st_size
    if expected_size is not None and expected_size >= 0 and actual_size != expected_size:
        return False, 'size', f'文件大小不一致（实际 {actual_size} B，期望 {expected_size} B）'

    if sha256:
        h = hashlib.sha256()
        with p.open('rb') as f:
            while True:
                if cancel_check:
                    cancel_check()
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.hexdigest().lower()
        if digest != sha256.lower():
            return False, 'sha256', f'SHA256 校验失败（实际 {digest[:12]}…，期望 {sha256[:12]}…）'
        return True, 'sha256', 'SHA256 校验通过'

    if git_oid:
        h = hashlib.sha1()
        h.update(f'blob {actual_size}\0'.encode('ascii'))
        with p.open('rb') as f:
            while True:
                if cancel_check:
                    cancel_check()
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.hexdigest().lower()
        if digest != git_oid.lower():
            return False, 'git_oid', f'Git SHA1 校验失败（实际 {digest[:12]}…，期望 {git_oid[:12]}…）'
        return True, 'git_oid', 'Git SHA1 校验通过'

    if md5:
        h = hashlib.md5()
        with p.open('rb') as f:
            while True:
                if cancel_check:
                    cancel_check()
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.hexdigest().lower()
        if digest != md5.lower():
            return False, 'md5', f'MD5 校验失败（实际 {digest[:12]}…，期望 {md5[:12]}…）'
        return True, 'md5', 'MD5 校验通过'

    return True, 'size', '文件大小校验通过'


def _verify_repo_structure(target_dir, files):
    """Repository-level post-download sanity checks (manifest, safetensors index, config.json)."""
    root = pathlib.Path(target_dir)
    details = []
    safetensors_index_ok = None
    config_ok = None

    for item in files:
        dst = root.joinpath(*item['path'].split('/'))
        if not dst.is_file():
            details.append(f"缺少文件：{item['path']}")
        elif item.get('size', 0) > 0 and dst.stat().st_size != item['size']:
            details.append(f"大小不符：{item['path']}")

    idx_path = root / 'model.safetensors.index.json'
    if idx_path.is_file():
        try:
            idx_data = json.loads(idx_path.read_text(encoding='utf-8'))
            weight_map = idx_data.get('weight_map')
            if not isinstance(weight_map, dict) or not weight_map:
                safetensors_index_ok = False
                details.append('model.safetensors.index.json 缺少有效的 weight_map')
            else:
                missing_shards = []
                for shard in sorted(set(weight_map.values())):
                    rel = _sanitize_rel_path(shard)
                    if not rel:
                        missing_shards.append(str(shard))
                        continue
                    sp = root.joinpath(*rel.split('/'))
                    if not sp.is_file() or sp.stat().st_size <= 0:
                        missing_shards.append(rel)
                if missing_shards:
                    safetensors_index_ok = False
                    details.append(f"分片索引缺失或为空：{', '.join(missing_shards[:5])}")
                else:
                    safetensors_index_ok = True
        except Exception as e:
            safetensors_index_ok = False
            details.append(f'model.safetensors.index.json 解析失败：{e}')

    cfg_path = root / 'config.json'
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            config_ok = isinstance(cfg, dict)
            if not config_ok:
                details.append('config.json 根元素不是 JSON 对象')
        except Exception as e:
            config_ok = False
            details.append(f'config.json 解析失败：{e}')

    return {
        'ok': len(details) == 0,
        'safetensors_index_ok': safetensors_index_ok,
        'config_ok': config_ok,
        'details': details,
    }


def _nearest_existing_dir(path):
    p = pathlib.Path(path)
    while not p.exists():
        parent = p.parent
        if parent == p:
            break
        p = parent
    return p


class WeightDownloader:
    """Manages resolving, disk checking, downloading, resuming, and verifying model weights."""

    def __init__(
        self,
        store,
        weights_dir=None,
        on_complete=None,
        now_fn=None,
        disk_usage_fn=None,
        proxies=None,
        proxy_manager=None,
        allow_unsafe_endpoints=False,
        segment_threshold=DEFAULT_SEGMENT_THRESHOLD,
        chunk_size=DEFAULT_CHUNK_SIZE,
        max_concurrent_jobs=MAX_CONCURRENT_JOBS,
        retry_backoff_base=0.6,
        stagger_seconds=0.05,
    ):
        self.store = store
        self.weights_dir = pathlib.Path(
            weights_dir or os.environ.get('GPU_MANAGER_WEIGHTS_DIR') or '/data/weights'
        )
        self.on_complete = on_complete
        self.now_fn = now_fn or time.time
        self.disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._explicit_proxies = list(proxies) if proxies is not None else None
        self.proxy_manager = proxy_manager or ProxyManager(
            store,
            now_fn=self.now_fn,
            allow_loopback=allow_unsafe_endpoints,
            explicit_env_proxies=self._explicit_proxies,
        )
        self.allow_unsafe_endpoints = allow_unsafe_endpoints
        self.segment_threshold = segment_threshold
        self.chunk_size = chunk_size
        self.max_concurrent_jobs = max_concurrent_jobs
        self.retry_backoff_base = retry_backoff_base
        self.stagger_seconds = stagger_seconds

        self.lock = threading.RLock()
        self._runtime = {}      # job_id -> {'pause': Event, 'cancel': Event, 'thread': Thread, 'speed': deque, 'proxy_pool': ...}
        self._tokens = {}       # job_id -> in-memory token only (never written to SQLite/logs)
        self._job_proxies = {}  # job_id -> runtime proxy entries (in memory, never persisted raw)
        self._job_proxy_ids = {}  # job_id -> saved/env proxy IDs for resume
        self._shutdown = threading.Event()

        with self.store.lock, self.store.db:
            self.store.db.execute('''
                CREATE TABLE IF NOT EXISTS weight_downloads(
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    source TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    target_dir TEXT NOT NULL,
                    status TEXT NOT NULL,
                    threads INTEGER NOT NULL,
                    total_files INTEGER NOT NULL,
                    completed_files INTEGER NOT NULL,
                    verified_files INTEGER NOT NULL,
                    skipped_files INTEGER NOT NULL,
                    total_bytes INTEGER NOT NULL,
                    downloaded_bytes INTEGER NOT NULL,
                    download_method TEXT NOT NULL,
                    supports_range INTEGER NOT NULL,
                    verification_json TEXT NOT NULL,
                    files_json TEXT NOT NULL,
                    error TEXT NOT NULL,
                    created REAL NOT NULL,
                    started REAL,
                    updated REAL NOT NULL,
                    finished REAL
                )
            ''')
            # Any previously running/queued jobs before restart become paused so checkpoints are preserved.
            now = self.now_fn()
            self.store.db.execute(
                "UPDATE weight_downloads SET status='paused', error=?, updated=? "
                "WHERE status IN ('queued','downloading','verifying')",
                ('服务重启，已保留本地断点，可点击继续下载', now),
            )

    # ---------- Proxy & HTTP helpers ----------

    def _proxy_candidates(self, runtime_proxies=None):
        if runtime_proxies is not None:
            return [p.get('url') for p in runtime_proxies]
        if self._explicit_proxies is not None:
            return list(self._explicit_proxies)
        if self.allow_unsafe_endpoints:
            # In test mode hitting local mock servers, include only explicitly saved proxies (bypass ambient host env proxy).
            saved = self.proxy_manager.resolve_runtime_proxies(include_env=False)
            return [p['url'] for p in saved if p.get('url')]
        resolved = self.proxy_manager.resolve_runtime_proxies(include_env=True)
        return [p['url'] for p in resolved if p.get('url')]

    def _resolve_job_proxies(self, user=None, proxy_ids=None, extra_proxies=None, save_proxies=False):
        if self._explicit_proxies is not None and proxy_ids is None and not extra_proxies:
            return [
                {'id': f'explicit:{i}', 'label': f'代理 {i + 1}', 'url': None if p.lower() == 'direct' else p,
                 'redacted_url': redact_proxy_url(p)}
                for i, p in enumerate(self._explicit_proxies)
            ]
        include_env = (not self.allow_unsafe_endpoints) or (self._explicit_proxies is not None)
        return self.proxy_manager.resolve_runtime_proxies(
            user=user,
            proxy_ids=proxy_ids,
            extra_proxies=extra_proxies,
            save_extra=save_proxies,
            include_env=include_env,
        )

    def _build_opener(self, proxy_url=None):
        handlers = [
            SafeRedirectHandler(allow_unsafe=self.allow_unsafe_endpoints),
            build_proxy_handler(proxy_url),
        ]
        return urllib.request.build_opener(*handlers)

    def _open_url_via_proxy(self, url, proxy_url=None, method='GET', headers=None, timeout=20, token=''):
        _validate_target_url(url, allow_unsafe=self.allow_unsafe_endpoints, require_hub_host=False)
        req_headers = {'User-Agent': USER_AGENT}
        if headers:
            req_headers.update(headers)
        if token and 'Authorization' not in req_headers:
            req_headers['Authorization'] = 'Bearer ' + token
        opener = self._build_opener(proxy_url)
        req = urllib.request.Request(url, headers=req_headers, method=method)
        return opener.open(req, timeout=timeout)

    def _open_url(self, url, method='GET', headers=None, timeout=20, token='', runtime_proxies=None):
        """Open URL with configured proxy list and fallback, returning (response, used_proxy)."""
        candidates = self._proxy_candidates(runtime_proxies=runtime_proxies)
        if not candidates:
            candidates = [None]

        last_err = None
        for proxy_url in candidates:
            try:
                resp = self._open_url_via_proxy(
                    url, proxy_url=proxy_url, method=method, headers=headers, timeout=timeout, token=token
                )
                return resp, proxy_url
            except urllib.error.HTTPError as e:
                if e.code not in (407, 502, 503, 504):
                    raise
                try:
                    e.close()
                except Exception:
                    pass
                last_err = e
            except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as e:
                last_err = e
        if last_err is not None:
            raise last_err
        raise RuntimeError('无法建立网络连接')

    def _fetch_json(self, url, token='', timeout=20, runtime_proxies=None):
        resp, used_proxy = self._open_url(
            url,
            method='GET',
            headers={'Accept': 'application/json'},
            timeout=timeout,
            token=token,
            runtime_proxies=runtime_proxies,
        )
        with resp:
            raw = resp.read(16 * 1024 * 1024)
            headers = resp.headers
            data = json.loads(raw.decode('utf-8'))
            return data, headers, used_proxy

    def _resolve_token(self, source, token=''):
        tok = (token or '').strip()
        if tok:
            return tok
        if source == 'huggingface':
            return (os.environ.get('HF_TOKEN') or os.environ.get('HUGGING_FACE_HUB_TOKEN') or '').strip()
        if source == 'modelscope':
            return (os.environ.get('MODELSCOPE_API_TOKEN') or '').strip()
        return ''

    def network_status(self, user=None):
        proxies = self._proxy_candidates()
        redacted = [_redact_proxy_url(p) for p in proxies if p]
        pool_info = self.proxy_manager.list_proxies(user)
        return {
            'mode': 'multi_proxy' if len(redacted) > 1 else ('proxy' if len(redacted) == 1 else 'direct'),
            'proxies': redacted,
            'proxy_entries': pool_info['proxies'],
            'enabled_proxy_count': len(redacted),
            'hf_endpoint': (os.environ.get('GPU_MANAGER_HF_ENDPOINT')
                            or os.environ.get('HF_ENDPOINT')
                            or DEFAULT_HF_ENDPOINT).strip().rstrip('/'),
            'ms_endpoint': (os.environ.get('GPU_MANAGER_MS_ENDPOINT')
                            or os.environ.get('MODELSCOPE_ENDPOINT')
                            or DEFAULT_MS_ENDPOINT).strip().rstrip('/'),
        }

    def check_network(self):
        """Lightweight connectivity & latency check for HuggingFace, HF-Mirror, and ModelScope."""
        targets = [
            ('modelscope', 'ModelScope (魔搭)', f'{DEFAULT_MS_ENDPOINT}/api/v1/models/Qwen/Qwen2.5-0.5B-Instruct'),
            ('huggingface', 'HuggingFace (官方)', f'{DEFAULT_HF_ENDPOINT}/api/models/Qwen/Qwen2.5-0.5B-Instruct'),
            ('hf_mirror', 'HF 镜像 (hf-mirror)', f'{HF_MIRROR_ENDPOINT}/api/models/Qwen/Qwen2.5-0.5B-Instruct'),
        ]
        results = []
        for key, label, url in targets:
            t0 = time.monotonic()
            try:
                resp, used = self._open_url(url, method='GET', timeout=8)
                with resp:
                    resp.read(256)
                    code = resp.status
                results.append({
                    'key': key,
                    'label': label,
                    'ok': 200 <= code < 400,
                    'status': code,
                    'latency_ms': int((time.monotonic() - t0) * 1000),
                    'via': _redact_proxy_url(used) or 'direct',
                    'error': '',
                })
            except Exception as e:
                results.append({
                    'key': key,
                    'label': label,
                    'ok': False,
                    'status': getattr(e, 'code', 0),
                    'latency_ms': int((time.monotonic() - t0) * 1000),
                    'via': '',
                    'error': str(e)[:200],
                })
        return {'network': self.network_status(), 'probes': results}

    # ---------- Storage paths & disk assessment ----------

    def storage_locations(self, user=None):
        locations = []
        path = self.weights_dir
        try:
            anchor = _nearest_existing_dir(path)
            usage = self.disk_usage_fn(anchor)
            locations.append({
                'path': str(path),
                'label': '共享权重目录',
                'total': int(usage.total),
                'used': int(usage.used),
                'free': int(usage.free),
                'exists': path.is_dir(),
            })
        except OSError:
            pass
        return locations

    def validate_target_dir(self, user, target_dir):
        if not isinstance(target_dir, str) or not target_dir.strip():
            raise ValueError('保存路径不能为空')
        raw = target_dir.strip()
        if '\x00' in raw:
            raise ValueError('保存路径包含非法字符')
        path = pathlib.Path(raw)
        if not path.is_absolute():
            raise ValueError('保存路径必须是绝对路径')
        if '..' in path.parts:
            raise ValueError('保存路径不允许包含 ..')

        resolved = path.resolve(strict=False)
        weights_root = self.weights_dir.resolve(strict=False)

        if weights_root not in resolved.parents:
            if resolved == weights_root:
                raise ValueError(f'保存路径必须是 {weights_root} 下的具体子目录，不能直接保存到根目录')
            raise ValueError(f'所有模型权重必须保存在 {weights_root}/<模型目录> 下')

        if resolved.exists() and not resolved.is_dir():
            raise ValueError('目标路径已存在且不是目录')
        return str(resolved)

    def _active_reserved_bytes(self, anchor_path, exclude_job_id=None):
        try:
            target_dev = os.stat(anchor_path).st_dev
        except OSError:
            return 0
        reserved = 0
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT id, target_dir, total_bytes, downloaded_bytes FROM weight_downloads "
                "WHERE status IN ('queued','downloading','verifying')"
            ).fetchall()
        for row in rows:
            if exclude_job_id and row['id'] == exclude_job_id:
                continue
            try:
                other_anchor = _nearest_existing_dir(row['target_dir'])
                if os.stat(other_anchor).st_dev == target_dev:
                    reserved += max(0, int(row['total_bytes']) - int(row['downloaded_bytes']))
            except OSError:
                continue
        return reserved

    def assess_disk(self, target_dir, files, exclude_job_id=None):
        target = pathlib.Path(target_dir)
        anchor = _nearest_existing_dir(target)
        usage = self.disk_usage_fn(anchor)
        disk_total = int(usage.total)
        disk_used = int(usage.used)
        disk_free = int(usage.free)

        total_bytes = sum(max(0, int(f.get('size') or 0)) for f in files)
        existing_files = 0
        existing_valid_bytes = 0
        partial_bytes = 0

        for f in files:
            rel_parts = f['path'].split('/')
            dst = target.joinpath(*rel_parts)
            part = dst.with_name(dst.name + '.part')
            exp_size = int(f.get('size') or 0)
            if dst.is_file():
                st_size = dst.stat().st_size
                if exp_size == 0 or st_size == exp_size:
                    existing_files += 1
                    existing_valid_bytes += st_size
                    f['local_status'] = 'present'
                    continue
            if part.is_file():
                partial_bytes += min(part.stat().st_size, exp_size) if exp_size > 0 else part.stat().st_size
                f['local_status'] = 'partial'
            else:
                f['local_status'] = 'missing'

        remaining_transfer_bytes = max(0, total_bytes - existing_valid_bytes)
        remaining_download_bytes = max(0, total_bytes - existing_valid_bytes - partial_bytes)
        active_reserved = self._active_reserved_bytes(anchor, exclude_job_id=exclude_job_id)
        effective_free = max(0, disk_free - active_reserved)

        if remaining_download_bytes == 0:
            safety_margin = 0
        else:
            safety_margin = min(
                5 * 1024 ** 3,
                max(int(remaining_download_bytes * 0.05), min(1024 ** 3, remaining_download_bytes)),
            )
        required_bytes = remaining_download_bytes + safety_margin
        projected_free = effective_free - remaining_download_bytes

        if effective_free < remaining_download_bytes:
            status = 'insufficient'
            can_download = False
            message = '磁盘可用空间不足，请更换保存路径或清理磁盘后再下载'
        elif effective_free < required_bytes:
            status = 'low'
            can_download = True
            message = '磁盘空间略低于推荐安全余量，下载后剩余空间将较紧张'
        else:
            status = 'ok'
            can_download = True
            message = '磁盘空间充足，可安全下载'

        return {
            'anchor': str(anchor),
            'total': disk_total,
            'used': disk_used,
            'free': disk_free,
            'active_reserved': active_reserved,
            'effective_free': effective_free,
            'total_model_bytes': total_bytes,
            'existing_files': existing_files,
            'existing_valid_bytes': existing_valid_bytes,
            'partial_bytes': partial_bytes,
            'remaining_transfer_bytes': remaining_transfer_bytes,
            'remaining_download_bytes': remaining_download_bytes,
            'safety_margin': safety_margin,
            'required_bytes': required_bytes,
            'projected_free': projected_free,
            'status': status,
            'can_download': can_download,
            'message': message,
        }

    def _fetch_remote_config_fp(self, files, token='', runtime_proxies=None):
        cfg_file = next((f for f in files if f['path'] == 'config.json' and int(f.get('size') or 0) <= 1024 * 1024), None)
        if not cfg_file:
            return {'canonical_sha256': '', 'arch_sig': {}, 'model_type': '', 'architectures': []}
        for url in [cfg_file['url']] + ([cfg_file['fallback_url']] if cfg_file.get('fallback_url') else []):
            try:
                data, _, _ = self._fetch_json(url, token=token, timeout=12, runtime_proxies=runtime_proxies)
                if isinstance(data, dict):
                    return config_fingerprint(data)
            except Exception:
                continue
        return {'canonical_sha256': '', 'arch_sig': {}, 'model_type': '', 'architectures': []}

    def _local_weights_index(self):
        """Scan subdirectories under weights_dir for duplicate matching and candidate hints."""
        root = self.weights_dir
        if not root.is_dir():
            return []
        entries = []
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return []
        for entry in children:
            if not entry.is_dir() or entry.name.startswith('.'):
                continue
            cfg_data = None
            cfg_path = entry / 'config.json'
            if cfg_path.is_file():
                try:
                    raw = cfg_path.read_bytes()
                    if len(raw) <= 1024 * 1024:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            cfg_data = parsed
                except (OSError, ValueError, UnicodeError):
                    pass
            cfg_fp = config_fingerprint(cfg_data) if cfg_data is not None else {
                'canonical_sha256': '', 'arch_sig': {}, 'model_type': '', 'architectures': []
            }
            scan = _scan_weight_files(entry)
            repo_id, hub_links = _infer_hub_links(entry, cfg_data, entry.name)
            entries.append({
                'path': str(entry.resolve(strict=False)),
                'dir_name': entry.name,
                'norm_key': normalize_model_key(entry.name),
                'repo_id': repo_id,
                'hub_links': hub_links,
                'cfg_fp': cfg_fp,
                'scan': scan,
            })
        return entries

    @staticmethod
    def _arch_sig_matches(a, b):
        if not a or not b:
            return False
        if not a.get('model_type') or a.get('model_type') != b.get('model_type'):
            return False
        if a.get('architectures') and b.get('architectures') and a['architectures'] != b['architectures']:
            return False
        if a.get('quant') != b.get('quant'):
            return False
        if a.get('dtype') and b.get('dtype') and a['dtype'] != b['dtype']:
            return False
        compared = 0
        for key in ('hidden_size', 'num_hidden_layers', 'vocab_size', 'num_attention_heads', 'intermediate_size'):
            va, vb = a.get(key), b.get(key)
            if va is not None and vb is not None:
                compared += 1
                if va != vb:
                    return False
        return compared >= 2

    def find_local_duplicates(self, repo_id, files, remote_config_fp=None, target_dir=''):
        """Compare a remote model manifest and config against existing /data/weights/* directories."""
        remote_config_fp = remote_config_fp or {'canonical_sha256': '', 'arch_sig': {}, 'model_type': '', 'architectures': []}
        remote_weight_pairs = {
            (f['path'].rsplit('/', 1)[-1], int(f.get('size') or 0))
            for f in (files or [])
            if any(f['path'].lower().endswith(ext) for ext in WEIGHT_FILE_EXTS) and int(f.get('size') or 0) > 0
        }
        remote_model_leaf = repo_id.split('/', 1)[1] if '/' in (repo_id or '') else (repo_id or '')
        remote_norm_key = normalize_model_key(remote_model_leaf)
        target_norm = str(pathlib.Path(target_dir).resolve(strict=False)) if target_dir else ''

        matches = []
        for item in self._local_weights_index():
            reasons = []
            exact = False
            local_scan = item['scan']
            local_cfg_fp = item['cfg_fp']
            is_complete = (local_scan['status'] == 'ok')
            local_pairs = {(p.rsplit('/', 1)[-1], sz) for p, sz in local_scan['files']}

            if repo_id and item['repo_id']:
                local_leaf = normalize_model_key(item['repo_id'].split('/', 1)[1]) if '/' in item['repo_id'] else ''
                if item['repo_id'].lower() == repo_id.lower():
                    exact = True
                    reasons.append(f"关联同一仓库（{item['repo_id']}）")
                elif remote_norm_key and local_leaf and local_leaf != remote_norm_key:
                    # Explicitly different model variants (e.g. Base vs Instruct sharing shard layout).
                    continue

            file_strong_match = False
            if remote_weight_pairs and local_pairs:
                hit_count = len(remote_weight_pairs & local_pairs)
                if hit_count > 0:
                    ratio = hit_count / len(remote_weight_pairs)
                    if hit_count == len(remote_weight_pairs) or ratio >= 0.8:
                        file_strong_match = True
                        reasons.append(f'模型权重文件与大小一致（{hit_count}/{len(remote_weight_pairs)} 个文件）')
                    else:
                        reasons.append(f'存在 {hit_count}/{len(remote_weight_pairs)} 个相同权重文件')

            remote_sha = remote_config_fp.get('canonical_sha256') or ''
            local_sha = local_cfg_fp.get('canonical_sha256') or ''
            config_exact = bool(remote_sha and local_sha and remote_sha == local_sha)
            if config_exact:
                if is_complete or reasons or (remote_norm_key and item['norm_key'] == remote_norm_key):
                    exact = True
                reasons.append('config.json 内容完全一致')
            elif self._arch_sig_matches(remote_config_fp.get('arch_sig'), local_cfg_fp.get('arch_sig')):
                same_count = bool(remote_weight_pairs and len(local_pairs) == len(remote_weight_pairs))
                same_name = bool(remote_norm_key and item['norm_key'] == remote_norm_key)
                if same_count or same_name:
                    reasons.append(f"模型架构与量化配置一致（{local_cfg_fp.get('model_type')}）")

            if file_strong_match and (config_exact or (remote_norm_key and item['norm_key'] == remote_norm_key) or not remote_sha):
                exact = True

            if remote_norm_key and item['norm_key'] == remote_norm_key:
                # Only treat name match as a duplicate if config doesn't contradict model_type/quantization
                r_type = remote_config_fp.get('model_type') or ''
                l_type = local_cfg_fp.get('model_type') or ''
                r_quant = (remote_config_fp.get('arch_sig') or {}).get('quant') or {}
                l_quant = (local_cfg_fp.get('arch_sig') or {}).get('quant') or {}
                if (not r_type or not l_type or r_type == l_type) and (not r_quant or not l_quant or r_quant == l_quant):
                    if not any('目录名' in r for r in reasons):
                        reasons.append(f"目录名归一化匹配（{item['dir_name']}）")
                    if is_complete and local_sha and (not remote_sha or local_sha == remote_sha):
                        exact = True

            if not reasons:
                continue

            is_same_target = bool(target_norm and item['path'] == target_norm)
            matches.append({
                'path': item['path'],
                'dir_name': item['dir_name'],
                'repo_id': item['repo_id'],
                'hub_links': item['hub_links'],
                'match_level': 'exact' if exact else 'similar',
                'is_complete': is_complete,
                'is_same_target': is_same_target,
                'weight_files_status': local_scan['status'],
                'missing_reason': local_scan['missing_reason'],
                'weight_file_count': len(local_scan['files']),
                'total_bytes': sum(sz for _, sz in local_scan['files']),
                'reasons': reasons,
                'can_resume_here': (not is_complete) and (not is_same_target),
            })

        matches.sort(key=lambda m: (
            0 if (m['match_level'] == 'exact' and m['is_complete']) else
            1 if m['match_level'] == 'exact' else 2,
            0 if m['is_same_target'] else 1,
            -m['total_bytes'],
            m['path'],
        ))
        return matches

    def assess_path(self, user, target_dir, files, repo_id='', config_sha256='', config_arch_sig=None):
        """Instant local path validation, disk check, and duplicate check without remote hub calls."""
        validated = self.validate_target_dir(user, target_dir)
        sanitized_files = []
        for item in (files or []):
            if not isinstance(item, dict):
                continue
            rel = _sanitize_rel_path(str(item.get('path') or ''))
            if not rel:
                continue
            sanitized_files.append({
                'path': rel,
                'size': max(0, int(item.get('size') or 0)),
            })
        disk = self.assess_disk(validated, sanitized_files)
        remote_fp = {
            'canonical_sha256': str(config_sha256 or ''),
            'arch_sig': config_arch_sig if isinstance(config_arch_sig, dict) else {},
            'model_type': str((config_arch_sig or {}).get('model_type') or '') if isinstance(config_arch_sig, dict) else '',
            'architectures': (config_arch_sig or {}).get('architectures') or [] if isinstance(config_arch_sig, dict) else [],
        }
        duplicates = self.find_local_duplicates(repo_id, sanitized_files, remote_fp, validated) if (repo_id or sanitized_files) else []
        has_blocking_duplicate = any(
            d['match_level'] == 'exact' and d['is_complete'] and not d['is_same_target']
            for d in duplicates
        )
        return {
            'target_dir': validated,
            'target_exists': pathlib.Path(validated).is_dir(),
            'disk': disk,
            'locations': self.storage_locations(user),
            'local_statuses': {f['path']: f.get('local_status', 'missing') for f in sanitized_files},
            'duplicates': duplicates,
            'has_blocking_duplicate': has_blocking_duplicate,
        }

    # ---------- Hub Search & Manifest Resolution ----------

    def _search_hf(self, query, endpoint, token='', runtime_proxies=None):
        url = (f'{endpoint}/api/models?search={urllib.parse.quote(query)}'
               f'&sort=downloads&direction=-1&limit=8')
        data, _, _ = self._fetch_json(url, token=token, timeout=12, runtime_proxies=runtime_proxies)
        items = []
        for entry in (data if isinstance(data, list) else []):
            repo_id = entry.get('id') or entry.get('modelId') or ''
            if '/' not in repo_id:
                continue
            items.append({
                'source': 'huggingface',
                'endpoint': endpoint,
                'repo_id': repo_id,
                'downloads': int(entry.get('downloads') or 0),
                'likes': int(entry.get('likes') or 0),
                'url': f'{endpoint}/{repo_id}',
            })
        return items

    def _search_ms(self, query, endpoint, token='', runtime_proxies=None):
        url = (f'{endpoint}/api/v1/models?Name={urllib.parse.quote(query)}'
               f'&PageSize=8&PageNumber=1')
        data, _, _ = self._fetch_json(url, token=token, timeout=12, runtime_proxies=runtime_proxies)
        payload = data.get('Data') if isinstance(data, dict) else data
        models = []
        if isinstance(payload, dict):
            models = payload.get('Model') or payload.get('Models') or payload.get('models') or []
        elif isinstance(payload, list):
            models = payload
        items = []
        for entry in models:
            if not isinstance(entry, dict):
                continue
            path = entry.get('Path') or ''
            name = entry.get('Name') or ''
            repo_id = f'{path}/{name}' if (path and name and '/' not in name) else (entry.get('ModelId') or name)
            if '/' not in repo_id:
                continue
            items.append({
                'source': 'modelscope',
                'endpoint': endpoint,
                'repo_id': repo_id,
                'downloads': int(entry.get('Downloads') or entry.get('DownloadCount') or 0),
                'likes': int(entry.get('Stars') or entry.get('StarCount') or 0),
                'url': f'{endpoint}/models/{repo_id}',
            })
        return items

    def _list_hf_files(self, endpoint, repo_id, revision='', subpath=None, single_file=None, token='', runtime_proxies=None):
        rev = revision or 'main'
        gated = False
        try:
            info, _, _ = self._fetch_json(
                f'{endpoint}/api/models/{repo_id}', token=token, timeout=15, runtime_proxies=runtime_proxies
            )
            if isinstance(info, dict):
                gated = bool(info.get('gated'))
                if not revision and info.get('default_branch'):
                    rev = str(info['default_branch'])
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ValueError('该 HuggingFace 模型为私有或受限（Gated）仓库，请提供有效的 HF Access Token 并先在官网同意协议')
            if e.code == 404:
                raise ValueError(f'在 HuggingFace 未找到模型仓库：{repo_id}')
        except Exception:
            pass

        tree_base = f'{endpoint}/api/models/{repo_id}/tree/{urllib.parse.quote(rev, safe="")}'
        if subpath:
            tree_base += '/' + urllib.parse.quote(subpath, safe='/')
        next_url = tree_base + '?recursive=true'

        raw_entries = []
        pages = 0
        while next_url and pages < MAX_MANIFEST_PAGES:
            pages += 1
            try:
                data, headers, _ = self._fetch_json(next_url, token=token, timeout=25, runtime_proxies=runtime_proxies)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise ValueError('访问 HuggingFace 仓库被拒绝（401/403），请检查 HF Access Token 或模型访问权限')
                if e.code == 404:
                    raise ValueError(f'HuggingFace 仓库或分支不存在：{repo_id}@{rev}')
                raise ValueError(f'请求 HuggingFace 文件列表失败：HTTP {e.code}')
            if not isinstance(data, list):
                raise ValueError('HuggingFace 返回的文件列表格式异常')
            raw_entries.extend(data)
            if len(raw_entries) >= MAX_MANIFEST_FILES:
                break
            nxt = _parse_link_next(headers.get('Link'))
            next_url = urllib.parse.urljoin(next_url, nxt) if nxt else None

        files = []
        for item in raw_entries:
            if not isinstance(item, dict) or item.get('type') != 'file':
                continue
            rel = _sanitize_rel_path(item.get('path') or '')
            if not rel:
                continue
            if single_file and rel != single_file:
                continue
            lfs = item.get('lfs') if isinstance(item.get('lfs'), dict) else None
            size = int((lfs.get('size') if lfs else item.get('size')) or 0)
            sha256 = _normalize_sha256(lfs.get('oid')) if lfs else None
            git_oid = None if lfs else _normalize_git_oid(item.get('oid'))
            url = f'{endpoint}/{repo_id}/resolve/{urllib.parse.quote(rev, safe="")}/{urllib.parse.quote(rel, safe="/")}'
            files.append({
                'path': rel,
                'size': size,
                'sha256': sha256,
                'git_oid': git_oid,
                'is_lfs': bool(lfs),
                'url': url,
                'fallback_url': None,
            })

        if single_file and not files:
            url = f'{endpoint}/{repo_id}/resolve/{urllib.parse.quote(rev, safe="")}/{urllib.parse.quote(single_file, safe="/")}'
            files.append({
                'path': single_file,
                'size': 0,
                'sha256': None,
                'git_oid': None,
                'is_lfs': True,
                'url': url,
                'fallback_url': None,
            })

        if not files:
            raise ValueError(f'仓库 {repo_id}@{rev} 中未发现可下载文件')
        return rev, gated, files

    def _list_ms_files(self, endpoint, repo_id, revision='', subpath=None, single_file=None, token='', runtime_proxies=None):
        revs_to_try = [revision] if revision else ['master', 'main']
        last_err = None
        chosen_rev = revs_to_try[0]
        raw_files = None

        for rev in revs_to_try:
            params = {'Revision': rev, 'Recursive': 'True'}
            if subpath:
                params['Root'] = subpath
            url = f'{endpoint}/api/v1/models/{repo_id}/repo/files?' + urllib.parse.urlencode(params)
            try:
                data, _, _ = self._fetch_json(url, token=token, timeout=25, runtime_proxies=runtime_proxies)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise ValueError('访问 ModelScope 仓库被拒绝（401/403），请提供有效的 ModelScope Access Token')
                last_err = ValueError(f'在 ModelScope 未找到模型或分支：{repo_id}@{rev}（HTTP {e.code}）')
                continue
            if isinstance(data, dict):
                code = data.get('Code')
                if code is not None and int(code) != 200:
                    msg = data.get('Message') or f'Code {code}'
                    last_err = ValueError(f'ModelScope 接口返回错误（{repo_id}@{rev}）：{msg}')
                    continue
                payload = data.get('Data')
                if isinstance(payload, dict) and isinstance(payload.get('Files'), list):
                    raw_files = payload['Files']
                    chosen_rev = rev
                    break
                if isinstance(payload, list):
                    raw_files = payload
                    chosen_rev = rev
                    break
            elif isinstance(data, list):
                raw_files = data
                chosen_rev = rev
                break
            last_err = ValueError('ModelScope 返回的文件列表格式异常')

        if raw_files is None:
            raise last_err or ValueError(f'无法获取 ModelScope 仓库文件列表：{repo_id}')

        files = []
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            entry_type = (item.get('Type') or '').lower()
            if entry_type == 'tree':
                continue
            rel = _sanitize_rel_path(item.get('Path') or item.get('Name') or '')
            if not rel:
                continue
            if single_file and rel != single_file:
                continue
            size = int(item.get('Size') or 0)
            sha256 = _normalize_sha256(item.get('Sha256') or item.get('sha256'))
            is_lfs = bool(item.get('IsLFS')) or size >= 10 * 1024 * 1024
            api_url = (
                f'{endpoint}/api/v1/models/{repo_id}/repo?'
                + urllib.parse.urlencode({'Revision': chosen_rev, 'FilePath': rel})
            )
            resolve_url = (
                f'{endpoint}/models/{repo_id}/resolve/'
                f'{urllib.parse.quote(chosen_rev, safe="")}/{urllib.parse.quote(rel, safe="/")}'
            )
            files.append({
                'path': rel,
                'size': size,
                'sha256': sha256,
                'git_oid': None,
                'is_lfs': is_lfs,
                'url': api_url,
                'fallback_url': resolve_url,
            })

        if single_file and not files:
            api_url = (
                f'{endpoint}/api/v1/models/{repo_id}/repo?'
                + urllib.parse.urlencode({'Revision': chosen_rev, 'FilePath': single_file})
            )
            resolve_url = (
                f'{endpoint}/models/{repo_id}/resolve/'
                f'{urllib.parse.quote(chosen_rev, safe="")}/{urllib.parse.quote(single_file, safe="/")}'
            )
            files.append({
                'path': single_file,
                'size': 0,
                'sha256': None,
                'git_oid': None,
                'is_lfs': True,
                'url': api_url,
                'fallback_url': resolve_url,
            })

        if not files:
            raise ValueError(f'ModelScope 仓库 {repo_id}@{chosen_rev} 中未发现可下载文件')
        return chosen_rev, False, files

    def _probe_download(self, files, token='', runtime_proxies=None):
        """Probe largest file with Range: bytes=0-0 to verify reachability, auth, size and Range support."""
        probe_target = max(files, key=lambda f: f.get('size', 0))
        supports_range = False
        used_proxy = None
        final_host = ''
        last_err = None

        urls = [probe_target['url']] + ([probe_target['fallback_url']] if probe_target.get('fallback_url') else [])
        for url in urls:
            try:
                resp, used_proxy = self._open_url(
                    url,
                    method='GET',
                    headers={'Range': 'bytes=0-0'},
                    timeout=15,
                    token=token,
                    runtime_proxies=runtime_proxies,
                )
                with resp:
                    status = resp.status
                    accept_ranges = (resp.headers.get('Accept-Ranges') or '').lower()
                    content_range = resp.headers.get('Content-Range') or ''
                    supports_range = (status == 206) or ('bytes' in accept_ranges) or content_range.startswith('bytes ')
                    final_host = (urllib.parse.urlsplit(resp.geturl()).hostname or '')
                    if probe_target['size'] == 0:
                        if '/' in content_range:
                            total_str = content_range.rsplit('/', 1)[-1].strip()
                            if total_str.isdigit():
                                probe_target['size'] = int(total_str)
                        else:
                            cl = (resp.headers.get('Content-Length') or '').strip()
                            if cl.isdigit():
                                probe_target['size'] = int(cl)
                    if not probe_target.get('sha256'):
                        linked_etag = _normalize_sha256(resp.headers.get('X-Linked-ETag') or resp.headers.get('ETag'))
                        if linked_etag:
                            probe_target['sha256'] = linked_etag
                    resp.read(1)
                last_err = None
                break
            except urllib.error.HTTPError as e:
                code = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if code in (401, 403):
                    raise ValueError('下载链接鉴权失败（HTTP 401/403），该模型可能需要访问令牌或在官网签署许可协议')
                if code == 416:
                    supports_range = True
                    last_err = None
                    break
                last_err = e
            except Exception as e:
                last_err = e

        if last_err is not None:
            raise ValueError(f'探测下载链接失败：{last_err}')

        active_proxies = [p for p in (runtime_proxies or []) if p.get('url')]
        if len(active_proxies) > 1:
            via = f'{len(active_proxies)} 代理并行出口'
        elif active_proxies or (used_proxy and used_proxy.lower() != 'direct'):
            via = '经代理'
        else:
            via = '直连'
        if supports_range:
            method = f'HTTP Range 多线程分片直连 · 自动断点续传（{via}）'
        else:
            method = f'多文件并发流式直连 · 自动重试（{via}）'
        return {
            'supports_range': supports_range,
            'download_method': method,
            'resolved_host': final_host,
            'via_proxy': bool(active_proxies or (used_proxy and used_proxy.lower() != 'direct')),
        }

    def resolve(self, user, query, source='auto', revision='', endpoint='', target_dir='', token='',
                proxy_ids=None, extra_proxies=None, save_proxies=False):
        """Resolve a user URL/name into either search candidates or a full download plan."""
        parsed = parse_source(query, source=source, revision=revision, endpoint=endpoint,
                              allow_unsafe=self.allow_unsafe_endpoints)
        runtime_proxies = self._resolve_job_proxies(
            user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_proxies=save_proxies
        )

        default_hf = (os.environ.get('GPU_MANAGER_HF_ENDPOINT')
                      or os.environ.get('HF_ENDPOINT')
                      or DEFAULT_HF_ENDPOINT).strip().rstrip('/')
        default_ms = (os.environ.get('GPU_MANAGER_MS_ENDPOINT')
                      or os.environ.get('MODELSCOPE_ENDPOINT')
                      or DEFAULT_MS_ENDPOINT).strip().rstrip('/')

        if parsed['mode'] == 'search':
            candidates = []
            errors = []
            search_sources = (
                [('modelscope', parsed['endpoint'] or default_ms), ('huggingface', default_hf)]
                if parsed['source'] == 'auto'
                else [(parsed['source'], parsed['endpoint'] or (default_ms if parsed['source'] == 'modelscope' else default_hf))]
            )
            for src_name, ep in search_sources:
                tok = self._resolve_token(src_name, token)
                try:
                    if src_name == 'modelscope':
                        candidates.extend(self._search_ms(parsed['query'], ep, tok, runtime_proxies=runtime_proxies))
                    else:
                        candidates.extend(self._search_hf(parsed['query'], ep, tok, runtime_proxies=runtime_proxies))
                except Exception as e:
                    errors.append(f'{src_name}: {e}')
            candidates.sort(key=lambda c: -c.get('downloads', 0))
            if not candidates and errors:
                raise ValueError('搜索模型失败：' + '；'.join(errors))
            local_index = self._local_weights_index()
            for c in candidates:
                rid = (c.get('repo_id') or '').lower()
                leaf_key = normalize_model_key(c['repo_id'].split('/', 1)[1]) if '/' in (c.get('repo_id') or '') else ''
                c['local_matches'] = [
                    {'path': loc['path'], 'is_complete': loc['scan']['status'] == 'ok'}
                    for loc in local_index
                    if (loc['repo_id'] and loc['repo_id'].lower() == rid)
                    or (leaf_key and loc['norm_key'] == leaf_key)
                ][:3]
            return {
                'mode': 'candidates',
                'query': parsed['query'],
                'candidates': candidates[:12],
                'errors': errors,
                'network': self.network_status(user),
            }

        repo_id = parsed['repo_id']
        attempts = []
        if parsed['source'] == 'auto':
            attempts = [
                ('modelscope', default_ms),
                ('huggingface', default_hf),
            ]
        else:
            attempts = [(parsed['source'], parsed['endpoint'])]

        resolved_source = None
        resolved_ep = None
        resolved_rev = None
        gated = False
        files = None
        attempt_errors = []

        for src_name, ep in attempts:
            tok = self._resolve_token(src_name, token)
            try:
                if src_name == 'modelscope':
                    resolved_rev, gated, files = self._list_ms_files(
                        ep, repo_id, parsed['revision'], parsed['subpath'], parsed['single_file'], tok,
                        runtime_proxies=runtime_proxies,
                    )
                else:
                    resolved_rev, gated, files = self._list_hf_files(
                        ep, repo_id, parsed['revision'], parsed['subpath'], parsed['single_file'], tok,
                        runtime_proxies=runtime_proxies,
                    )
                resolved_source = src_name
                resolved_ep = ep
                break
            except Exception as e:
                attempt_errors.append(f'{src_name}: {e}')

        if files is None:
            raise ValueError('无法解析模型仓库：' + '；'.join(attempt_errors))

        tok = self._resolve_token(resolved_source, token)
        probe_info = self._probe_download(files, token=tok, runtime_proxies=runtime_proxies)
        remote_cfg_fp = self._fetch_remote_config_fp(files, token=tok, runtime_proxies=runtime_proxies)

        files.sort(key=lambda f: (-f.get('size', 0), f['path']))
        suggested_dir = str((self.weights_dir / _safe_folder_name(repo_id)).resolve(strict=False))
        final_target = self.validate_target_dir(user, target_dir) if (target_dir or '').strip() else suggested_dir

        disk = self.assess_disk(final_target, files)
        duplicates = self.find_local_duplicates(repo_id, files, remote_cfg_fp, final_target)
        has_blocking_duplicate = any(
            d['match_level'] == 'exact' and d['is_complete'] and not d['is_same_target']
            for d in duplicates
        )
        total_bytes = sum(f['size'] for f in files)
        sha256_count = sum(1 for f in files if f.get('sha256'))
        git_oid_count = sum(1 for f in files if f.get('git_oid'))
        lfs_count = sum(1 for f in files if f.get('is_lfs'))
        active_proxy_count = len([p for p in runtime_proxies if p.get('url')])
        suggested_threads = min(MAX_THREADS, max(DEFAULT_THREADS, 8 * max(1, active_proxy_count)))

        return {
            'mode': 'resolved',
            'source': resolved_source,
            'endpoint': resolved_ep,
            'repo_id': repo_id,
            'revision': resolved_rev,
            'subpath': parsed['subpath'],
            'single_file': parsed['single_file'],
            'model_name': _safe_folder_name(repo_id),
            'gated': gated,
            'supports_range': probe_info['supports_range'],
            'download_method': probe_info['download_method'],
            'resolved_host': probe_info['resolved_host'],
            'file_count': len(files),
            'lfs_count': lfs_count,
            'sha256_count': sha256_count,
            'git_oid_count': git_oid_count,
            'total_bytes': total_bytes,
            'target_dir': final_target,
            'suggested_dir': suggested_dir,
            'target_exists': pathlib.Path(final_target).is_dir(),
            'config_sha256': remote_cfg_fp.get('canonical_sha256', ''),
            'config_arch_sig': remote_cfg_fp.get('arch_sig', {}),
            'duplicates': duplicates,
            'has_blocking_duplicate': has_blocking_duplicate,
            'disk': disk,
            'locations': self.storage_locations(user),
            'network': self.network_status(user),
            'active_proxies': [{'id': p['id'], 'label': p['label'], 'redacted_url': p['redacted_url']} for p in runtime_proxies],
            'suggested_threads': suggested_threads,
            'files': files,
        }

    # ---------- Job CRUD & Visibility ----------

    def _can_view(self, user, row):
        return True

    def _can_control(self, user, row):
        return user['role'] in ('admin', 'initial_admin') or row['owner'] == user['id']

    def _format_job(self, row, include_files=True):
        jid = row['id']
        rt = self._runtime.get(jid)
        downloaded_bytes = int(row['downloaded_bytes'])
        total_bytes = int(row['total_bytes'])
        speed_bps = 0.0
        proxy_stats = []
        if rt:
            with rt['lock']:
                downloaded_bytes = rt['downloaded_bytes']
                speed_bps = self._compute_speed(rt)
            if rt.get('proxy_pool'):
                proxy_stats = rt['proxy_pool'].snapshot()

        remaining = max(0, total_bytes - downloaded_bytes)
        eta_seconds = int(remaining / speed_bps) if (speed_bps > 1 and row['status'] == 'downloading') else None
        progress = (100.0 * downloaded_bytes / total_bytes) if total_bytes > 0 else (
            100.0 if row['status'] == 'completed' else 0.0
        )

        try:
            verification = json.loads(row['verification_json'])
        except ValueError:
            verification = {}

        item = {
            'id': jid,
            'owner': row['owner'],
            'source': row['source'],
            'endpoint': row['endpoint'],
            'repo_id': row['repo_id'],
            'revision': row['revision'],
            'target_dir': row['target_dir'],
            'status': row['status'],
            'threads': int(row['threads']),
            'total_files': int(row['total_files']),
            'completed_files': int(row['completed_files']),
            'verified_files': int(row['verified_files']),
            'skipped_files': int(row['skipped_files']),
            'total_bytes': total_bytes,
            'downloaded_bytes': min(downloaded_bytes, total_bytes) if total_bytes > 0 else downloaded_bytes,
            'progress': round(min(100.0, max(0.0, progress)), 2),
            'speed_bps': round(speed_bps, 1),
            'eta_seconds': eta_seconds,
            'download_method': row['download_method'],
            'supports_range': bool(row['supports_range']),
            'proxy_stats': proxy_stats,
            'verification': verification,
            'error': row['error'],
            'created': row['created'],
            'started': row['started'],
            'updated': row['updated'],
            'finished': row['finished'],
        }
        if include_files:
            try:
                files = json.loads(row['files_json'])
            except ValueError:
                files = []
            if rt:
                with rt['lock']:
                    file_progress = dict(rt['file_bytes'])
                for f in files:
                    if f['path'] in file_progress:
                        f['downloaded'] = file_progress[f['path']]
            item['files'] = files
        return item

    def _compute_speed(self, rt):
        now = time.monotonic()
        samples = rt['speed_samples']
        while samples and now - samples[0][0] > 5.0:
            samples.popleft()
        if len(samples) < 2:
            return 0.0
        dt = samples[-1][0] - samples[0][0]
        if dt <= 0.05:
            return 0.0
        db = samples[-1][1] - samples[0][1]
        return max(0.0, db / dt)

    def list_jobs(self, user):
        with self.store.lock:
            rows = self.store.db.execute(
                'SELECT * FROM weight_downloads ORDER BY created DESC LIMIT 100'
            ).fetchall()
        visible = []
        for r in rows:
            d = dict(r)
            if self._can_view(user, d):
                formatted = self._format_job(d, include_files=True)
                formatted['can_control'] = self._can_control(user, d)
                visible.append(formatted)
        return {
            'downloads': visible,
            'weights_dir': str(self.weights_dir),
            'locations': self.storage_locations(user),
            'network': self.network_status(user),
        }

    def get_job(self, user, job_id):
        with self.store.lock:
            r = self.store.db.execute('SELECT * FROM weight_downloads WHERE id=?', (job_id,)).fetchone()
        if not r:
            raise ValueError('下载任务不存在')
        d = dict(r)
        if not self._can_view(user, d):
            raise ValueError('无权查看该下载任务')
        formatted = self._format_job(d, include_files=True)
        formatted['can_control'] = self._can_control(user, d)
        return formatted

    def _load_job_row(self, job_id):
        with self.store.lock:
            r = self.store.db.execute('SELECT * FROM weight_downloads WHERE id=?', (job_id,)).fetchone()
            return dict(r) if r else None

    def _save_job_fields(self, job_id, **fields):
        if not fields:
            return
        fields['updated'] = self.now_fn()
        cols = ', '.join(f'{k}=?' for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.store.lock, self.store.db:
            self.store.db.execute(f'UPDATE weight_downloads SET {cols} WHERE id=?', vals)

    # ---------- Start / Control ----------

    def start(self, user, body):
        query = str(body.get('query') or body.get('repo_id') or '').strip()
        source = str(body.get('source') or 'auto').strip()
        revision = str(body.get('revision') or '').strip()
        endpoint = str(body.get('endpoint') or '').strip()
        target_dir = str(body.get('target_dir') or '').strip()
        token = str(body.get('token') or '').strip()
        proxy_ids = body.get('proxy_ids') if isinstance(body.get('proxy_ids'), list) else None
        extra_proxies = body.get('extra_proxies')
        save_proxies = bool(body.get('save_proxies', True))
        try:
            threads = int(body.get('threads', DEFAULT_THREADS))
        except (TypeError, ValueError):
            raise ValueError('并发线程数必须为整数')
        threads = max(1, min(MAX_THREADS, threads))

        runtime_proxies = self._resolve_job_proxies(
            user=user, proxy_ids=proxy_ids, extra_proxies=extra_proxies, save_proxies=save_proxies,
        )
        effective_proxy_ids = [p['id'] for p in runtime_proxies if not str(p['id']).startswith('adhoc:')]

        plan = self.resolve(
            user, query=query, source=source, revision=revision,
            endpoint=endpoint, target_dir=target_dir, token=token,
            proxy_ids=effective_proxy_ids if (proxy_ids is not None or (extra_proxies and save_proxies)) else None,
            extra_proxies=extra_proxies if not save_proxies else None,
            save_proxies=False,
        )
        if plan['mode'] != 'resolved':
            raise ValueError('请先从候选列表中选择具体的模型仓库后再开始下载')
        if not plan['disk']['can_download']:
            raise ValueError(plan['disk']['message'])
        if plan.get('has_blocking_duplicate') and not bool(body.get('allow_duplicate', False)):
            dup = next(d for d in plan['duplicates'] if d['match_level'] == 'exact' and d['is_complete'] and not d['is_same_target'])
            raise ValueError(
                f"检测到本地已存在完整重复权重：{dup['path']}（{'；'.join(dup['reasons'])}）。"
                f"为避免重复下载已拦截，如需另存副本请勾选确认重复下载。"
            )

        resolved_target = plan['target_dir']
        with self.lock:
            with self.store.lock:
                conflict = self.store.db.execute(
                    "SELECT id, repo_id FROM weight_downloads WHERE target_dir=? AND status IN ('queued','downloading','verifying')",
                    (resolved_target,),
                ).fetchone()
            if conflict:
                raise ValueError(f"目标路径 {resolved_target} 已有进行中的下载任务（{conflict['repo_id']}）")

            jid = uuid.uuid4().hex
            now = self.now_fn()
            manifest_files = []
            for f in plan['files']:
                manifest_files.append({
                    'path': f['path'],
                    'size': int(f['size']),
                    'sha256': f.get('sha256'),
                    'git_oid': f.get('git_oid'),
                    'is_lfs': bool(f.get('is_lfs')),
                    'url': f['url'],
                    'fallback_url': f.get('fallback_url'),
                    'status': 'pending',
                    'downloaded': 0,
                    'verified': False,
                    'verify_method': '',
                    'skipped': False,
                    'error': '',
                })

            verification = {'status': 'pending', 'message': '等待下载完成后自动校验'}
            with self.store.lock, self.store.db:
                self.store.db.execute(
                    '''INSERT INTO weight_downloads VALUES(
                        ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                    )''',
                    (
                        jid, user['id'], plan['source'], plan['endpoint'],
                        plan['repo_id'], plan['revision'], resolved_target,
                        'queued', threads, len(manifest_files), 0, 0, 0,
                        int(plan['total_bytes']), 0, plan['download_method'],
                        1 if plan['supports_range'] else 0,
                        json.dumps(verification, ensure_ascii=False),
                        json.dumps(manifest_files, ensure_ascii=False),
                        '', now, None, now, None,
                    ),
                )
            if token:
                self._tokens[jid] = token
            self._job_proxies[jid] = runtime_proxies
            if effective_proxy_ids:
                self._job_proxy_ids[jid] = effective_proxy_ids
            self.store.log(user['id'], 'weight_download_started', {
                'id': jid, 'source': plan['source'], 'repo_id': plan['repo_id'],
                'revision': plan['revision'], 'target_dir': resolved_target,
                'threads': threads, 'total_bytes': int(plan['total_bytes']),
                'proxies': [p['redacted_url'] for p in runtime_proxies],
            })
            self._schedule_next()
            return self.get_job(user, jid)

    def control(self, user, job_id, action, body=None):
        body = body or {}
        if action not in ('pause', 'resume', 'cancel', 'verify', 'remove'):
            raise ValueError('无效的下载操作')
        with self.lock:
            row = self._load_job_row(job_id)
            if not row:
                raise ValueError('下载任务不存在')
            if not self._can_control(user, row):
                raise ValueError('只能管理自己发起的下载任务')

            if action == 'pause':
                if row['status'] not in ('queued', 'downloading'):
                    raise ValueError('仅排队中或下载中的任务可以暂停')
                rt = self._runtime.get(job_id)
                if rt:
                    rt['pause'].set()
                else:
                    self._save_job_fields(job_id, status='paused', error='已暂停，可随时断点续传')
                self.store.log(user['id'], 'weight_download_paused', {'id': job_id, 'repo_id': row['repo_id']})
                return self.get_job(user, job_id)

            if action == 'cancel':
                cleanup = bool(body.get('cleanup', False))
                rt = self._runtime.get(job_id)
                if rt:
                    rt['cleanup'] = cleanup
                    rt['cancel'].set()
                else:
                    if cleanup:
                        self._cleanup_partials(row['target_dir'], json.loads(row['files_json']))
                    self._tokens.pop(job_id, None)
                    self._save_job_fields(job_id, status='cancelled', error='已取消下载', finished=self.now_fn())
                self.store.log(user['id'], 'weight_download_cancelled', {
                    'id': job_id, 'repo_id': row['repo_id'], 'cleanup': cleanup,
                })
                return self.get_job(user, job_id)

            if action == 'resume':
                if row['status'] not in ('paused', 'failed', 'cancelled'):
                    raise ValueError('仅暂停、失败或已取消的任务可以继续下载')
                # Re-check conflict & disk space before resuming.
                with self.store.lock:
                    conflict = self.store.db.execute(
                        "SELECT id FROM weight_downloads WHERE target_dir=? AND id!=? AND status IN ('queued','downloading','verifying')",
                        (row['target_dir'], job_id),
                    ).fetchone()
                if conflict:
                    raise ValueError('目标目录已有其他正在进行的下载任务')
                files = json.loads(row['files_json'])
                disk = self.assess_disk(row['target_dir'], [dict(f) for f in files], exclude_job_id=job_id)
                if not disk['can_download']:
                    raise ValueError(disk['message'])
                tok = str(body.get('token') or '').strip()
                if tok:
                    self._tokens[job_id] = tok
                if 'proxy_ids' in body or body.get('extra_proxies'):
                    pids = body.get('proxy_ids') if isinstance(body.get('proxy_ids'), list) else None
                    rp = self._resolve_job_proxies(
                        user=user,
                        proxy_ids=pids,
                        extra_proxies=body.get('extra_proxies'),
                        save_proxies=bool(body.get('save_proxies', True)),
                    )
                    self._job_proxies[job_id] = rp
                    self._job_proxy_ids[job_id] = [p['id'] for p in rp if not str(p['id']).startswith('adhoc:')]
                if 'threads' in body and body['threads'] is not None:
                    threads = max(1, min(MAX_THREADS, int(body['threads'])))
                    self._save_job_fields(job_id, threads=threads)
                for f in files:
                    if f.get('status') in ('failed', 'downloading', 'paused'):
                        f['status'] = 'pending'
                        f['error'] = ''
                self._save_job_fields(
                    job_id,
                    status='queued',
                    error='',
                    finished=None,
                    files_json=json.dumps(files, ensure_ascii=False),
                )
                self.store.log(user['id'], 'weight_download_resumed', {'id': job_id, 'repo_id': row['repo_id']})
                self._schedule_next()
                return self.get_job(user, job_id)

            if action == 'verify':
                if row['status'] in ('queued', 'downloading', 'verifying'):
                    raise ValueError('任务正在进行中，无法手动触发校验')
                files = json.loads(row['files_json'])
                verification, files, verified_count = self._run_full_verification(row['target_dir'], files)
                self._save_job_fields(
                    job_id,
                    verified_files=verified_count,
                    verification_json=json.dumps(verification, ensure_ascii=False),
                    files_json=json.dumps(files, ensure_ascii=False),
                )
                self.store.log(user['id'], 'weight_download_verified', {
                    'id': job_id, 'repo_id': row['repo_id'], 'status': verification['status'],
                })
                return self.get_job(user, job_id)

            if action == 'remove':
                if row['status'] in ACTIVE_STATUSES:
                    raise ValueError('请先暂停或取消进行中的任务后再移除记录')
                self._tokens.pop(job_id, None)
                with self.store.lock, self.store.db:
                    self.store.db.execute('DELETE FROM weight_downloads WHERE id=?', (job_id,))
                return {'ok': True, 'removed': job_id}

    def shutdown(self):
        """Pause all running downloads cleanly on server shutdown, preserving checkpoints."""
        self._shutdown.set()
        with self.lock:
            threads = []
            for rt in self._runtime.values():
                rt['pause'].set()
                if rt.get('thread'):
                    threads.append(rt['thread'])
        for t in threads:
            t.join(timeout=5)

    def _schedule_next(self):
        if self._shutdown.is_set():
            return
        with self.lock:
            running = sum(1 for rt in self._runtime.values() if rt.get('thread') and rt['thread'].is_alive())
            if running >= self.max_concurrent_jobs:
                return
            slots = self.max_concurrent_jobs - running
            with self.store.lock:
                queued = self.store.db.execute(
                    "SELECT id FROM weight_downloads WHERE status='queued' ORDER BY created ASC LIMIT ?",
                    (slots,),
                ).fetchall()
            for r in queued:
                jid = r['id']
                if jid in self._runtime:
                    continue
                rt = {
                    'pause': threading.Event(),
                    'cancel': threading.Event(),
                    'cleanup': False,
                    'lock': threading.Lock(),
                    'downloaded_bytes': 0,
                    'file_bytes': {},
                    'speed_samples': deque(),
                    'last_persist': 0.0,
                    'thread': None,
                }
                t = threading.Thread(target=self._run_job, args=(jid, rt), daemon=True, name=f'weight-dl-{jid[:8]}')
                rt['thread'] = t
                self._runtime[jid] = rt
                t.start()

    # ---------- Worker Execution ----------

    def _cleanup_partials(self, target_dir, files):
        root = pathlib.Path(target_dir)
        for f in files:
            dst = root.joinpath(*f['path'].split('/'))
            for suffix in ('.part', '.part.meta.json', '.part.meta.json.tmp'):
                p = dst.with_name(dst.name + suffix)
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
        marker = root / INCOMPLETE_MARKER
        try:
            if marker.exists():
                marker.unlink()
        except OSError:
            pass

    def _record_bytes(self, jid, rt, file_path, delta, file_total_written=None):
        now = time.monotonic()
        with rt['lock']:
            rt['downloaded_bytes'] += delta
            if file_total_written is not None:
                rt['file_bytes'][file_path] = file_total_written
            else:
                rt['file_bytes'][file_path] = rt['file_bytes'].get(file_path, 0) + delta
            rt['speed_samples'].append((now, rt['downloaded_bytes']))
            while rt['speed_samples'] and now - rt['speed_samples'][0][0] > 5.0:
                rt['speed_samples'].popleft()
            should_persist = (now - rt['last_persist']) >= 1.0
            if should_persist:
                rt['last_persist'] = now
                cur = rt['downloaded_bytes']
        if should_persist:
            self._save_job_fields(jid, downloaded_bytes=cur)

    def _set_file_bytes(self, rt, file_path, value):
        with rt['lock']:
            prev = rt['file_bytes'].get(file_path, 0)
            rt['file_bytes'][file_path] = value
            rt['downloaded_bytes'] += (value - prev)

    def _check_control(self, rt):
        if rt['cancel'].is_set():
            raise DownloadCancelled()
        if rt['pause'].is_set() or self._shutdown.is_set():
            raise DownloadPaused()

    def _run_job(self, jid, rt):
        row = self._load_job_row(jid)
        if not row:
            with self.lock:
                self._runtime.pop(jid, None)
            return

        target_dir = pathlib.Path(row['target_dir'])
        files = json.loads(row['files_json'])
        threads = max(1, min(MAX_THREADS, int(row['threads'])))
        supports_range = bool(row['supports_range'])
        source = row['source']
        token = self._resolve_token(source, self._tokens.get(jid, ''))
        runtime_proxies = self._job_proxies.get(jid)
        if runtime_proxies is None:
            saved_pids = self._job_proxy_ids.get(jid)
            runtime_proxies = self._resolve_job_proxies(proxy_ids=saved_pids)
        proxy_pool = MultiProxyPool(runtime_proxies, per_proxy_cap=8)
        rt['proxy_pool'] = proxy_pool

        marker_path = target_dir / INCOMPLETE_MARKER

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(
                json.dumps({'job_id': jid, 'repo_id': row['repo_id'], 'started': self.now_fn()}),
                encoding='utf-8',
            )
            self._save_job_fields(jid, status='downloading', started=row['started'] or self.now_fn(), error='')

            completed_files = 0
            verified_files = 0
            skipped_files = 0
            file_lock = threading.Lock()

            def persist_files():
                with file_lock:
                    with rt['lock']:
                        cur_bytes = rt['downloaded_bytes']
                    self._save_job_fields(
                        jid,
                        completed_files=completed_files,
                        verified_files=verified_files,
                        skipped_files=skipped_files,
                        downloaded_bytes=cur_bytes,
                        files_json=json.dumps(files, ensure_ascii=False),
                    )

            # First pass: verify and skip already-complete files on disk (instant resume).
            pending_files = []
            for f in files:
                self._check_control(rt)
                dst = target_dir.joinpath(*f['path'].split('/'))
                if dst.is_file():
                    ok, method, _ = _verify_file_content(
                        dst,
                        expected_size=f['size'] if f['size'] > 0 else None,
                        sha256=f.get('sha256'),
                        git_oid=f.get('git_oid'),
                        cancel_check=lambda: self._check_control(rt),
                    )
                    if ok:
                        actual_size = dst.stat().st_size
                        f.update(status='completed', downloaded=actual_size, verified=True,
                                 verify_method=method, skipped=True, error='')
                        self._set_file_bytes(rt, f['path'], actual_size)
                        completed_files += 1
                        verified_files += 1
                        skipped_files += 1
                        continue
                pending_files.append(f)
            persist_files()

            # Separate large files (multi-chunk Range accelerated) and smaller files (parallel file queue).
            large_files = [
                f for f in pending_files
                if supports_range and f['size'] >= self.segment_threshold and threads > 1
            ]
            small_files = [f for f in pending_files if f not in large_files]

            # Download small files concurrently first (gets config.json, tokenizer, index quickly).
            if small_files:
                small_workers = min(threads, max(1, len(small_files)))
                with concurrent.futures.ThreadPoolExecutor(max_workers=small_workers) as pool:
                    fut_map = {}
                    for idx, f in enumerate(small_files):
                        self._check_control(rt)
                        if idx > 0 and self.stagger_seconds > 0:
                            time.sleep(min(self.stagger_seconds, 0.2))
                        fut = pool.submit(
                            self._download_single_file_with_verify,
                            jid, rt, target_dir, f, token, supports_range,
                        )
                        fut_map[fut] = f
                    first_error = None
                    for fut in concurrent.futures.as_completed(fut_map):
                        f = fut_map[fut]
                        try:
                            method = fut.result()
                        except Exception as exc:
                            if first_error is None:
                                first_error = exc
                            for other in fut_map:
                                other.cancel()
                            if isinstance(exc, (DownloadPaused, DownloadCancelled)):
                                raise
                            continue
                        with file_lock:
                            actual = f['size'] or target_dir.joinpath(*f['path'].split('/')).stat().st_size
                            f.update(status='completed', downloaded=actual,
                                     verified=True, verify_method=method, error='')
                            completed_files += 1
                            verified_files += 1
                        persist_files()
                    if first_error is not None:
                        raise first_error

            # Download large files using all `threads` workers across HTTP Range segments.
            for f in large_files:
                self._check_control(rt)
                method = self._download_large_file_with_verify(
                    jid, rt, target_dir, f, token, threads
                )
                with file_lock:
                    f.update(status='completed', downloaded=f['size'], verified=True,
                             verify_method=method, error='')
                    completed_files += 1
                    verified_files += 1
                persist_files()

            # Post-download repository-level verification
            self._check_control(rt)
            self._save_job_fields(jid, status='verifying')
            verification, files, final_verified = self._run_full_verification(
                target_dir, files, skip_rehash_verified=True, cancel_check=lambda: self._check_control(rt)
            )
            if verification['status'] != 'passed':
                raise ValueError(verification['message'])

            # Persist hub source metadata for direct HF/MS badges, jump links, and fast dedup.
            try:
                hub_url = (
                    f"https://www.modelscope.cn/models/{row['repo_id']}"
                    if row['source'] == 'modelscope'
                    else f"https://huggingface.co/{row['repo_id']}"
                )
                (target_dir / SOURCE_META_FILE).write_text(
                    json.dumps({
                        'source': row['source'],
                        'endpoint': row['endpoint'],
                        'repo_id': row['repo_id'],
                        'revision': row['revision'],
                        'url': hub_url,
                        'downloaded_at': self.now_fn(),
                    }, ensure_ascii=False, indent=2),
                    encoding='utf-8',
                )
            except OSError:
                pass

            # Remove incomplete marker only after all files and repo-level checks pass.
            try:
                if marker_path.exists():
                    marker_path.unlink()
            except OSError:
                pass

            with rt['lock']:
                final_bytes = sum(int(f.get('size') or f.get('downloaded') or 0) for f in files)
                rt['downloaded_bytes'] = final_bytes

            self._save_job_fields(
                jid,
                status='completed',
                completed_files=len(files),
                verified_files=final_verified,
                skipped_files=skipped_files,
                downloaded_bytes=final_bytes,
                verification_json=json.dumps(verification, ensure_ascii=False),
                files_json=json.dumps(files, ensure_ascii=False),
                error='',
                finished=self.now_fn(),
            )
            self._tokens.pop(jid, None)
            self.store.log(row['owner'], 'weight_download_completed', {
                'id': jid, 'repo_id': row['repo_id'], 'target_dir': str(target_dir),
                'total_bytes': final_bytes, 'verification': verification['message'],
            })
            if self.on_complete:
                try:
                    self.on_complete()
                except Exception:
                    pass

        except DownloadPaused:
            with rt['lock']:
                cur_bytes = rt['downloaded_bytes']
            for f in files:
                if f.get('status') == 'downloading':
                    f['status'] = 'paused'
            self._save_job_fields(
                jid,
                status='paused',
                downloaded_bytes=cur_bytes,
                files_json=json.dumps(files, ensure_ascii=False),
                error='已暂停，本地断点已保存，可随时继续下载',
            )
        except DownloadCancelled:
            if rt.get('cleanup'):
                self._cleanup_partials(target_dir, files)
            self._tokens.pop(jid, None)
            self._save_job_fields(
                jid,
                status='cancelled',
                files_json=json.dumps(files, ensure_ascii=False),
                error='已取消下载',
                finished=self.now_fn(),
            )
        except Exception as e:
            with rt['lock']:
                cur_bytes = rt['downloaded_bytes']
            self._save_job_fields(
                jid,
                status='failed',
                downloaded_bytes=cur_bytes,
                files_json=json.dumps(files, ensure_ascii=False),
                error=str(e)[:600],
                finished=self.now_fn(),
            )
            self.store.log(row['owner'], 'weight_download_failed', {
                'id': jid, 'repo_id': row['repo_id'], 'error': str(e)[:400],
            })
        finally:
            with self.lock:
                self._runtime.pop(jid, None)
            self._schedule_next()

    def _download_single_file_with_verify(self, jid, rt, target_dir, file_info, token, supports_range):
        dst = target_dir.joinpath(*file_info['path'].split('/'))
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.with_name(dst.name + '.part')
        meta = dst.with_name(dst.name + '.part.meta.json')

        last_err = None
        for verify_attempt in range(MAX_VERIFY_RETRIES + 1):
            self._check_control(rt)
            file_info['status'] = 'downloading'
            etag_md5 = self._stream_download_file(jid, rt, file_info, part, token, supports_range)
            ok, method, msg = _verify_file_content(
                part,
                expected_size=file_info['size'] if file_info['size'] > 0 else None,
                sha256=file_info.get('sha256'),
                git_oid=file_info.get('git_oid'),
                md5=etag_md5 if (not file_info.get('sha256') and not file_info.get('git_oid')) else None,
                cancel_check=lambda: self._check_control(rt),
            )
            if ok:
                os.replace(part, dst)
                try:
                    if meta.exists():
                        meta.unlink()
                except OSError:
                    pass
                return method
            last_err = ValueError(f"{file_info['path']} {msg}")
            # Corrupted partial file: delete and retry cleanly.
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            self._set_file_bytes(rt, file_info['path'], 0)

        file_info['status'] = 'failed'
        file_info['error'] = str(last_err)
        raise last_err

    def _stream_download_file(self, jid, rt, file_info, part_path, token, supports_range):
        expected_size = int(file_info.get('size') or 0)
        urls = [file_info['url']] + ([file_info['fallback_url']] if file_info.get('fallback_url') else [])
        etag_md5 = None
        proxy_pool = rt.get('proxy_pool') or MultiProxyPool([])
        failed_proxy_ids = set()

        for attempt in range(MAX_CHUNK_RETRIES):
            self._check_control(rt)
            url = urls[min(attempt // 3, len(urls) - 1)]
            existing = part_path.stat().st_size if part_path.is_file() else 0
            if expected_size > 0 and existing == expected_size:
                self._set_file_bytes(rt, file_info['path'], existing)
                return etag_md5
            if expected_size > 0 and existing > expected_size:
                part_path.unlink()
                existing = 0

            headers = {}
            resuming = supports_range and existing > 0
            if resuming:
                headers['Range'] = f'bytes={existing}-'
                self._set_file_bytes(rt, file_info['path'], existing)
            else:
                self._set_file_bytes(rt, file_info['path'], 0)

            p_entry = proxy_pool.acquire(exclude_ids=failed_proxy_ids)
            t_start = time.monotonic()
            transferred = 0
            err_for_pool = None
            try:
                resp = self._open_url_via_proxy(
                    url, proxy_url=p_entry['url'], method='GET', headers=headers, timeout=30, token=token
                )
                with resp:
                    status = resp.status
                    if resuming and status == 206:
                        mode = 'ab'
                        written = existing
                    else:
                        mode = 'wb'
                        written = 0
                        self._set_file_bytes(rt, file_info['path'], 0)

                    raw_etag = resp.headers.get('X-Linked-ETag') or resp.headers.get('ETag') or ''
                    if not file_info.get('sha256'):
                        maybe_sha = _normalize_sha256(raw_etag)
                        if maybe_sha:
                            file_info['sha256'] = maybe_sha
                    etag_md5 = _normalize_md5(raw_etag)

                    with part_path.open(mode) as fh:
                        while True:
                            self._check_control(rt)
                            buf = resp.read(READ_BUFFER_SIZE)
                            if not buf:
                                break
                            fh.write(buf)
                            written += len(buf)
                            transferred += len(buf)
                            proxy_pool.record_bytes(p_entry['id'], len(buf))
                            self._record_bytes(jid, rt, file_info['path'], len(buf), file_total_written=written)

                if expected_size > 0 and written < expected_size:
                    raise IOError(f'连接提前断开（已下载 {written}/{expected_size} B）')
                if expected_size == 0:
                    file_info['size'] = written
                return etag_md5
            except (DownloadPaused, DownloadCancelled):
                raise
            except urllib.error.HTTPError as e:
                code = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if code in (401, 403, 404):
                    raise ValueError(f"下载 {file_info['path']} 失败：HTTP {code}")
                err_for_pool = f'HTTP {code}'
                failed_proxy_ids.add(p_entry['id'])
                if attempt == MAX_CHUNK_RETRIES - 1:
                    raise ValueError(f"下载 {file_info['path']} 失败：HTTP {code}")
            except Exception as e:
                err_for_pool = str(e)
                failed_proxy_ids.add(p_entry['id'])
                if attempt == MAX_CHUNK_RETRIES - 1:
                    raise ValueError(f"下载 {file_info['path']} 失败：{e}")
            finally:
                proxy_pool.release(
                    p_entry['id'],
                    bytes_transferred=0,  # already recorded incrementally via record_bytes
                    duration_s=time.monotonic() - t_start,
                    error=err_for_pool,
                )
                if err_for_pool is None and transferred > 0:
                    # Update EMA speed without double-counting bytes
                    with proxy_pool.lock:
                        node = next((n for n in proxy_pool._nodes if n['id'] == p_entry['id']), None)
                        dt_s = time.monotonic() - t_start
                        if node and dt_s > 0.02:
                            inst = transferred / dt_s
                            node['ema_bps'] = inst if node['ema_bps'] <= 0 else (0.65 * node['ema_bps'] + 0.35 * inst)
            if len(failed_proxy_ids) >= proxy_pool.count():
                failed_proxy_ids.clear()
                self._backoff_wait(rt, attempt)

    def _download_large_file_with_verify(self, jid, rt, target_dir, file_info, token, threads):
        dst = target_dir.joinpath(*file_info['path'].split('/'))
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.with_name(dst.name + '.part')
        meta = dst.with_name(dst.name + '.part.meta.json')

        last_err = None
        for verify_attempt in range(MAX_VERIFY_RETRIES + 1):
            self._check_control(rt)
            file_info['status'] = 'downloading'
            try:
                self._segmented_download_file(jid, rt, file_info, part, meta, token, threads)
            except RangeUnsupported:
                # Server returned 200 instead of 206 -> gracefully fall back to single-stream download.
                return self._download_single_file_with_verify(jid, rt, target_dir, file_info, token, False)

            ok, method, msg = _verify_file_content(
                part,
                expected_size=file_info['size'],
                sha256=file_info.get('sha256'),
                git_oid=file_info.get('git_oid'),
                cancel_check=lambda: self._check_control(rt),
            )
            if ok:
                os.replace(part, dst)
                try:
                    if meta.exists():
                        meta.unlink()
                except OSError:
                    pass
                return method

            last_err = ValueError(f"{file_info['path']} {msg}")
            for p in (part, meta):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            self._set_file_bytes(rt, file_info['path'], 0)

        file_info['status'] = 'failed'
        file_info['error'] = str(last_err)
        raise last_err

    def _segmented_download_file(self, jid, rt, file_info, part_path, meta_path, token, threads):
        size = int(file_info['size'])
        chunk_size = max(self.chunk_size, (size + 511) // 512)
        chunks = []
        offset = 0
        idx = 0
        while offset < size:
            end = min(offset + chunk_size - 1, size - 1)
            chunks.append((idx, offset, end))
            offset = end + 1
            idx += 1

        digest_sig = file_info.get('sha256') or file_info.get('git_oid') or ''
        done_chunks = set()

        # Attempt chunk-level resume if .part and .part.meta.json match this exact file.
        if part_path.is_file() and meta_path.is_file() and part_path.stat().st_size == size:
            try:
                saved = json.loads(meta_path.read_text(encoding='utf-8'))
                if (saved.get('size') == size
                        and saved.get('digest') == digest_sig
                        and saved.get('chunk_size') == chunk_size
                        and saved.get('total_chunks') == len(chunks)):
                    done_chunks = {int(c) for c in saved.get('done', []) if 0 <= int(c) < len(chunks)}
            except Exception:
                done_chunks = set()

        if not done_chunks:
            with part_path.open('wb') as fh:
                fh.truncate(size)

        resumed_bytes = sum((chunks[i][2] - chunks[i][1] + 1) for i in done_chunks)
        self._set_file_bytes(rt, file_info['path'], resumed_bytes)

        meta_lock = threading.Lock()

        def save_meta():
            payload = json.dumps({
                'size': size,
                'digest': digest_sig,
                'chunk_size': chunk_size,
                'total_chunks': len(chunks),
                'done': sorted(done_chunks),
            })
            tmp = meta_path.with_name(meta_path.name + '.tmp')
            tmp.write_text(payload, encoding='utf-8')
            os.replace(tmp, meta_path)

        with meta_lock:
            save_meta()

        pending = [c for c in chunks if c[0] not in done_chunks]
        if not pending:
            return

        urls = [file_info['url']] + ([file_info['fallback_url']] if file_info.get('fallback_url') else [])

        proxy_pool = rt.get('proxy_pool') or MultiProxyPool([])

        def download_chunk(chunk_tuple):
            cidx, start, end = chunk_tuple
            expected_len = end - start + 1
            written = 0
            failed_proxy_ids = set()

            for attempt in range(MAX_CHUNK_RETRIES):
                self._check_control(rt)
                url = urls[min(attempt // 3, len(urls) - 1)]
                req_start = start + written
                p_entry = proxy_pool.acquire(exclude_ids=failed_proxy_ids)
                t_start = time.monotonic()
                chunk_delta = 0
                err_for_pool = None
                try:
                    resp = self._open_url_via_proxy(
                        url,
                        proxy_url=p_entry['url'],
                        method='GET',
                        headers={'Range': f'bytes={req_start}-{end}'},
                        timeout=30,
                        token=token,
                    )
                    with resp:
                        if resp.status == 200:
                            raise RangeUnsupported()
                        if resp.status != 206:
                            raise IOError(f'期望 HTTP 206，实际收到 {resp.status}')
                        with part_path.open('r+b') as fh:
                            fh.seek(req_start)
                            while written < expected_len:
                                self._check_control(rt)
                                to_read = min(READ_BUFFER_SIZE, expected_len - written)
                                buf = resp.read(to_read)
                                if not buf:
                                    break
                                fh.write(buf)
                                written += len(buf)
                                chunk_delta += len(buf)
                                proxy_pool.record_bytes(p_entry['id'], len(buf))
                                self._record_bytes(jid, rt, file_info['path'], len(buf))
                    if written == expected_len:
                        with meta_lock:
                            done_chunks.add(cidx)
                            save_meta()
                        return
                    raise IOError(f'分片 {cidx} 提前结束（{written}/{expected_len} B）')
                except (DownloadPaused, DownloadCancelled, RangeUnsupported):
                    raise
                except urllib.error.HTTPError as e:
                    code = e.code
                    try:
                        e.close()
                    except Exception:
                        pass
                    if code in (401, 403, 404):
                        raise ValueError(f"下载 {file_info['path']} 失败：HTTP {code}")
                    err_for_pool = f'HTTP {code}'
                    failed_proxy_ids.add(p_entry['id'])
                    if attempt == MAX_CHUNK_RETRIES - 1:
                        raise ValueError(f"下载 {file_info['path']} 分片 {cidx} 失败：HTTP {code}")
                except Exception as e:
                    err_for_pool = str(e)
                    failed_proxy_ids.add(p_entry['id'])
                    if attempt == MAX_CHUNK_RETRIES - 1:
                        raise ValueError(f"下载 {file_info['path']} 分片 {cidx} 失败：{e}")
                finally:
                    dt_s = time.monotonic() - t_start
                    proxy_pool.release(p_entry['id'], bytes_transferred=0, duration_s=dt_s, error=err_for_pool)
                    if err_for_pool is None and chunk_delta > 0 and dt_s > 0.02:
                        with proxy_pool.lock:
                            node = next((n for n in proxy_pool._nodes if n['id'] == p_entry['id']), None)
                            if node:
                                inst = chunk_delta / dt_s
                                node['ema_bps'] = inst if node['ema_bps'] <= 0 else (0.65 * node['ema_bps'] + 0.35 * inst)
                if len(failed_proxy_ids) >= proxy_pool.count():
                    failed_proxy_ids.clear()
                    self._backoff_wait(rt, attempt)

        workers = min(threads, len(pending))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = []
            for pos, chunk in enumerate(pending):
                self._check_control(rt)
                if pos < workers and pos > 0 and self.stagger_seconds > 0:
                    time.sleep(min(self.stagger_seconds, 0.2))
                futures.append(pool.submit(download_chunk, chunk))
            first_error = None
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                    # Cancel remaining not-yet-started futures promptly
                    for other in futures:
                        other.cancel()
                    if isinstance(exc, (DownloadPaused, DownloadCancelled, RangeUnsupported)):
                        raise
            if first_error is not None:
                raise first_error

    def _backoff_wait(self, rt, attempt):
        delay = min(15.0, self.retry_backoff_base * (2 ** attempt)) * (0.75 + 0.5 * random.random())
        end_t = time.monotonic() + delay
        while time.monotonic() < end_t:
            self._check_control(rt)
            time.sleep(min(0.1, max(0.01, end_t - time.monotonic())))

    def _run_full_verification(self, target_dir, files, skip_rehash_verified=False, cancel_check=None):
        root = pathlib.Path(target_dir)
        sha256_checked = 0
        git_oid_checked = 0
        size_checked = 0
        passed = 0
        failed_details = []

        for f in files:
            if cancel_check:
                cancel_check()
            dst = root.joinpath(*f['path'].split('/'))
            if skip_rehash_verified and f.get('verified') and dst.is_file():
                actual_size = dst.stat().st_size
                if f['size'] == 0 or actual_size == f['size']:
                    passed += 1
                    m = f.get('verify_method') or 'size'
                    if m == 'sha256':
                        sha256_checked += 1
                    elif m == 'git_oid':
                        git_oid_checked += 1
                    else:
                        size_checked += 1
                    continue

            ok, method, msg = _verify_file_content(
                dst,
                expected_size=f['size'] if f.get('size', 0) > 0 else None,
                sha256=f.get('sha256'),
                git_oid=f.get('git_oid'),
                cancel_check=cancel_check,
            )
            f['verified'] = ok
            f['verify_method'] = method
            if ok:
                passed += 1
                if method == 'sha256':
                    sha256_checked += 1
                elif method == 'git_oid':
                    git_oid_checked += 1
                else:
                    size_checked += 1
            else:
                f['error'] = msg
                failed_details.append(f"{f['path']}: {msg}")

        struct = _verify_repo_structure(root, files)
        all_details = failed_details + struct['details']
        all_ok = (passed == len(files)) and struct['ok']

        parts = []
        if sha256_checked:
            parts.append(f'SHA256 {sha256_checked}')
        if git_oid_checked:
            parts.append(f'Git SHA1 {git_oid_checked}')
        if size_checked:
            parts.append(f'大小 {size_checked}')
        if struct['safetensors_index_ok'] is True:
            parts.append('分片索引完整')
        if struct['config_ok'] is True:
            parts.append('config.json 有效')

        if all_ok:
            summary = f"校验通过：{passed}/{len(files)} 个文件" + (f"（{' · '.join(parts)}）" if parts else '')
        else:
            summary = f"校验失败：{len(all_details)} 项异常（{'; '.join(all_details[:3])}）"

        verification = {
            'status': 'passed' if all_ok else 'failed',
            'checked': len(files),
            'passed': passed,
            'failed': len(files) - passed,
            'sha256_checked': sha256_checked,
            'git_oid_checked': git_oid_checked,
            'size_checked': size_checked,
            'safetensors_index_ok': struct['safetensors_index_ok'],
            'config_ok': struct['config_ok'],
            'details': all_details[:20],
            'message': summary,
            'verified_at': self.now_fn(),
        }
        return verification, files, passed
