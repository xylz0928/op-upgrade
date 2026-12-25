"""任务系统：全局 flock 串行、run 记录与历史、事件总线（SSE）、confirm token、停止标志。

- 跨进程互斥用 fcntl.flock（非阻塞）：拿不到锁 → Busy（409），一次只跑一个 stage。
- run 记录：runs.json（原子写，保留最近 100 条，含每 run 的事件缓冲供 SSE 回放）。
- 事件同时写 JSONL（events.jsonl 带 run_id，供运行 Tab 搜索）。
- 破坏性阶段（upgrade / publish / snapshot-clean-apply）需一次性 confirm token（TTL 120s）。
- stop 语义（DESIGN §5）：仅在设备开始前 / 触发 sysupgrade 前生效，运行中不硬杀。
"""
import fcntl
import json
import os
import threading
import time
import uuid
from datetime import datetime

# 需要 confirm token 的破坏性阶段
DESTRUCTIVE_STAGES = {"upgrade", "publish", "snapshot-clean"}
CONFIRM_TTL = 120          # 秒
MAX_RUNS = 100
MAX_EVENTS_PER_RUN = 3000  # SSE 回放缓冲上限
BUSY_MSG = "另一个运行正在进行中（全局锁）"


class Busy(RuntimeError):
    pass


class InvalidConfirm(RuntimeError):
    pass


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class RunManager:
    def __init__(self, data_dir: str, event_log=None):
        self.data_dir = data_dir
        self.event_log = event_log
        self.runs_path = os.path.join(data_dir, "runs.json")
        self.lock_path = os.path.join(data_dir, "run.lock")
        os.makedirs(data_dir, exist_ok=True)
        self._lock = threading.Lock()            # 进程内状态互斥
        self._lock_fh = None                     # flock 句柄（持有期间 = 有运行中任务）
        self._subscribers = {}                   # run_id -> [queue.Queue]
        self._tokens = {}                        # token -> (stage, targets, expires_ts)
        self._stop_flags = set()                 # run_id 集合：请求停止
        self.runs = self._load_runs()

    # ---------- 持久化 ----------
    def _load_runs(self) -> list:
        try:
            with open(self.runs_path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (OSError, ValueError):
            pass
        return []

    def _save_runs(self) -> None:
        tmp = self.runs_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.runs[-MAX_RUNS:], f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.runs_path)
        except OSError:
            pass

    # ---------- confirm token ----------
    def prepare(self, stage: str, targets: list) -> str:
        if stage not in DESTRUCTIVE_STAGES:
            return ""
        token = uuid.uuid4().hex[:16]
        with self._lock:
            now = time.time()
            self._tokens = {k: v for k, v in self._tokens.items() if v[2] > now}
            self._tokens[token] = (stage, list(targets or []), now + CONFIRM_TTL)
        return token

    def _consume_token(self, token: str, stage: str, targets: list) -> None:
        if stage not in DESTRUCTIVE_STAGES:
            return
        with self._lock:
            ent = self._tokens.pop(token, None)
        if not ent:
            raise InvalidConfirm("缺少或已过期的一次性确认令牌（先 prepare）")
        estage, etargets, exp = ent
        if time.time() > exp:
            raise InvalidConfirm("确认令牌已过期")
        if estage != stage or etargets != list(targets or []):
            raise InvalidConfirm("确认令牌与请求不匹配")

    # ---------- 订阅（SSE） ----------
    def subscribe(self, run_id: str):
        import queue
        q = queue.Queue()
        with self._lock:
            self._subscribers.setdefault(run_id, []).append(q)
        return q

    def unsubscribe(self, run_id: str, q) -> None:
        with self._lock:
            subs = self._subscribers.get(run_id) or []
            if q in subs:
                subs.remove(q)

    # ---------- 事件 ----------
    def emit(self, run_id: str, event: dict) -> None:
        event = {"ts": _now(), **event}
        with self._lock:
            run = self._find(run_id)
            if run is not None:
                evs = run.setdefault("events", [])
                event["seq"] = len(evs)      # 单调序号：SSE 快照/队列去重用
                evs.append(event)
                if len(evs) > MAX_EVENTS_PER_RUN:
                    del evs[: len(evs) - MAX_EVENTS_PER_RUN]
                subs = list(self._subscribers.get(run_id) or [])
            else:
                subs = []
        for q in subs:
            try:
                q.put_nowait(event)
            except Exception:
                pass
        if self.event_log is not None:
            self.event_log.log(event.get("level", "info"), event.get("source", "run"),
                               event.get("msg", ""), run_id=run_id,
                               **{k: v for k, v in event.items()
                                  if k not in ("ts", "level", "source", "msg")})

    # ---------- run 生命周期 ----------
    def _find(self, run_id: str):
        for r in self.runs:
            if r.get("id") == run_id:
                return r
        return None

    def get(self, run_id: str):
        with self._lock:
            run = self._find(run_id)
            return json.loads(json.dumps(run)) if run else None

    def list(self, limit: int = 50) -> list:
        with self._lock:
            out = []
            for r in reversed(self.runs[-limit:]):
                slim = {k: v for k, v in r.items() if k != "events"}
                slim["event_count"] = len(r.get("events") or [])
                out.append(slim)
            return out

    def active(self):
        with self._lock:
            for r in reversed(self.runs):
                if r.get("status") in ("queued", "running"):
                    return {k: v for k, v in r.items() if k != "events"}
        return None

    def request_stop(self, run_id: str) -> bool:
        with self._lock:
            run = self._find(run_id)
            if run and run.get("status") == "running":
                self._stop_flags.add(run_id)
                return True
        return False

    def should_stop(self, run_id: str) -> bool:
        return run_id in self._stop_flags

    def _acquire_flock(self) -> bool:
        fh = open(self.lock_path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fh = fh
            return True
        except OSError:
            fh.close()
            return False

    def _release_flock(self) -> None:
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_fh.close()
                self._lock_fh = None

    def start(self, stage: str, targets: list, opts: dict, confirm_token: str = "",
              name: str = "", trusted: bool = False) -> dict:
        """校验 + 排队启动。抛 Busy / InvalidConfirm / ValueError。
        trusted=True 仅限进程内调度器（跳过一次性令牌；API 永不传）。"""
        if stage not in ("publish", "snapshot", "snapshot-clean", "upgrade"):
            raise ValueError(f"未知阶段: {stage}")
        # dry-run 零写入 → 免确认令牌；调度器 trusted 同免
        if not (opts or {}).get("dry_run") and not trusted:
            self._consume_token(confirm_token, stage, targets)
        with self._lock:
            for r in reversed(self.runs):
                if r.get("status") in ("queued", "running"):
                    raise Busy(BUSY_MSG)
            run = {
                "id": uuid.uuid4().hex[:12],
                "stage": stage,
                "name": name or stage,
                "targets": list(targets or []),
                "opts": opts or {},
                "trusted": bool(trusted),   # 自动(调度器) True；API 永远 False=手动
                "status": "queued",
                "created_at": _now(),
                "started_at": "",
                "finished_at": "",
                "results": [],
                "events": [],
                "summary": {},
            }
            self.runs.append(run)
            self._save_runs()
        self.emit(run["id"], {"level": "info", "source": "run",
                              "msg": f"运行已排队：{run['name']}",
                              "code": "run_queued", "stage": stage})
        th = threading.Thread(target=self._worker, args=(run["id"],), daemon=True)
        th.start()
        return {k: v for k, v in run.items() if k != "events"}

    def _worker(self, run_id: str) -> None:
        from . import engine  # 延迟导入避免循环依赖
        if not self._acquire_flock():
            with self._lock:
                run = self._find(run_id)
                if run:
                    run["status"] = "failed"
                    run["finished_at"] = _now()
                    run["summary"] = {"error": BUSY_MSG}
                    self._save_runs()
            self.emit(run_id, {"level": "error", "source": "run",
                               "msg": BUSY_MSG, "code": "run_busy"})
            return
        try:
            with self._lock:
                run = self._find(run_id)
                run["status"] = "running"
                run["started_at"] = _now()
                self._save_runs()
            self.emit(run_id, {"level": "info", "source": "run",
                               "msg": "运行开始", "code": "run_start"})
            ctx = engine.StageContext(self, run_id)
            results, summary = engine.dispatch(ctx)
            stopped = self.should_stop(run_id)
            with self._lock:
                run = self._find(run_id)
                run["results"] = results
                run["summary"] = summary
                run["status"] = ("canceled" if stopped
                                 else ("failed" if summary.get("failed") else "success"))
                run["finished_at"] = _now()
                self._save_runs()
            self.emit(run_id, {"level": "info" if not summary.get("failed") else "warn",
                               "source": "run",
                               "msg": f"运行结束：{run['status']}",
                               "code": "run_end", "status": run["status"], **summary})
            self._notify(run)
        except Exception as e:  # 引擎异常不许吞
            with self._lock:
                run = self._find(run_id)
                if run:
                    run["status"] = "failed"
                    run["finished_at"] = _now()
                    run["summary"] = {"error": str(e)[:300]}
                    self._save_runs()
            self.emit(run_id, {"level": "error", "source": "run",
                               "msg": f"运行异常：{e}", "code": "run_exc"})
            try:
                with self._lock:
                    r2 = self._find(run_id)
                if r2:
                    self._notify(r2)
            except Exception:
                pass
        finally:
            self._stop_flags.discard(run_id)
            self._release_flock()

    def _notify(self, run: dict) -> None:
        """run 收尾通知（run 级聚合一条；fail_only 默认）+ 完成钩子。失败绝不阻塞。"""
        try:
            from . import notify as notify_mod
            notify_mod.send_run(self.store, getattr(self, "secrets", None),
                                run, self.event_log)
        except Exception:
            pass
        hook = getattr(self, "on_complete", None)
        if hook:
            try:
                hook(run)
            except Exception:
                pass
