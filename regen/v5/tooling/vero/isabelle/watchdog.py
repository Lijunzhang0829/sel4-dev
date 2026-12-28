"""Invocation-local liveness observer. No host socket privileges or prompt logging."""
import json
from pathlib import Path
import time


class Watchdog:
    def __init__(self, home, emit, clock=time.monotonic, cgroup=Path('/sys/fs/cgroup')):
        self.emit, self.clock, self.group = emit, clock, cgroup
        self.sessions = home / 'sessions'
        self.offset = {p:p.stat().st_size for p in self.files()}
        self.active = {}
        self.warned = set()
        self.interrupted = set()
        self.delegated = set()
        self.since = clock()
        self.started = False
        self.swap = self.read('memory.swap.max')
        self.kills = self.oom()

    def files(self):
        return (p for p in self.sessions.rglob('*.jsonl') if not p.is_symlink())

    def read(self, key):
        p = self.group / key
        return p.read_text().strip() if p.is_file() else ''

    def oom(self):
        return int(dict(line.split() for line in self.read('memory.events').splitlines()).get('oom_kill', 0))

    def alerts(self):
        return dict(silent=sorted(self.warned), interrupted=sorted(self.interrupted))

    def poll(self, safe_to_restart=lambda: True, roles=None):
        now = self.clock()
        if self.swap and self.read('memory.swap.max') != self.swap:
            self.emit('swap_limit_changed')
            return 'resource_drift'
        kills = self.oom()
        if kills > self.kills:
            self.emit('oom_kill', count=kills-self.kills)
            self.kills = kills
        for p in self.files():
            with p.open('rb') as stream:
                stream.seek(self.offset.get(p, 0))
                for line in stream:
                    if not line.endswith(b'\n'):
                        break
                    self.offset[p] = stream.tell()
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    data = item.get('payload') or {}
                    if not isinstance(data, dict):
                        continue
                    kind = data.get('type')
                    tid = p.stem[-36:]
                    if kind in ('task_complete','turn_aborted','task_aborted'):
                        if kind != 'task_complete':
                            self.interrupted.add(tid)
                            self.emit('thread_interrupted', thread_id=tid, reason=kind)
                        else:
                            self.interrupted.discard(tid)
                        self.active.pop(tid, None)
                        self.warned.discard(tid)
                        continue
                    if kind == 'task_started':
                        if tid in self.interrupted or tid in self.warned:
                            self.emit('activity_resumed', thread_id=tid)
                        self.interrupted.discard(tid)
                        self.warned.discard(tid)
                        self.started = True
                        self.active[tid] = (now, set())
                    # A trailing token counter after an abort is not a new turn.
                    if tid in self.interrupted:
                        continue
                    if kind not in ('function_call','custom_tool_call','function_call_output',
                                    'custom_tool_call_output','message','reasoning','token_count'):
                        continue
                    self.started = True
                    pending = self.active.get(tid, (now, set()))[1]
                    if kind in ('function_call','custom_tool_call'):
                        pending.add(data.get('call_id'))
                    elif kind.endswith('_output'):
                        pending.discard(data.get('call_id'))
                    if tid in self.warned:
                        self.emit('activity_resumed', thread_id=tid)
                        self.warned.remove(tid)
                    self.active[tid] = (now, pending)
        if not self.started and now-self.since >= 300:
            self.emit('startup_stall')
            return 'stalled'
        overdue = []
        for tid, (last, tools) in self.active.items():
            if tools:
                continue
            if now-last >= 90 and tid not in self.warned:
                self.emit('model_silence', thread_id=tid, seconds=int(now-last))
                self.warned.add(tid)
            if now-last >= 300:
                overdue.append(tid)
        self.delegated.intersection_update(overdue)
        # CLI exposes one root invocation. Never signal a guessed TCP connection.
        if not overdue or any(tools for _,tools in self.active.values()):
            return
        if not safe_to_restart():
            return
        if overdue and len(overdue) == len(self.active):
            self.emit('invocation_stall', threads=overdue)
            return 'stalled'
        if any(now-self.active[tid][0] >= 600 for tid in overdue):
            # Only defer to a positively identified, responsive coordinator.
            # Keep reporting the peer in alerts. The coordinator owns its state.
            roles = roles or {}
            if (all(roles.get(tid) == 'subagent' for tid in overdue)
                    and any(roles.get(tid) == 'repository_agent' and now-last < 90
                            for tid, (last, _) in self.active.items())):
                peers = sorted(set(overdue) - self.delegated)
                if peers:
                    self.emit('peer_recovery_requested', threads=peers)
                    self.delegated.update(peers)
                return
            self.emit('isolated_stall', threads=overdue)
            return 'stalled'
