"""Read-only Actions monitor, independent of the NAS job lock and artifact watcher."""
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import quote

import httpx


def _stamp(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return 0


def _local_iso(value):
    """GitHub UTC 时间统一转为当前 Docker 容器的本地时区。"""
    if not value:
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    except (ValueError, TypeError, AttributeError, OverflowError):
        return value


def _done(r):
    return r['status'] in ('completed', 'dispatch_failed', 'dispatch_unconfirmed')


def _interval(age):
    if age < 1200:
        return 600
    if age < 9000:
        return None
    return 900 if age <= 21600 else 3600


def _scope(build):
    return json.dumps([build.get('repo'), build.get('workflow'), build.get('ref') or 'main'])


def _row(sid, at, run_id, status):
    return dict(src_id=sid, run_id=run_id, status=status, conclusion=None, url='',
                started_at=at, updated_at=at, last_checked_at=None)


class CloudBuildMonitor:
    HISTORY_LIMIT = 200

    def __init__(self, store, secrets, event_log):
        self.store, self.secrets, self.log = store, secrets, event_log
        self.path = Path(store.data_dir) / 'cloud_builds.json'
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self._started = self._checking = False
        self.rows, self.clocks = [], {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            self.rows = [r for r in data['rows'] if isinstance(r, dict) and 'status' in r and '_scope' in r]
            self.clocks = data['clocks'] if isinstance(data['clocks'], dict) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self._warn('云编译状态文件不可读，按工作流重新发现')

    def _warn(self, msg, sid=''):
        self.log.log('warn', 'build', msg, code='cloud_check_warn', src_id=sid)

    def _save(self):
        history = sorted((r for r in self.rows if _done(r)), key=lambda r: _epoch(r['updated_at']), reverse=True)
        self.rows = [r for r in self.rows if not _done(r)] + history[:self.HISTORY_LIMIT]
        tmp = self.path.with_suffix('.tmp')
        try:
            with tmp.open('w', encoding='utf-8') as f:
                json.dump({'rows': self.rows, 'clocks': self.clocks}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            self._warn('云编译状态写入失败')

    def snapshot(self):
        with self.lock:
            rows = sorted(self.rows, key=lambda r: _epoch(r['updated_at']), reverse=True)
            def clean(r):
                row = {k: v for k, v in r.items() if not k.startswith('_')}
                for key in ('started_at', 'updated_at', 'last_checked_at'):
                    if row.get(key):
                        row[key] = _local_iso(row[key])
                return row
            return {'active': [clean(r) for r in rows if not _done(r)],
                    'history': [clean(r) for r in rows if _done(r)], 'checking': self._checking}

    def artifact_anchor(self, src_id):
        with self.lock:
            eligible = [r['started_at'] for r in self.rows if r['src_id'] == src_id and
                        r['status'] != 'dispatch_failed' and 0 <= time.time()-_epoch(r['started_at']) <= 21600]
            return max(eligible, key=_epoch, default='')

    def _sources(self):
        return {s['id']: dict(s['build']) for s in self.store.list_firmware_sources()
                if s.get('id') and s.get('build') and s['build'].get('repo') and s['build'].get('workflow')}

    def _clock(self, sid, scope):
        c = self.clocks.get(sid, {})
        if c.get('scope') != scope:
            c = self.clocks[sid] = {'scope':scope}
        return c

    def _record(self, sid, scope, at, error, run_id):
        c = self._clock(sid, scope)
        if c.get('dispatch') == at or any(r.get('_at') == at and r['src_id']==sid and r['_scope']==scope for r in self.rows):
            return
        c['dispatch'] = at
        rid = int(run_id) if str(run_id).isdigit() else None
        row = next((r for r in self.rows if rid and r['run_id']==rid and r['src_id']==sid and r['_scope']==scope), None)
        if row is None:
            row = _row(sid, at, rid, 'dispatch_failed' if error is not None else 'pending')
            row['_scope'] = scope
            self.rows.append(row)
        row['_at'] = at
        if error is None:
            c['last'] = 0
        self._save()

    def dispatched(self, src_id, at, error=None, run_id=None):
        b = self._sources().get(src_id)
        if b:
            with self.lock:
                self._record(src_id, _scope(b), at, error, run_id)
            self.wake.set()

    def start(self):
        with self.lock:
            if self._started:
                return
            self._started = True
        def loop():
            while True:
                self.wake.clear()
                self._check(False)
                self.wake.wait(30)
        threading.Thread(target=loop, daemon=True, name='cloud-build-monitor').start()

    def request_check(self):
        with self.lock:
            if self._checking:
                return False
            self._checking = True
        self.log.log('info', 'build', '手动发起云编译检测', code='cloud_manual')
        threading.Thread(target=self._work, args=(True,), daemon=True, name='cloud-build-check').start()
        return True

    def _check(self, force):
        with self.lock:
            if self._checking:
                return
            self._checking = True
        self._work(force)

    def _work(self, force):
        try:
            sources = self._sources()
            now = time.time()
            # 在任何活动运行到期的同一轮，顺带发现其他工作流的新运行。
            # 先计算再查询，避免源顺序和本轮状态更新影响发现范围。
            with self.lock:
                sweep = any(self._active_due(sid, b, now) for sid, b in sources.items())
            for sid, b in sources.items():
                self._poll(sid, b, force, sweep=sweep)
        except Exception as exc:
            self._warn(f'云编译轮询异常：{type(exc).__name__}')
        finally:
            with self.lock:
                self._checking = False

    def _active_due(self, sid, b, now):
        scope = _scope(b)
        clock = self._clock(sid, scope)
        if now < clock.get('retry_after', 0):
            return False
        active = [r for r in self.rows if r['src_id'] == sid and r['_scope'] == scope and not _done(r)]
        return bool(active) and (not clock.get('last') or any(
            interval is not None and now - clock['last'] >= interval
            for interval in (_interval(now - _epoch(r['started_at'])) for r in active)))

    def _poll(self, sid, b, force, sweep=False):
        now, scope = time.time(), _scope(b)
        with self.lock:
            clock = self._clock(sid, scope)
            # On upgrade, seed a recent pre-monitor dispatch so it is not lost in idle backoff.
            at = b.get('dispatched_at')
            if at and not clock.get('dispatch') and 0 <= now-_epoch(at) <= 21600:
                self._record(sid, scope, at, None, None)
            active = [r for r in self.rows if r['src_id']==sid and r['_scope']==scope and not _done(r)]
            thresholds = [_interval(now-_epoch(r['started_at'])) for r in active] if active else [28800]
            eligible = [v for v in thresholds if v is not None]
            # 首次检查必须识别运行：迁移自旧版本时可能正处于静默段，若直接
            # 按已运行时间节流，就不知道真实 Run ID/状态，重启恢复失效。
            initial = not clock.get('last')
            if not force:
                if now < clock.get('retry_after', 0):
                    return
                if not sweep and not initial and (not eligible or now-clock['last'] < min(eligible)):
                    return
            clock['last'] = now
            known_ids = {r['run_id'] for r in active if r['run_id']}
            self._save()
        try:
            runs = self._remote(b, known_ids)
        except Exception as e:
            delay = 0
            if isinstance(e, httpx.HTTPStatusError):
                resp = e.response
                desc = 'HTTP ' + str(resp.status_code)
                if resp.status_code in (429,403):
                    raw = resp.headers.get('retry-after',''); reset = resp.headers.get('x-ratelimit-reset','')
                    delay = max(600,int(raw) if raw.isdigit() else 0,int(reset)-now if reset.isdigit() else 0)
            else:
                desc = type(e).__name__
            self._warn(f'云编译状态未能确认：{desc}', sid)
            with self.lock:
                # 普通网络错误也要退避，避免后台每 30 秒重试；手动检测可立即重试。
                clock['retry_after'] = now+max(delay, 300)
                self._save()
            return
        with self.lock:
            self._merge(sid, scope, b['repo'], runs, now)
            self._save()

    def _remote(self, b, known_ids):
        repo = b['repo']; ref = b.get('ref') or 'main'
        if not re.fullmatch(r'[\w.-]+/[\w.-]+',repo) or any(x in ('.','..') for x in repo.split('/')):
            raise ValueError('invalid repository')
        token_ref = str(b.get('token_ref') or '')
        token = (self.secrets.get(token_ref[7:]) if token_ref.startswith('secret:') and self.secrets else '') or os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
        headers = {'Accept':'application/vnd.github+json'}
        if token:
            headers['Authorization'] = 'Bearer '+token
        with httpx.Client(base_url='https://api.github.com', headers=headers, timeout=15) as client:
            root = f'/repos/{repo}/actions'; path = f"{root}/workflows/{quote(str(b['workflow']),safe='')}/runs"
            response = client.get(path, params={'branch':ref, 'per_page':30}); response.raise_for_status()
            listed = response.json()['workflow_runs']
            # Only previously bound IDs may be fetched by ID outside the workflow listing.
            for rid in known_ids.difference({r['id'] for r in listed}):
                extra = client.get(f'{root}/runs/{rid}')
                if extra.status_code == 404:
                    continue  # missing is not a build failure
                extra.raise_for_status(); listed.append(extra.json())
            return [r for r in listed if r.get('head_branch')==ref]

    def _merge(self, sid, scope, repo, runs, now):
        local = [r for r in self.rows if r['src_id']==sid and r['_scope']==scope]
        known = {r['run_id']:r for r in local if r['run_id']}
        pending = [r for r in local if not r['run_id'] and not _done(r)]
        candidates = {}
        for p in pending:
            # A dispatch can finish its HTTP round trip slightly after GitHub creates the run.
            candidates[id(p)] = [v['id'] for v in runs if v.get('event')=='workflow_dispatch'
                                 and v['id'] not in known and -30 <= _epoch(v['created_at'])-_epoch(p['_at']) <= 120]
        for g in runs:
            rid = g['id']; r = known.get(rid)
            discovered = False
            if r is None:
                matches = [p for p in pending if rid in candidates[id(p)]]
                if len(matches)==1 and len(candidates[id(matches[0])])==1:
                    r = matches[0]
                else:
                    # 首次发现只接活跃运行；已知运行保留终态更新。不能把工作流的
                    # 历史运行一次性灌进运行页，也不能把普通 push 的旧记录导入历史。
                    if g.get('status') == 'completed':
                        continue
                    r = _row(sid,g['created_at'],rid,g['status']); r['_scope']=scope
                    self.rows.append(r)
                    discovered = True
                known[rid]=r
            previous = (r.get('status'), r.get('conclusion'))
            r.update(run_id=rid, status=g['status'], conclusion=g.get('conclusion'),
                     url=f'https://github.com/{repo}/actions/runs/{rid}',
                     started_at=_local_iso(g.get('run_started_at') or g['created_at']),
                     updated_at=_local_iso(g.get('updated_at') or g['created_at']), last_checked_at=_stamp(now))
            current = (r['status'], r['conclusion'])
            if discovered:
                self.log.log('info', 'build', f"检测到云端编译 {sid} #{rid}：{r['status']}",
                             code='cloud_detect', src_id=sid, run_id=rid, status=r['status'])
            elif previous != current:
                if r['status'] == 'completed':
                    ok = r['conclusion'] == 'success'
                    self.log.log('info' if ok else 'warn', 'build',
                                 f"云端编译结束 {sid} #{rid}：{r['conclusion'] or 'unknown'}",
                                 code='cloud_success' if ok else 'cloud_fail',
                                 src_id=sid, run_id=rid, conclusion=r['conclusion'])
                else:
                    self.log.log('info', 'build', f"云端编译状态 {sid} #{rid}：{r['status']}",
                                 code='cloud_update', src_id=sid, run_id=rid, status=r['status'])
        for p in pending:
            p['last_checked_at'] = _stamp(now)
            if now - _epoch(p['_at']) > 21600:
                p.update(status='dispatch_unconfirmed', conclusion='unconfirmed', updated_at=_stamp(now))
