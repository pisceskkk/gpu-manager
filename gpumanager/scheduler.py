"""Deterministic, clock-injected GPU lease scheduler. Times are Unix seconds."""
from itertools import combinations
import uuid

TERMINAL = {'cancelled', 'completed', 'expired', 'preempted'}


class Conflict(ValueError):
    pass


def overlap(a, b, c, d):
    return a < d and c < b


def directory_owner(cwd):
    # The cooperative contract deliberately identifies ownership by directory.
    parts = (cwd or '').rstrip('/').split('/')
    return parts[2] if len(parts) >= 3 and parts[1] == 'home' and parts[2] and parts[2] != 'root' else None


def process_owner(p):
    """Resolve process owner by task initiator, docker owner, or pwd."""
    return (p.get('task_owner') or p.get('docker_owner') or p.get('owner')
            or directory_owner(p.get('cwd')))


class Scheduler:
    def __init__(self, gpu_count=8, leases=None):
        self.gpu_count = gpu_count
        self.leases = leases or []

    def live(self):
        return [r for r in self.leases if r['status'] not in TERMINAL and not r.get('external')]

    @staticmethod
    def ended(r, now):
        return (r['status'] in TERMINAL or
                (r.get('revoke_at') is not None and now >= r['revoke_at']) or
                (r.get('end') is not None and now >= (r.get('hard_end') or r['end'])))

    def retire_external(self, now):
        for r in self.leases:
            if r.get('external') and r['status'] not in TERMINAL:
                r.update(status='completed', ended_at=now)

    def get(self, rid):
        return next((r for r in self.leases if r['id'] == rid), None)

    def choices(self, n):
        choices = list(combinations(range(self.gpu_count), n))
        return sorted(choices, key=lambda c: (c[-1] - c[0] + 1 - n,
                                             len({v // 4 for v in c}), c))

    def new(self, owner, kind, purpose, now):
        return {'id': uuid.uuid4().hex, 'owner': owner, 'kind': kind,
                'purpose': purpose, 'created': now, 'status': 'queued',
                'cards': [], 'start': None, 'end': None, 'exclusive': False,
                'requested_exclusive': False, 'relaxed': False, 'ever_used': False,
                'last_seen': None, 'seen_pids': [], 'block_new': False,
                'revoke_at': None}

    def human(self, owner, count, start, end, exclusive, purpose, now, cards=None, retained_start=False):
        if not 1 <= count <= self.gpu_count:
            raise Conflict('卡数必须在 1 到 GPU 总数之间')
        if (start < now - 60 and not retained_start) or start > now + 7*86400:
            raise Conflict('起始时间必须在现在到一周内')
        if not 1800 <= end-start <= 86400 or (end-start) % 1800:
            raise Conflict('时长必须为半小时的整数倍，最长 24 小时')
        if start > now + 60 and start % 1800:
            raise Conflict('预订起始时间必须对齐整点或半点')
        if cards is not None and (len(cards) != count or len(set(cards)) != count or
                                  any(type(x) is not int or x < 0 or x >= self.gpu_count for x in cards)):
            raise Conflict('GPU 编号无效')
        candidates = [tuple(sorted(cards))] if cards is not None else self.choices(count)
        available = []
        for choice in candidates:
            common = [r for r in self.live() if set(choice) & set(r['cards']) and
                      r['start'] is not None and overlap(max(start,now), end, r['start'], r.get('hard_end') or r['end'])]
            humans = [r for r in common if r['kind'] == 'human']
            # Borrowing is explicit in the resulting parent list; it never replaces an owner.
            if any(exclusive or r['exclusive'] or r['block_new'] for r in humans):
                continue
            agents = [r for r in common if r['kind'] == 'agent' and r['status'] == 'active']
            actual = max([start] + [min(r.get('hard_end') or r['end'], now+900) for r in agents])
            shifted_end = actual + (end-start)
            # Recheck the shifted interval, including human bookings beyond the original end.
            humans = [r for r in self.live() if r['kind'] == 'human' and
                      set(choice)&set(r['cards']) and overlap(actual,shifted_end,r['start'],r['end'])]
            if any(exclusive or r['exclusive'] or r['block_new'] for r in humans):
                continue
            available.append((actual, choice, shifted_end, humans, agents))
        if not available:
            raise Conflict('所选时间没有可用卡；不能覆盖其他人的独占排期')
        actual, choice, actual_end, humans, agents = min(available, key=lambda x:x[0])
        r = self.new(owner, 'human', purpose, now)
        r.update(cards=list(choice), count=count, start=actual, end=actual_end,
                 exclusive=exclusive, requested_exclusive=exclusive,
                 exclusive_since=actual,
                 borrowed_from=[v['id'] for v in humans],
                 status='active' if actual <= now else 'scheduled')
        for a in agents:
            a['revoke_at'] = min(a['revoke_at'] or a.get('hard_end') or a['end'], actual)
        self.leases.append(r)
        self.plan(now)
        return r

    def agent(self, owner, count, duration, purpose, now, grace=0):
        if not 1 <= count <= self.gpu_count or not 60 <= duration <= 21600 or not 0 <= grace <= duration:
            raise Conflict('预计时长须为 1 分钟至 6 小时，超时宽限不得超过预计时长；更长任务请申请人工排期')
        if not purpose.strip():
            raise Conflict('Agent 必须提供使用目的')
        r = self.new(owner, 'agent', purpose, now)
        r.update(count=count, duration=duration,grace=grace,hard_end=None,managed=False,
                 tasks=[],running_tasks=[],overtime_tasks=None,overtime_pids=None)
        self.leases.append(r)
        self.plan(now)
        return r

    def plan(self, now):
        active = [r for r in self.live() if r['kind']=='agent' and r['status']=='active']
        humans = [r for r in self.live() if r['kind']=='human']
        blockers = [(r['start'], min(r.get('hard_end') or r['end'],r['revoke_at'] or r.get('hard_end') or r['end']),set(r['cards'])) for r in active]
        for r in humans:
            if r['exclusive'] or r['block_new'] or (r['last_seen'] is not None and now-r['last_seen'] <= 10):
                blockers.append((max(now,r['start']),r['end'],set(r['cards'])))
        # Reserve earlier submissions first. Later jobs may backfill a gap only
        # if their expected runtime fits; truncate their grace at the next reservation.
        for r in [r for r in self.live() if r['kind']=='agent' and r['status']!='active']:
            best = None
            for cards in self.choices(r['count']):
                start = now
                for _ in range(len(blockers)+1):
                    hits=[e for s,e,c in blockers if set(cards)&c and overlap(start,start+r['duration'],s,e)]
                    if not hits: break
                    start=max(hits)
                hard=start+r['duration']+r.get('grace',0)
                upcoming=[s for s,e,c in blockers if set(cards)&c and start+r['duration']<=s<hard]
                if upcoming: hard=min(upcoming)
                candidate=(start,cards,hard)
                if best is None or start < best[0]: best=candidate
            start,cards,hard=best
            r.update(start=start,end=start+r['duration'],hard_end=hard,cards=list(cards),status='scheduled')
            blockers.append((start,r['hard_end'],set(cards)))

    def backfill_options(self, now, busy_cards=()):
        """Read-only windows against every existing reservation, including queue."""
        blockers=[]
        for r in self.live():
            end=r.get('hard_end') or r['end']
            if r['start'] is None or end<=now: continue
            if r['kind']=='human' and not (r['exclusive'] or r['block_new'] or
                    (r['last_seen'] is not None and now-r['last_seen']<=10)):
                continue
            end=min(end,r['revoke_at']) if r['revoke_at'] is not None else end
            if end>now: blockers.append((r['start'],end,set(r['cards']),r['id']))
        busy=set(busy_cards)
        busy.update(c for start,end,cards,rid in blockers if start<=now for c in cards)
        options=[]
        for count in range(1,self.gpu_count+1):
            for cards in self.choices(count):
                if busy.intersection(cards): continue
                future=[(start,rid) for start,end,used,rid in blockers
                        if start>now and used.intersection(cards)]
                deadline,blocking=min(future) if future else (None,None)
                total=min(43200,deadline-now) if deadline is not None else 43200
                if total<60: continue
                options.append({'count':count,'cards':list(cards),
                    'max_expected_seconds':min(21600,total),
                    'max_total_seconds':total,'hard_deadline':now+total,
                    'blocking_reservation':blocking})
        return {'generated_at':now,'available_cards':[c for c in range(self.gpu_count) if c not in busy],
                'available_count':self.gpu_count-len(busy.intersection(range(self.gpu_count))),
                'options':options,'snapshot_only':True,
                'runtime_rule':'total <= expected + grace <= 2 * expected; hard_deadline is mandatory'}

    def allowed(self, owner, card, pid, now, task=None):
        eligible=[r for r in self.live() if r['start'] is not None and r['start']<=now<(r.get('hard_end') or r['end'])
                  and card in r['cards'] and r['owner']==owner
                  and not (r['revoke_at'] is not None and now>=r['revoke_at'])]
        for r in eligible:
            if r['kind']=='agent':
                if r.get('managed') and task not in r.get('running_tasks',[]): continue
                if now>=r['end'] and not (task in (r.get('overtime_tasks') or []) or
                                          pid in (r.get('overtime_pids') or [])): continue
            # Earlier human owners can block or evict borrowers without changing ownership.
            parents=[p for p in self.live() if p['kind']=='human' and not p.get('external') and p['id']!=r['id']
                     and self.leases.index(p)<self.leases.index(r) and card in p['cards']
                     and p['start']<=now<p['end'] and p['owner']!=owner]
            if any(p['exclusive'] or (p['block_new'] and pid not in r['seen_pids']) for p in parents):
                continue
            return r
        return None

    def denial_reason(self, owner, card, pid, now, task=None):
        if not owner:
            return '无法识别归属用户（进程工作目录须在 /home/<工号> 或其子目录下，容器须绑定归属标签/挂载/目录）'
        user_leases = [r for r in self.leases if not r.get('external') and r['owner'] == owner]
        on_card_live = [r for r in self.live() if r['owner'] == owner and card in r['cards']]
        for r in on_card_live:
            if r['start'] is not None and now < r['start']:
                return '排期尚未开始'
            if r['revoke_at'] is not None and now >= r['revoke_at']:
                return '排期已被抢占或撤销'
            if r['end'] is not None and now >= (r.get('hard_end') or r['end']):
                return '排期已到期结束'
            if r['kind'] == 'agent':
                if r.get('managed') and task not in r.get('running_tasks', []):
                    return 'Agent 排期仅保护系统提交执行的受管任务，禁止同工号私自启动 GPU 进程'
                if now >= r['end'] and not (task in (r.get('overtime_tasks') or []) or
                                            pid in (r.get('overtime_pids') or [])):
                    return 'Agent 排期已进入超时宽限，仅保护最后运行批次，禁止启动新进程'
            parents = [p for p in self.live() if p['kind'] == 'human' and not p.get('external') and p['id'] != r['id']
                       and self.leases.index(p) < self.leases.index(r) and card in p['cards']
                       and p['start'] <= now < p['end'] and p['owner'] != owner]
            if any(p['exclusive'] or (p['block_new'] and pid not in r['seen_pids']) for p in parents):
                return '共享借用已被原人工排期主收回或禁止新进程'
        active_other = sorted({c for r in self.live() if r['owner'] == owner
                               and r['start'] is not None and r['start'] <= now < (r.get('hard_end') or r['end'])
                               and not (r['revoke_at'] is not None and now >= r['revoke_at'])
                               for c in r['cards']})
        if active_other:
            return f'使用了未分配的 GPU {card}（当前有效排期分配卡号: {",".join(map(str, active_other))}）'
        recent = [r for r in user_leases if card in r['cards'] and r['status'] in TERMINAL
                  and r.get('ended_at') is not None and 0 <= now - r['ended_at'] <= 30]
        if recent:
            status = recent[-1]['status']
            return {'preempted': '排期已被抢占或撤销', 'expired': '排期已到期结束',
                    'cancelled': '排期已取消或账号已停用', 'completed': '排期已释放结束'}.get(status, '排期已结束')
        return f'当前无覆盖 GPU {card} 的有效排期'

    def tick(self, now, processes):
        illegal=[]
        for r in self.live():
            if r['revoke_at'] is not None and now>=r['revoke_at']:
                r['status']='preempted'; r['ended_at']=r['revoke_at']
            elif r['end'] is not None and now>=(r.get('hard_end') or r['end']):
                r['status']='expired'; r['ended_at']=r.get('hard_end') or r['end']
            elif r['kind']=='agent' and r['end'] is not None and now>=r['end'] and r.get('overtime_tasks') is None:
                r['overtime_tasks']=list(r.get('running_tasks',[]))
                r['overtime_pids']=list(r['seen_pids'])
        self.plan(now)
        for r in self.live():
            if r['start'] is not None and r['start']<=now:
                r['status']='active'
        seen={}
        for p in processes:
            owner=process_owner(p)
            lease=self.allowed(owner,p['gpu'],p['pid'],now,p.get('task')) if owner else None
            if lease is None:
                illegal.append(p)
            else:
                seen.setdefault(lease['id'],[]).append(p['pid'])
        for r in self.live():
            pids=seen.get(r['id'],[])
            if pids:
                r.update(ever_used=True,last_seen=now,seen_pids=pids)
            elif r['kind']=='agent' and now>=r['end'] and not r.get('running_tasks') and not pids:
                r['status']='completed'; r['ended_at']=now; r['seen_pids']=[]
            elif r['kind']=='human' and r['exclusive'] and not r['ever_used']:
                since=r.get('exclusive_since',r['start'])
                if now>=since+max(3600,(r['end']-since)/2):
                    r.update(exclusive=False,relaxed=True)
        self.plan(now)
        return illegal

    def control(self, rid, action, now):
        r=self.get(rid)
        if not r or self.ended(r, now): raise Conflict('排期不存在或已结束')
        if action in ('cancel','complete'):
            r['status']='cancelled' if action=='cancel' else 'completed'; r['ended_at']=now
        elif action=='exclusive':
            if r['kind']!='human': raise Conflict('仅人工排期可要求独占')
            others=[p for p in self.live() if p['id']!=rid and p['owner']!=r['owner']
                    and set(p['cards'])&set(r['cards']) and p['start'] is not None
                    and overlap(max(now,r['start']),r['end'],p['start'],p['end'])]
            if any(p['kind']=='human' for p in others): raise Conflict('已有其他人工共享排期，不能恢复独占')
            for p in others:
                p['revoke_at']=now; p['status']='preempted'; p['ended_at']=now
            r.update(exclusive=True,relaxed=False,ever_used=False,block_new=False,exclusive_since=max(now,r['start']))
            # Reclaim is an explicit exception to the initial 15-minute grace.
        elif action=='share': r.update(exclusive=False,block_new=False)
        elif action in ('block','evict'):
            if r['kind']!='human': raise Conflict('仅人工排期可控制借用任务')
            r['block_new']=True
            if action=='evict':
                for p in self.live():
                    if (p['id']!=rid and p['owner']!=r['owner'] and set(p['cards'])&set(r['cards'])
                        and self.leases.index(p)>self.leases.index(r) and p['start'] is not None
                        and overlap(max(now,r['start']),r['end'],p['start'],p['end'])):
                        p['status']='preempted'; p['revoke_at']=now; p['ended_at']=now
        else: raise Conflict('未知操作')
        self.plan(now)
        return r
