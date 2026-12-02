"""Automated and on-demand cleanup for exited Docker containers and unused images.

Safety invariants:
- Never removes running, restarting, paused, or freshly created containers.
- Parses exact RFC3339 `State.FinishedAt` timestamps (never relies on fuzzy text status).
- Always excludes the service's own idle vLLM container (`gpu-manager.idle=vllm` / `gpu-manager-idle-vllm`).
- Never passes `-f` to `docker rm` or `docker image rm`, so races with newly started containers fail safe.
- Protects the configured idle vLLM image (default `vllm/vllm-openai:v0.33.0`), images actively being pulled,
  images referenced by active/retained containers, user-configured patterns, and recently created images.
- Time (`now_fn`) and subprocess execution (`run_cmd`) are injectable for deterministic testing.
"""

from datetime import datetime, timezone
import fnmatch
import json
import os
import re
import subprocess
import threading
import time
import uuid

from .idle import DEFAULT_IMAGE as DEFAULT_IDLE_IMAGE, VLLM_CONTAINER, VLLM_LABEL, VLLM_LABEL_VALUE


DEFAULT_POLICY = {
    'auto_prune_exited_containers': False,
    'exited_container_days': 7,
    'auto_prune_unused_images': False,
    'unused_image_min_age_hours': 24,
    'protect_idle_image': True,
    'protected_patterns': [],
    'interval_minutes': 60,
}

ISO_FRAC_RE = re.compile(r'(\.\d+)(?=[Z+-]|$)')


def parse_docker_time(raw):
    """Parse Docker RFC3339 timestamp (with optional nanoseconds) to Unix seconds, or None."""
    text = str(raw or '').strip()
    if not text or text.startswith('0001-01-01'):
        return None
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    # Truncate nanoseconds (>6 fractional digits) to microseconds for Python 3.10 fromisoformat
    m = ISO_FRAC_RE.search(text)
    if m:
        frac = m.group(1)
        if len(frac) > 7:
            text = text[:m.start(1)] + frac[:7] + text[m.end(1):]
        elif len(frac) < 7:
            text = text[:m.start(1)] + frac.ljust(7, '0') + text[m.end(1):]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _normalize_image_ref(ref):
    s = str(ref or '').strip().lower()
    for prefix in ('docker.io/library/', 'docker.io/', 'registry-1.docker.io/library/', 'registry-1.docker.io/'):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    if s.startswith('library/'):
        s = s[len('library/'):]
    return s


def _normalize_patterns(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [p.strip() for line in raw.replace(';', '\n').splitlines() for p in line.split(',')]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        raise ValueError('受保护镜像规则格式无效')
    out = []
    seen = set()
    for item in items:
        if not item:
            continue
        if len(item) > 160 or any(c in item for c in ('\x00', '\n', '\r')):
            raise ValueError(f'受保护镜像规则包含非法字符：{item[:40]}')
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out[:50]


def _default_run_cmd(cmd, timeout=30):
    return subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=timeout)


class DockerCleanupManager:
    """Manages Docker cleanup policy, dry-run preview, scheduled auto-prune, and manual execution."""

    def __init__(
        self,
        store,
        docker_cmd='docker',
        now_fn=None,
        run_cmd=None,
        idle_image_fn=None,
        active_pulls_fn=None,
        on_complete=None,
    ):
        self.store = store
        self.docker_cmd = docker_cmd
        self.now_fn = now_fn or time.time
        self.run_cmd = run_cmd or _default_run_cmd
        self.idle_image_fn = idle_image_fn or (lambda: os.environ.get('GPU_MANAGER_IDLE_VLLM_IMAGE') or DEFAULT_IDLE_IMAGE)
        self.active_pulls_fn = active_pulls_fn or (lambda: [])
        self.on_complete = on_complete
        self.lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._last_auto_check = 0.0

        with self.store.lock, self.store.db:
            self.store.db.execute('''
                CREATE TABLE IF NOT EXISTS docker_cleanup_policy(
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    policy_json TEXT NOT NULL,
                    updated REAL NOT NULL,
                    updated_by TEXT NOT NULL
                )
            ''')
            self.store.db.execute('''
                CREATE TABLE IF NOT EXISTS docker_cleanup_runs(
                    id TEXT PRIMARY KEY,
                    at REAL NOT NULL,
                    trigger TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    removed_containers INTEGER NOT NULL,
                    removed_images INTEGER NOT NULL,
                    reclaimed_bytes INTEGER NOT NULL,
                    details_json TEXT NOT NULL,
                    error TEXT NOT NULL
                )
            ''')

    # ---------- Policy CRUD ----------

    def get_policy(self):
        with self.store.lock:
            row = self.store.db.execute('SELECT policy_json, updated, updated_by FROM docker_cleanup_policy WHERE id=1').fetchone()
        merged = dict(DEFAULT_POLICY)
        updated = None
        updated_by = ''
        if row:
            try:
                saved = json.loads(row['policy_json'])
                if isinstance(saved, dict):
                    merged.update({k: saved[k] for k in DEFAULT_POLICY if k in saved})
            except ValueError:
                pass
            updated = row['updated']
            updated_by = row['updated_by']
        merged['updated'] = updated
        merged['updated_by'] = updated_by
        merged['idle_image'] = str(self.idle_image_fn() or DEFAULT_IDLE_IMAGE)
        return merged

    def update_policy(self, user, body):
        if user['role'] not in ('admin', 'initial_admin'):
            raise PermissionError('仅管理员可配置宿主机 Docker 自动清理策略')
        cur = self.get_policy()
        next_pol = {k: cur[k] for k in DEFAULT_POLICY}

        if 'auto_prune_exited_containers' in body:
            next_pol['auto_prune_exited_containers'] = bool(body['auto_prune_exited_containers'])
        if 'exited_container_days' in body:
            try:
                days = int(body['exited_container_days'])
            except (TypeError, ValueError):
                raise ValueError('退出容器保留天数必须为整数')
            if not (1 <= days <= 365):
                raise ValueError('退出容器保留天数须在 1–365 天之间')
            next_pol['exited_container_days'] = days
        if 'auto_prune_unused_images' in body:
            next_pol['auto_prune_unused_images'] = bool(body['auto_prune_unused_images'])
        if 'unused_image_min_age_hours' in body:
            try:
                hours = int(body['unused_image_min_age_hours'])
            except (TypeError, ValueError):
                raise ValueError('新镜像保护时长必须为整数')
            if not (0 <= hours <= 8760):
                raise ValueError('新镜像保护时长须在 0–8760 小时之间')
            next_pol['unused_image_min_age_hours'] = hours
        if 'protect_idle_image' in body:
            next_pol['protect_idle_image'] = bool(body['protect_idle_image'])
        if 'protected_patterns' in body:
            next_pol['protected_patterns'] = _normalize_patterns(body['protected_patterns'])
        if 'interval_minutes' in body:
            try:
                mins = int(body['interval_minutes'])
            except (TypeError, ValueError):
                raise ValueError('自动检查周期必须为整数')
            if not (15 <= mins <= 1440):
                raise ValueError('自动检查周期须在 15–1440 分钟之间')
            next_pol['interval_minutes'] = mins

        now = self.now_fn()
        with self.lock, self.store.lock, self.store.db:
            self.store.db.execute(
                '''INSERT INTO docker_cleanup_policy(id, policy_json, updated, updated_by)
                   VALUES(1, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET policy_json=excluded.policy_json,
                     updated=excluded.updated, updated_by=excluded.updated_by''',
                (json.dumps(next_pol, ensure_ascii=False), now, user['id']),
            )
        self.store.log(user['id'], 'docker_cleanup_policy_updated', next_pol)
        return self.get_policy()

    def recent_runs(self, limit=20):
        with self.store.lock:
            rows = self.store.db.execute(
                'SELECT * FROM docker_cleanup_runs ORDER BY at DESC LIMIT ?',
                (max(1, min(100, int(limit))),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d['details'] = json.loads(d.pop('details_json') or '{}')
            except ValueError:
                d['details'] = {}
            out.append(d)
        return out

    # ---------- Docker Inspection & Candidate Evaluation ----------

    def _inspect_containers(self):
        res = self.run_cmd([self.docker_cmd, 'ps', '-a', '-q', '--no-trunc'], timeout=20)
        if res.returncode != 0:
            raise RuntimeError(f'查询 Docker 容器失败：{(res.stderr or res.stdout).strip()[:240]}')
        ids = [line.strip() for line in (res.stdout or '').splitlines() if line.strip()]
        if not ids:
            return []
        containers = []
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            ins = self.run_cmd([self.docker_cmd, 'inspect', '--format', '{{json .}}', *batch], timeout=25)
            if ins.returncode != 0:
                raise RuntimeError(f'读取 Docker 容器详情失败：{(ins.stderr or ins.stdout).strip()[:240]}')
            for line in (ins.stdout or '').splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                state = obj.get('State') or {}
                cfg = obj.get('Config') or {}
                labels = cfg.get('Labels') or {}
                cid = str(obj.get('Id') or '')
                name = str(obj.get('Name') or '').lstrip('/')
                status = str(state.get('Status') or '').lower()
                containers.append({
                    'id': cid,
                    'short_id': cid[:12],
                    'name': name,
                    'status': status,
                    'exit_code': state.get('ExitCode'),
                    'finished_at': parse_docker_time(state.get('FinishedAt')),
                    'created_at': parse_docker_time(obj.get('Created')),
                    'image_id': str(obj.get('Image') or ''),
                    'image_ref': str(cfg.get('Image') or ''),
                    'is_idle': (labels.get(VLLM_LABEL) == VLLM_LABEL_VALUE or name == VLLM_CONTAINER),
                })
        return containers

    def _inspect_images(self):
        res = self.run_cmd([self.docker_cmd, 'image', 'ls', '--no-trunc', '-q'], timeout=20)
        if res.returncode != 0:
            raise RuntimeError(f'查询 Docker 镜像失败：{(res.stderr or res.stdout).strip()[:240]}')
        ids = []
        seen = set()
        for line in (res.stdout or '').splitlines():
            iid = line.strip()
            if iid and iid not in seen:
                seen.add(iid)
                ids.append(iid)
        if not ids:
            return []
        images = []
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            ins = self.run_cmd([self.docker_cmd, 'image', 'inspect', '--format', '{{json .}}', *batch], timeout=25)
            if ins.returncode != 0:
                raise RuntimeError(f'读取 Docker 镜像详情失败：{(ins.stderr or ins.stdout).strip()[:240]}')
            for line in (ins.stdout or '').splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                iid = str(obj.get('Id') or '')
                repo_tags = [str(t) for t in (obj.get('RepoTags') or []) if t and t != '<none>:<none>']
                repo_digests = [str(d) for d in (obj.get('RepoDigests') or []) if d]
                images.append({
                    'id': iid,
                    'short_id': iid.split(':', 1)[-1][:12],
                    'repo_tags': repo_tags,
                    'repo_digests': repo_digests,
                    'display_name': ', '.join(repo_tags) if repo_tags else f'<none> ({iid.split(":", 1)[-1][:12]})',
                    'size': int(obj.get('Size') or 0),
                    'created_at': parse_docker_time(obj.get('Created')),
                    'dangling': len(repo_tags) == 0,
                })
        images.sort(key=lambda x: -(x['created_at'] or 0.0))
        return images

    def _evaluate(self, policy, now, include_exited_removal_effect=True, ignore_min_age=False):
        containers = self._inspect_containers()
        images = self._inspect_images()

        days_sec = int(policy['exited_container_days']) * 86400
        min_age_sec = 0 if ignore_min_age else int(policy['unused_image_min_age_hours']) * 3600

        exited_candidates = []
        expired_container_ids = set()
        for c in containers:
            if c['status'] not in ('exited', 'dead') or c['is_idle']:
                continue
            if c['finished_at'] is None:
                continue
            age_sec = now - c['finished_at']
            if age_sec >= days_sec:
                expired_container_ids.add(c['id'])
                exited_candidates.append({
                    'id': c['id'],
                    'short_id': c['short_id'],
                    'name': c['name'],
                    'status': c['status'],
                    'exit_code': c['exit_code'],
                    'image_ref': c['image_ref'],
                    'finished_at': c['finished_at'],
                    'age_days': round(age_sec / 86400.0, 1),
                })
        exited_candidates.sort(key=lambda x: x['finished_at'])

        # Determine image references from containers
        running_image_ids = set()
        retained_stopped_image_ids = set()
        expired_only_image_ids = set()
        for c in containers:
            iid = c['image_id']
            if not iid:
                continue
            if c['status'] in ('running', 'restarting', 'paused'):
                running_image_ids.add(iid)
            elif c['id'] in expired_container_ids and include_exited_removal_effect:
                expired_only_image_ids.add(iid)
            else:
                retained_stopped_image_ids.add(iid)

        idle_ref = _normalize_image_ref(self.idle_image_fn() or DEFAULT_IDLE_IMAGE)
        active_pull_refs = {_normalize_image_ref(r) for r in (self.active_pulls_fn() or []) if r}
        patterns = list(policy.get('protected_patterns') or [])

        unused_image_candidates = []
        protected_images = []
        for img in images:
            norm_tags = [_normalize_image_ref(t) for t in img['repo_tags']]
            reason = ''
            if img['id'] in running_image_ids:
                reason = '运行中容器正在使用'
            elif policy.get('protect_idle_image', True) and idle_ref and idle_ref in norm_tags:
                reason = '空闲 vLLM 服务默认镜像保护'
            elif img['id'] in retained_stopped_image_ids:
                reason = '被未过期已退出/已创建容器引用'
            elif active_pull_refs and any(t in active_pull_refs for t in norm_tags):
                reason = '正在拉取中'
            elif patterns and any(
                fnmatch.fnmatchcase(raw_t, pat) or fnmatch.fnmatchcase(norm_t, pat.lower())
                for pat in patterns
                for raw_t, norm_t in zip(img['repo_tags'] or ['<none>:<none>'], norm_tags or ['<none>:<none>'])
            ):
                reason = '匹配受保护镜像规则'
            elif min_age_sec > 0 and img['created_at'] is not None and (now - img['created_at']) < min_age_sec:
                reason = f"新镜像保护期（不足 {int(policy['unused_image_min_age_hours'])} 小时）"

            age_hours = round((now - img['created_at']) / 3600.0, 1) if img['created_at'] is not None else None
            entry = {
                'id': img['id'],
                'short_id': img['short_id'],
                'repo_tags': img['repo_tags'],
                'display_name': img['display_name'],
                'size': img['size'],
                'created_at': img['created_at'],
                'age_hours': age_hours,
                'dangling': img['dangling'],
                'freed_after_container_prune': (img['id'] in expired_only_image_ids) and (img['id'] not in running_image_ids) and (img['id'] not in retained_stopped_image_ids),
            }
            if reason:
                entry['reason'] = reason
                protected_images.append(entry)
            else:
                unused_image_candidates.append(entry)

        return {
            'evaluated_at': now,
            'total_containers': len(containers),
            'running_containers': sum(1 for c in containers if c['status'] in ('running', 'restarting', 'paused')),
            'total_images': len(images),
            'exited_containers': exited_candidates,
            'unused_images': unused_image_candidates,
            'unused_images_bytes': sum(x['size'] for x in unused_image_candidates),
            'protected_images': protected_images,
        }

    def get_state(self, user=None):
        policy = self.get_policy()
        can_manage = bool(user and user.get('role') in ('admin', 'initial_admin'))
        preview = None
        preview_error = ''
        try:
            preview = self._evaluate(policy, self.now_fn(), include_exited_removal_effect=True, ignore_min_age=False)
        except Exception as e:
            preview_error = str(e)[:300]
        return {
            'policy': policy,
            'can_manage': can_manage,
            'preview': preview,
            'preview_error': preview_error,
            'runs': self.recent_runs(15),
        }

    # ---------- Execution (Manual & Scheduled) ----------

    def run_cleanup(
        self,
        actor,
        trigger='manual',
        prune_exited_containers=None,
        prune_unused_images=None,
        exited_container_days=None,
        unused_image_min_age_hours=None,
        ignore_min_age=False,
        user=None,
    ):
        if trigger == 'manual' and (not user or user.get('role') not in ('admin', 'initial_admin')):
            raise PermissionError('仅管理员可执行宿主机 Docker 清理')
        if not self._run_lock.acquire(blocking=False):
            raise ValueError('当前已有 Docker 清理任务正在执行，请稍后再试')

        try:
            policy = self.get_policy()
            if exited_container_days is not None:
                days = int(exited_container_days)
                if not (1 <= days <= 365):
                    raise ValueError('退出容器保留天数须在 1–365 天之间')
                policy['exited_container_days'] = days
            if unused_image_min_age_hours is not None:
                hours = int(unused_image_min_age_hours)
                if not (0 <= hours <= 8760):
                    raise ValueError('新镜像保护时长须在 0–8760 小时之间')
                policy['unused_image_min_age_hours'] = hours

            do_containers = bool(policy['auto_prune_exited_containers'] if prune_exited_containers is None else prune_exited_containers)
            do_images = bool(policy['auto_prune_unused_images'] if prune_unused_images is None else prune_unused_images)
            if not do_containers and not do_images:
                raise ValueError('请至少选择一项清理内容')

            now = self.now_fn()
            removed_containers = []
            removed_images = []
            reclaimed_bytes = 0
            errors = []

            # Step 1: Remove expired exited containers first so they release image references
            if do_containers:
                snap = self._evaluate(policy, now, include_exited_removal_effect=True, ignore_min_age=ignore_min_age)
                for c in snap['exited_containers']:
                    res = self.run_cmd([self.docker_cmd, 'rm', c['id']], timeout=30)
                    if res.returncode == 0:
                        removed_containers.append({'id': c['short_id'], 'name': c['name'], 'age_days': c['age_days']})
                    else:
                        msg = (res.stderr or res.stdout).strip()[:200]
                        errors.append(f"容器 {c['name'] or c['short_id']}: {msg}")

            # Step 2: Re-evaluate fresh Docker state before removing unused images (never uses -f!)
            if do_images:
                snap2 = self._evaluate(policy, self.now_fn(), include_exited_removal_effect=False, ignore_min_age=ignore_min_age)
                for img in snap2['unused_images']:
                    targets = img['repo_tags'] if len(img['repo_tags']) > 1 else [img['id']]
                    res = self.run_cmd([self.docker_cmd, 'image', 'rm', *targets], timeout=60)
                    if res.returncode == 0:
                        removed_images.append({'id': img['short_id'], 'name': img['display_name'], 'size': img['size']})
                        reclaimed_bytes += int(img['size'] or 0)
                    else:
                        msg = (res.stderr or res.stdout).strip()[:200]
                        errors.append(f"镜像 {img['display_name']}: {msg}")

            run_id = uuid.uuid4().hex[:12]
            finished_at = self.now_fn()
            details = {
                'do_containers': do_containers,
                'do_images': do_images,
                'exited_container_days': policy['exited_container_days'],
                'removed_containers': removed_containers[:100],
                'removed_images': removed_images[:100],
                'errors': errors[:30],
            }
            err_summary = '；'.join(errors[:5])

            # Only record auto runs if something was removed or an error occurred (keeps history signal high),
            # while always recording manual runs.
            should_record = (trigger == 'manual') or bool(removed_containers or removed_images or errors)
            if should_record:
                with self.store.lock, self.store.db:
                    self.store.db.execute(
                        'INSERT INTO docker_cleanup_runs VALUES(?,?,?,?,?,?,?,?,?)',
                        (
                            run_id, finished_at, trigger, actor,
                            len(removed_containers), len(removed_images), reclaimed_bytes,
                            json.dumps(details, ensure_ascii=False), err_summary,
                        ),
                    )
                self.store.log(actor, 'docker_cleanup_completed', {
                    'id': run_id,
                    'trigger': trigger,
                    'removed_containers': len(removed_containers),
                    'removed_images': len(removed_images),
                    'reclaimed_bytes': reclaimed_bytes,
                    'errors': len(errors),
                })

            if (removed_containers or removed_images) and self.on_complete:
                try:
                    self.on_complete()
                except Exception:
                    pass

            return {
                'id': run_id,
                'at': finished_at,
                'trigger': trigger,
                'actor': actor,
                'removed_containers': len(removed_containers),
                'removed_images': len(removed_images),
                'reclaimed_bytes': reclaimed_bytes,
                'details': details,
                'error': err_summary,
            }
        finally:
            self._run_lock.release()

    def tick(self, now=None):
        """Periodic scheduler hook called by inventory_loop; runs auto-cleanup when due."""
        policy = self.get_policy()
        if not policy['auto_prune_exited_containers'] and not policy['auto_prune_unused_images']:
            return None
        cur_now = self.now_fn() if now is None else now
        interval_sec = max(900, int(policy.get('interval_minutes') or 60) * 60)
        if self._last_auto_check and (cur_now - self._last_auto_check) < interval_sec:
            return None
        self._last_auto_check = cur_now
        try:
            return self.run_cleanup(
                actor='system',
                trigger='auto',
                prune_exited_containers=policy['auto_prune_exited_containers'],
                prune_unused_images=policy['auto_prune_unused_images'],
            )
        except Exception as e:
            self.store.log('system', 'docker_cleanup_failed', {'error': str(e)[:300]})
            return None
