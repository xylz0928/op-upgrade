"""编译 watcher（M3）：零 API 轮询已配置 build 的固件系列，检出新版 → 事件 + 可选接 publish。

- 指纹 = last_build 指针整行（同日覆盖可辨）优先，否则最新 tag 名（fetch.build_fingerprint）。
- 首次见到某系列只记基线不报警；`watch` 默认开（build.watch=false 关闭）。
- done_action: notify（默认，仅记事件/通知）| publish（锁空闲时自动跑 publish）| off。
- 发送失败/锁忙绝不阻塞轮询（全部 try/except + 事件记录）。
"""
import threading
import time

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
PHASE_LATE_S = 5400       # 2h30m起：15min一查（覆盖2.5-4.5h完成窗）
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
    return 900                           # 2h30m-6h: 15min


def tick(store, event_log, run_manager, secrets) -> list:
    """跑一轮检查（每源独立节流：平时8h；触发后0-20min每10min；20min-2h30m静默；
    2h30m起每15min；超6h提醒一次）。循环600s仅做本地判定，HTTP 按段节流。"""
    changed = []
    now = time.time()
    for src in store.list_firmware_sources():
        b = src.get("build")
        if not b or b.get("watch", True) is False:
            continue
        # 超6h 未见新指纹 → 一次性提醒 + 清标记（回到平时4h节奏）
        da = str(b.get("dispatched_at") or "")
        if da:
            try:
                from datetime import datetime
                if now - datetime.fromisoformat(da).timestamp() > BUILD_WINDOW_S:
                    b.pop("dispatched_at", None)
                    b["last_fp_check"] = 0
                    store.save()
                    event_log.log("warn", "watcher",
                                  f"编译超时未见新指纹 {src.get('id')}（>{BUILD_WINDOW_S // 3600}h）",
                                  code="watch_timeout", src_id=src.get("id"))
                    continue
            except ValueError:
                pass
        last_chk = float(b.get("last_fp_check") or 0)
        eff = _effective_interval(b, now)
        if eff is None:
            continue                      # 静默段：零请求
        if last_chk and now - last_chk < eff:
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


def start(store, event_log, run_manager, secrets, interval: int = 600) -> None:
    def loop():
        while True:
            time.sleep(interval)
            try:
                tick(store, event_log, run_manager, secrets)
            except Exception as e:
                try:
                    event_log.log("warn", "watcher", f"轮询异常: {e}", code="watch_exc")
                except Exception:
                    pass
    threading.Thread(target=loop, daemon=True, name="build-watcher").start()
