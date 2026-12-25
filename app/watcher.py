"""编译 watcher（M3）：零 API 轮询已配置 build 的固件系列，检出新版 → 事件 + 可选接 publish。

- 指纹 = last_build 指针整行（同日覆盖可辨）优先，否则最新 tag 名（fetch.build_fingerprint）。
- 首次见到某系列只记基线不报警；`watch` 默认开（build.watch=false 关闭）。
- done_action: notify（默认，仅记事件/通知）| publish（锁空闲时自动跑 publish）| off。
- 发送失败/锁忙绝不阻塞轮询（全部 try/except + 事件记录）。
"""
import threading
import time
from datetime import datetime

from . import fetch as fetch_mod


def _token_for(src: dict, secrets) -> str:
    for c in (src.get("fetch") or []):
        if c.get("type") == "github_release" and str(c.get("token_ref", "")).startswith("secret:") and secrets:
            return secrets.get(c["token_ref"][7:]) or ""
    b = src.get("build") or {}
    tr = str(b.get("token_ref") or "")
    if tr.startswith("secret:") and secrets:
        return secrets.get(tr[7:]) or ""
    return ""


INTERVAL_NORMAL = 28800    # 平时 8h/源（几乎不频繁触发 → 常态成本≈0；外部发起的编译完成检测最多迟8h）
PHASE_FAST_S = 600        # 触发后0-20min：10min一查（防异常早完成/秒失败）
SILENT_UNTIL_S = 9000     # 20min-2h30m：完全静默（经验构建≥2.5h，查了白查）
PHASE_LATE_S = 900        # 2h30m 起：15min 一查
BUILD_WINDOW_S = 6 * 3600  # 构建窗口上限（超时提醒一次）


def _effective_interval(b: dict, now: float):
    """构建感知三段节流：
    平时8h；触发后0-20min→10min；20min-2h30m→静默(None)；2h30m-6h→15min；超6h→回平时。"""
    da = str(b.get("dispatched_at") or "")
    if not da:
        return INTERVAL_NORMAL
    try:
        from datetime import datetime
        age = now - datetime.fromisoformat(da).timestamp()
    except ValueError:
        return INTERVAL_NORMAL
    if age > BUILD_WINDOW_S:
        return INTERVAL_NORMAL
    if age < SILENT_UNTIL_S and age >= 1200:
        return None                      # 静默段：不发任何请求
    if age < 1200:
        return PHASE_FAST_S              # 0-20min: 10min
    return PHASE_LATE_S


def _anchor_time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0


_TICK_LOCK = threading.Lock()
_REQUEST_LOCK = threading.Lock()
_REQUESTED = False


def tick(store, event_log, run_manager, secrets, force: bool = False,
         now: float | None = None) -> list:
    """跑一轮检查（每源独立节流：平时8h；触发后0-20min每10min；20min-2h30m静默；
    2h30m起每15min；超6h提醒一次）。线程定期做本地判定，HTTP 按段节流。"""
    changed = []
    now = now if now is not None else time.time()
    for src in store.list_firmware_sources():
        b = src.get("build")
        if not b or b.get("watch", True) is False:
            continue
        # 外部编译或重启恢复的运行按真实运行年龄进入节流窗口。
        # 云端成功和发布新产物是两件事；即使云编译已结束也能继续查产物。
        monitor = getattr(store, "cloud_monitor", None)
        external = monitor.artifact_anchor(src.get("id")) if monitor is not None else None
        local = b.get("dispatched_at") or ""
        da = max((local, external), key=_anchor_time)
        if _anchor_time(da) <= _anchor_time(b.get("artifact_checked_anchor")):
            da = ""
        if da:
            try:
                if now - datetime.fromisoformat(da).timestamp() > BUILD_WINDOW_S:
                    b.pop("dispatched_at", None)
                    b["artifact_checked_anchor"] = da
                    b["last_fp_check"] = 0
                    store.save()
                    event_log.log("warn", "watcher",
                                  f"编译超时未见新指纹 {src.get('id')}（>{BUILD_WINDOW_S // 3600}h）",
                                  code="watch_timeout", src_id=src.get("id"))
                    continue
            except ValueError:
                pass
        last_chk = float(b.get("last_fp_check") or 0)
        eff = _effective_interval({"dispatched_at": da}, now)
        if eff is None and not force:
            continue                      # 静默段：零请求
        if not force and last_chk and now - last_chk < eff:
            continue                      # 未到本段间隔：零请求
        b["last_fp_check"] = now
        store.save()
        try:
            fp = fetch_mod.build_fingerprint(src, _token_for(src, secrets))
        except Exception as e:
            event_log.log("warn", "watcher", f"指纹获取失败 {src.get('id')}: {e}",
                          code="watch_err", src_id=src.get("id"))
            continue
        if not fp:
            event_log.log("warn", "watcher", f"{src.get('id')} 未取得版本指纹",
                          code="watch_empty", src_id=src.get("id"))
            continue
        seen = b.get("last_seen_fingerprint")
        if not seen:
            b["last_seen_fingerprint"] = fp        # 首见只记基线
            store.save()
            event_log.log("info", "watcher", f"建立版本基线 {src.get('id')}: {fp[:80]}",
                          code="watch_base", src_id=src.get("id"))
            continue
        if fp == seen:
            event_log.log("info", "watcher", f"{src.get('id')} 已检查，版本未变化",
                          code="watch_same", src_id=src.get("id"), interval_s=eff)
            continue
        b["last_seen_fingerprint"] = fp
        if da:
            b["artifact_checked_anchor"] = da
            b.pop("dispatched_at", None)
        store.save()
        changed.append(src.get("id"))
        event_log.log("info", "watcher", f"检出新版本 {src.get('id')}: {fp[:80]}",
                      code="build_new", src_id=src.get("id"))
        action = b.get("done_action") or "notify"
        if action == "publish":
            try:
                run_manager.start("publish", [], {"watch": True}, name="publish(auto)")
                event_log.log("info", "watcher", "已自动排队 publish 运行",
                             code="watch_publish", src_id=src.get("id"))
            except Exception as e:
                event_log.log("warn", "watcher", f"自动 publish 排队失败: {e}",
                             code="watch_busy", src_id=src.get("id"))
    return changed


def _run_tick(store, event_log, run_manager, secrets, force=False):
    with _TICK_LOCK:
        return tick(store, event_log, run_manager, secrets, force=force)


def request_check(store, event_log, run_manager, secrets) -> bool:
    """手动检测只能排队一次；立即查产物，不受低频与静默段限制。"""
    global _REQUESTED
    with _REQUEST_LOCK:
        if _REQUESTED:
            return False
        _REQUESTED = True
    event_log.log("info", "watcher", "手动发起版本检测", code="watch_manual")

    def work():
        global _REQUESTED
        try:
            _run_tick(store, event_log, run_manager, secrets, force=True)
        except Exception as exc:
            try:
                event_log.log("warn", "watcher", f"手动检测异常: {type(exc).__name__}",
                              code="watch_exc")
            except Exception:
                pass
        finally:
            with _REQUEST_LOCK:
                _REQUESTED = False

    threading.Thread(target=work, daemon=True, name="manual-build-watcher").start()
    return True


def start(store, event_log, run_manager, secrets, interval: int = 60) -> None:
    def loop():
        while True:
            time.sleep(interval)
            try:
                _run_tick(store, event_log, run_manager, secrets)
            except Exception as e:
                try:
                    event_log.log("warn", "watcher", f"轮询异常: {e}", code="watch_exc")
                except Exception:
                    pass
    threading.Thread(target=loop, daemon=True, name="build-watcher").start()
