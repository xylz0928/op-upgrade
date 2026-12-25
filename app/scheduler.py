"""结构化计划调度器（M4）：计划是真相源（DESIGN §5），错过只告警、不补跑。

- 支持标准 5 字段 cron 子集：数字、`*`、`a-b`、`*/n`、`a-b/n`、列表 `a,b`；
  dom/dow 双限制时按 vixie 语义取 OR。
- 调度线程 30s tick：到期 → run_manager.start(stage, [], {auto:true}, trusted=True)；
  当时不在（容器停机）→ 记 plan_state + **错过告警**（事件 + notify 例外），不补跑。
- plan_state 持久化 /data/plan_state.json（每 stage 已处理的 fire 时间戳）。

> 相对 DESIGN 初稿（dcron 生成 crontab）的偏离：改为**进程内调度线程**——
> 同进程 trusted 启动（免 HTTP 回环与令牌回环）、错过判定天然、免 crond 依赖；
> 计划仍为结构化真相源，crontab 语义（prev/next 计算）完整保留。
"""
import json
import os
import re
import threading
import time
from datetime import datetime

STAGES = ("publish", "snapshot", "upgrade", "snapshot_clean")

# 计划键（下划线，配置/UI）→ 引擎阶段名（连字符，沿用原脚本名）
STAGE_ALIAS = {"snapshot_clean": "snapshot-clean"}
_FIELD_RE = re.compile(r"^\d+$")


def _match_field(field: str, val: int, lo: int, hi: int) -> bool:
    """单字段匹配：支持 * / a / a-b / */n / a-b/n / a/n / 逗号列表（各段互不污染）。"""
    if field == "*":
        return True
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                continue
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                continue
            a, b = int(x), int(y)
        elif part.isdigit():
            if step == 1:
                if val == int(part):
                    return True
                continue
            a, b = int(part), hi      # "a/n" 语义：从 a 到上限
        else:
            continue
        if a <= val <= b and (val - a) % step == 0:
            return True
    return False


def validate_cron(expr: str) -> str:
    """空串 = 合法（关闭该 stage）；否则返回错误文案。"""
    expr = (expr or "").strip()
    if not expr:
        return ""
    parts = expr.split()
    if len(parts) != 5:
        return "需为 5 字段（分 时 日 月 周）"
    ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    names = ("分钟", "小时", "日", "月", "周")
    for i, (f, (lo, hi)) in enumerate(zip(parts, ranges)):
        # 逐段粗校验：字符集 + 基本结构
        if not re.match(r"^[0-9*,\-/]+$", f):
            return f"{names[i]}字段含非法字符: {f}"
        try:
            for part in f.split(","):
                seg = part.split("/")[0]
                if seg == "*":
                    continue
                if "-" in seg:
                    a, b = seg.split("-", 1)
                    if not (a.isdigit() and b.isdigit()):
                        return f"{names[i]}字段区间非法: {part}"
                    if not (lo <= int(a) <= hi and lo <= int(b) <= hi):
                        return f"{names[i]}字段超出范围 {lo}-{hi}: {part}"
                elif seg.isdigit():
                    if not (lo <= int(seg) <= hi):
                        return f"{names[i]}字段超出范围 {lo}-{hi}: {seg}"
                else:
                    return f"{names[i]}字段非法: {part}"
                if "/" in part:
                    s = part.split("/", 1)[1]
                    if not s.isdigit() or int(s) < 1:
                        return f"{names[i]}步长非法: {part}"
        except Exception as e:
            return f"{names[i]}字段解析失败: {e}"
    return ""


def _day_ok(ts: int, dom: str, mon: str, dow: str) -> bool:
    d = datetime.fromtimestamp(ts)
    dom_star, dow_star = dom == "*", dow == "*"
    cron_dow = (d.weekday() + 1) % 7          # Mon=0 … Sun=6（cron Sun=0/7）
    if not _match_field(mon, d.month, 1, 12):
        return False
    dom_m = _match_field(dom, d.day, 1, 31)
    # dow：7 ≡ 0（周日）——分别按原值与 +7 试配，兼容 "7"、"5-7" 等写法
    dow_m = (_match_field(dow, cron_dow, 0, 7) or
             _match_field(dow, cron_dow + 7, 0, 7))
    if not dom_star and not dow_star:
        return dom_m or dow_m        # vixie：双限制取 OR
    return dom_m and dow_m


def _hours_desc(hour_f: str):
    return sorted({h for h in range(24) if _match_field(hour_f, h, 0, 23)}, reverse=True)


def _minutes_desc(min_f: str):
    return sorted({m for m in range(60) if _match_field(min_f, m, 0, 59)}, reverse=True)


def _minutes_asc(min_f: str):
    return sorted({m for m in range(60) if _match_field(min_f, m, 0, 59)})


def _hours_asc(hour_f: str):
    return sorted({h for h in range(24) if _match_field(hour_f, h, 0, 23)})


def prev_fire(expr: str, now: float) -> int:
    """严格早于 now 的最近一次触发（epoch 秒）；400 天内无 → 0。"""
    parts = expr.split()
    min_f, hour_f, dom, mon, dow = parts
    base = int(now) - (int(now) % 60)
    for day_back in range(0, 401):
        day0 = base - day_back * 86400
        d = datetime.fromtimestamp(day0)
        day_start = datetime(d.year, d.month, d.day).timestamp()
        if not _day_ok(day_start, dom, mon, dow):
            continue
        for h in _hours_desc(hour_f):
            for m in _minutes_desc(min_f):
                ts = day_start + h * 3600 + m * 60
                if ts < now:
                    return int(ts)
    return 0


def next_fire(expr: str, now: float) -> int:
    """严格晚于 now 的最近一次触发（epoch 秒）；400 天内无 → 0。"""
    parts = expr.split()
    min_f, hour_f, dom, mon, dow = parts
    base = int(now) - (int(now) % 60) + 60
    for day_fwd in range(0, 401):
        day0 = base + day_fwd * 86400
        d = datetime.fromtimestamp(day0)
        day_start = datetime(d.year, d.month, d.day).timestamp()
        if not _day_ok(day_start, dom, mon, dow):
            continue
        for h in _hours_asc(hour_f):
            for m in _minutes_asc(min_f):
                ts = day_start + h * 3600 + m * 60
                if ts > now:
                    return int(ts)
    return 0


# --------------------------------------------------------------------------
# 调度线程
# --------------------------------------------------------------------------

def _state_path(data_dir: str) -> str:
    return os.path.join(data_dir, "plan_state.json")


def _load_state(data_dir: str) -> dict:
    try:
        with open(_state_path(data_dir), encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(data_dir: str, state: dict) -> None:
    tmp = _state_path(data_dir) + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, _state_path(data_dir))
    except OSError:
        pass


def tick(store, event_log, run_manager, secrets, now: float | None = None) -> list:
    """跑一轮调度判定（供测试直调）。返回触发的 stage 列表。"""
    from . import notify as notify_mod
    now = now if now is not None else time.time()
    plan = store.get_plan() or {}
    data_dir = getattr(store, "data_dir", "/data")
    state = _load_state(data_dir)
    fired = []
    for stage in STAGES:
        expr = (plan.get(stage) or "").strip()
        if not expr:
            continue
        prev = prev_fire(expr, now)
        if not prev:
            continue
        last = int(state.get(stage) or 0)
        if prev <= last:
            continue
        if last == 0 and now - prev > 120:
            # 首见基线（新装/清状态）：静默记录，不误报“错过”
            state[stage] = prev
            _save_state(data_dir, state)
            continue
        if now - prev <= 120:
            # 到期（±2 分钟窗口内）→ 正常触发
            stage_name = STAGE_ALIAS.get(stage, stage)
            try:
                run_manager.start(stage_name, [], {"auto": True},
                                  trusted=True, name=f"{stage}(cron)")
                fired.append(stage)
                event_log.log("info", "scheduler",
                              f"计划触发 {stage}（{datetime.fromtimestamp(prev):%m-%d %H:%M}）",
                              code="sched_fire", stage=stage)
            except Exception as e:
                event_log.log("warn", "scheduler",
                             f"计划触发 {stage} 失败/被占用: {e}",
                             code="sched_busy", stage=stage)
        else:
            # 错过（当时容器未运行）→ 告警不补跑（DESIGN §5）
            event_log.log("warn", "scheduler",
                          f"计划错过 {stage}（应于 "
                          f"{datetime.fromtimestamp(prev):%m-%d %H:%M} 执行，未补跑）",
                          code="sched_missed", stage=stage)
            _nl = "en" if ((store.get_notify() or {}).get("notify_lang") == "en-US") else "zh"
            if _nl == "en":
                _cs = f"op-upgrade schedule missed · {stage}"
                _cb = (f"Schedule `{stage}` was due at "
                       f"{datetime.fromtimestamp(prev):%Y-%m-%d %H:%M} but the container "
                       f"was down — **not run** (alert only, by design).")
            else:
                _cs = f"op-upgrade 计划错过 · {stage}"
                _cb = (f"计划 `{stage}` 应于 {datetime.fromtimestamp(prev):%Y-%m-%d %H:%M} 执行，"
                       f"当时容器未运行——**未补跑**（按设计仅告警）。")
            notify_mod.send_custom(store, secrets, _cs, _cb, event_log)
        state[stage] = prev
        _save_state(data_dir, state)

    # 定时触发编译：plan.build = {固件源id: cron}，不同 type 各自时间发起；
    # 窗口/首见基线/错过不补跑语义与四阶段一致；失败也记账（防窗口内重复派发）
    bplan = plan.get("build")
    if isinstance(bplan, dict):
        from . import fetch as fetch_mod
        for sid in sorted(bplan.keys()):
            expr = str(bplan.get(sid) or "").strip()
            if not expr:
                continue
            key = f"build:{sid}"
            prev = prev_fire(expr, now)
            if not prev:
                continue
            last = int(state.get(key) or 0)
            if prev <= last:
                continue
            if last == 0 and now - prev > 120:
                state[key] = prev
                _save_state(data_dir, state)
                continue
            if now - prev <= 120:
                try:
                    fetch_mod.dispatch_build(store, secrets, sid, log=event_log)
                    fired.append(key)
                    event_log.log("info", "scheduler",
                                  f"计划触发编译 {sid}"
                                  f"（{datetime.fromtimestamp(prev):%m-%d %H:%M}）",
                                  code="sched_fire", stage=key)
                except Exception as e:
                    event_log.log("warn", "scheduler",
                                 f"计划触发编译 {sid} 失败: {e}",
                                 code="sched_build_fail", stage=key)
            else:
                event_log.log("warn", "scheduler",
                              f"计划错过 编译 {sid}（应于 "
                              f"{datetime.fromtimestamp(prev):%m-%d %H:%M} 执行，未补跑）",
                              code="sched_missed", stage=key)
                _nl = "en" if ((store.get_notify() or {}).get("notify_lang") == "en-US") else "zh"
                if _nl == "en":
                    _cs = f"op-upgrade schedule missed · build:{sid}"
                    _cb = (f"Build schedule `{sid}` was due at "
                           f"{datetime.fromtimestamp(prev):%Y-%m-%d %H:%M} but the container "
                           f"was down — **not run** (alert only, by design).")
                else:
                    _cs = f"op-upgrade 计划错过 · build:{sid}"
                    _cb = (f"编译计划 `{sid}` 应于 "
                           f"{datetime.fromtimestamp(prev):%Y-%m-%d %H:%M} 执行，"
                           f"当时容器未运行——**未补跑**（按设计仅告警）。")
                notify_mod.send_custom(store, secrets, _cs, _cb, event_log)
            state[key] = prev
            _save_state(data_dir, state)
    return fired


def start(store, event_log, run_manager, secrets, interval: int = 30) -> None:
    def loop():
        while True:
            time.sleep(interval)
            try:
                tick(store, event_log, run_manager, secrets)
            except Exception as e:
                try:
                    event_log.log("warn", "scheduler", f"调度轮询异常: {e}",
                                 code="sched_exc")
                except Exception:
                    pass
    threading.Thread(target=loop, daemon=True, name="plan-scheduler").start()
