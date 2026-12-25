"""结构化 JSONL 事件日志（M1：写入 + 查询 + 修剪）。

- 单层事件 {ts, level, source, msg, code, ...}；run 信封（run_id/整体状态）M2 起补。
- 双限：30 天 + 容量上限（默认 500MB，超限整档轮转一次）。
- 日志失败绝不阻塞业务（probe/业务异常只丢日志行）。
"""
import json
import os
from datetime import datetime, timedelta

RETENTION_DAYS = 30
MAX_BYTES = 500 * 1024 * 1024


class EventLog:
    def __init__(self, data_dir: str):
        self.dir = os.path.join(data_dir, "logs")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "events.jsonl")
        self._since_trim = 0
        self._startup_trim()

    def log(self, level: str, source: str, msg: str, **fields) -> None:
        rec = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "level": level,
            "source": source,
            "msg": msg,
        }
        rec.update(fields)
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._since_trim += 1
            if self._since_trim >= 500:
                self._since_trim = 0
                self._rotate_if_full()
        except OSError:
            pass

    # ---------- 修剪 ----------
    def _rotate_if_full(self) -> None:
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > MAX_BYTES:
                old = self.path + ".old"
                if os.path.exists(old):
                    os.remove(old)
                os.replace(self.path, old)
        except OSError:
            pass

    def _startup_trim(self) -> None:
        """启动时按龄修剪（30D）；容量超限轮转交给写入侧。"""
        try:
            if not os.path.exists(self.path):
                return
            cutoff = (datetime.now().astimezone() - timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")
            with open(self.path, encoding="utf-8") as f:
                lines = [ln for ln in f if ln.strip()]
            kept = [ln for ln in lines if _field_ts(ln) >= cutoff]
            if len(kept) != len(lines):
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(kept)
                os.replace(tmp, self.path)
        except (OSError, ValueError):
            pass

    # ---------- 查询（M1 运行 Tab 只读视图） ----------
    def query(self, limit: int = 200, q: str = "", level: str = "", sources=()) -> list:
        limit = max(1, min(int(limit or 200), 1000))
        try:
            if not os.path.exists(self.path):
                return []
            with open(self.path, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return []
        out = []
        ql = (q or "").strip().lower()
        for ln in reversed(lines):
            ln = ln.strip()
            if not ln:
                continue
            if level and f'"level": "{level}"' not in ln and f'"level":"{level}"' not in ln:
                continue
            if ql and ql not in ln.lower():
                continue
            try:
                event = json.loads(ln)
                if sources and event.get("source") not in sources:
                    continue
                out.append(event)
            except ValueError:
                continue
            if len(out) >= limit:
                break
        return out


def _field_ts(line: str) -> str:
    """取出事件行的 ts（解析失败按最旧处理，直接返回空串使其被裁掉时不至于误留）。"""
    try:
        return json.loads(line).get("ts") or ""
    except ValueError:
        return ""
