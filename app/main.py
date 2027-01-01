# op-upgrade — Starlette 应用入口（M1：只读仪表盘）
import asyncio
import hashlib
import threading
import json
import os
import re
import time
from datetime import datetime, timedelta

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.concurrency import run_in_threadpool
from starlette.staticfiles import StaticFiles

from . import i18n, jobs as jobs_mod, logs as logs_mod, notify as notify_mod
from . import scheduler as scheduler_mod, sshutil, status as status_mod
from .secrets import SecretStore
from .store import ConfigStore
from .cloud_builds import CloudBuildMonitor

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("OPUPGRADE_DATA") or os.path.join(PROJECT_DIR, ".data")
WEB_DIR = os.path.join(PROJECT_DIR, "web")

store = ConfigStore(DATA_DIR)
event_log = logs_mod.EventLog(DATA_DIR)
run_manager = jobs_mod.RunManager(DATA_DIR, event_log)


def _status_after_run(run: dict) -> None:
    """run 收尾 → 状态感知分流：
    publish → 期望轻量重算（date_file 本地读，零节点探测，亚秒写新期望）；
    其余阶段（升级改当前版本、快照改计数）→ 后台全量重采。均受单飞锁约束。"""
    try:
        if (run or {}).get("stage") == "publish":
            threading.Thread(target=_expected_light_blocking, daemon=True,
                             name="expected-after-publish").start()
        else:
            threading.Thread(target=_probe_blocking, args=(False,),
                             daemon=True, name="status-after-run").start()
    except Exception:
        pass


run_manager.on_complete = _status_after_run
run_manager.store = store          # 引擎 StageContext 由此取配置
secrets_store = SecretStore(DATA_DIR, event_log)
cloud_monitor = CloudBuildMonitor(store, secrets_store, event_log)
store.cloud_monitor = cloud_monitor
sshutil.set_secret_resolver(secrets_store.materialize)   # key_ref=secret:<id> → 物化路径
run_manager.secrets = secrets_store                      # fetch 渠道 github token 用

# 状态采集策略（2026-12-24 定）：每日定点采集一次 + 手动刷新 + 关键时刻强采；
# 页面永远直接用上次采集结果秒开，绝不因翻页自动重探。
_status_cache = {"ts": 0.0, "data": None}
_status_lock = threading.RLock()  # 单飞（可重入：行回调在采集线程内复用）
_status_subs: list = []           # /api/status/events 订阅队列（sync queue，SSE 轮询取）
_STATUS_FILE = os.path.join(DATA_DIR, "status_cache.json")


def _load_status_cache() -> None:
    """上次采集结果持久化：容器重启（发版/崩溃）后立即可读——
    页面永远秒开显示“上次采集”；冷启动探测只发生在史上第一次。"""
    try:
        with open(_STATUS_FILE, encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("data"):
            _status_cache["ts"] = float(c.get("ts") or 0.0)
            _status_cache["data"] = c["data"]
    except (OSError, ValueError):
        pass


def _save_status_cache() -> None:
    try:
        with open(_STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": _status_cache["ts"], "data": _status_cache["data"]}, f)
    except OSError:
        pass


_load_status_cache()


def _status_publish(evt: dict) -> None:
    """状态事件广播给 SSE 订阅者（任意线程安全；队列满即丢，快照兜底）。"""
    import queue as _q
    for sub in list(_status_subs):
        try:
            sub.put_nowait(evt)
        except _q.Full:
            pass


def _summary_of(data: dict) -> dict:
    devs = data.get("devices") or []
    return {
        "total": len(devs),
        "online": sum(1 for r in devs if r.get("online")),
        "offline": sum(1 for r in devs if not r.get("online")),
        "need_upgrade": sum(1 for r in devs if r.get("need_upgrade")),
        "snap_over": sum(1 for r in devs if r.get("snap_over")),
    }


def _preserve_version(row: dict, prev) -> dict:
    """离线保留最后一次探测的版本（2026-12-25）：设备掉线不再清空 build_date——
    沿用缓存里上一次探测值并打 version_stale 标记；在线行原样。"""
    if (not row.get("online")) and prev and prev.get("build_date") \
            and not row.get("build_date"):
        row["build_date"] = prev["build_date"]
        row["version_stale"] = True
    return row


def _refresh_one_blocking(dev_id: str):
    """单设备定点重采（行内状态/版本格点击触发）：probe_device 单台 →
    行补丁 → SSE row 事件即时上屏；离线沿用最后探测版本。"""
    dev = next((d for d in store.list_devices() if d.get("id") == dev_id), None)
    if not dev:
        return None
    row = status_mod.probe_device(dev, store)
    with _status_lock:
        data = _status_cache.get("data")
        if not isinstance(data, dict) or not data.get("devices"):
            return None
        prev = next((r for r in data["devices"] if r.get("id") == dev_id), None)
        row = _preserve_version(row, prev)
        if prev is not None:
            data["devices"][data["devices"].index(prev)] = row
        else:
            data["devices"].append(row)
        data["summary"] = _summary_of(data)
        _status_cache["ts"] = time.time()
        _save_status_cache()
        _status_publish({"type": "row", "row": row,
                         "summary": data["summary"],
                         "collected": data.get("collected") or 0,
                         "total": data.get("summary", {}).get("total") or 0})
        return row


def _probe_blocking(manual: bool) -> dict:
    with _status_lock:
        devs = store.list_devices()
        data = _status_cache.get("data")
        if not isinstance(data, dict) or not data.get("devices"):
            data = {"generated_at": "", "devices": [], "firmware": [],
                    "summary": _summary_of({"devices": []}),
                    "collecting": True, "collected": 0}
            _status_cache["data"] = data
        data["collecting"] = True
        data["collected"] = 0
        seen = {r.get("id") for r in data.get("devices") or []}

        def on_row(row):
            """行级流式：完成一台上屏一台——慢的/重试中的/离线的
            自己多等，不影响大局。"""
            rid = row.get("id")
            idx = next((i for i, r in enumerate(data["devices"])
                        if r.get("id") == rid), None)
            prev = data["devices"][idx] if idx is not None else None
            row = _preserve_version(row, prev)
            if idx is None:
                data["devices"].append(row)
            else:
                data["devices"][idx] = row
            seen.add(rid)
            data["collected"] = len(seen)
            data["summary"] = _summary_of(data)
            _save_status_cache()
            _status_publish({"type": "row", "row": row,
                             "summary": data["summary"],
                             "collected": len(seen), "total": len(devs)})

        result = status_mod.collect_status(store, event_log, manual=manual,
                                           on_row=on_row)
        # 终态合并前同样保留：全量探测里离线台的最后已知版本不被清空
        prev_map = {r.get("id"): r for r in data.get("devices") or []}
        result["devices"] = [_preserve_version(r, prev_map.get(r.get("id")))
                             for r in result.get("devices") or []]
        data.update(result)
        data["collecting"] = False
        _status_cache["ts"] = time.time()
        _save_status_cache()          # 持久化：重启不丢上次采集
        _status_publish({"type": "done",
                         "data": json.loads(json.dumps(data))})
        return data


def _expected_light_blocking() -> None:
    """发布收尾的期望轻量重算（零设备探测，亚秒完成）。
    期望只依赖固件源 date_file（本地文件读）——新版发布时无需重扫任何节点：
    用缓存里的当前版本 vs 新期望本地重算 need_upgrade；节点当前版本/在线
    仍按低频模型（每日定点 + 关键节点）采集。"""
    with _status_lock:
        data = _status_cache.get("data")
        if not isinstance(data, dict) or not data.get("devices"):
            return                      # 无缓存：留给每日全量（不嵌套锁）
        for row in data["devices"]:
            row["expected"] = status_mod._expected_date(row, store)
            row["need_upgrade"] = bool(row.get("online") and row.get("expected")
                                       and row.get("build_date")
                                       and row["build_date"] < row["expected"])
        data["firmware"] = status_mod.probe_firmware(store)
        s_sum = data.get("summary") or {}
        s_sum["need_upgrade"] = sum(1 for r in data["devices"] if r.get("need_upgrade"))
        data["summary"] = s_sum
        data["expected_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _status_cache["ts"] = time.time()
        _save_status_cache()
        _status_publish({"type": "light",
                         "data": json.loads(json.dumps(data))})


async def _probe_to_cache(manual: bool) -> dict:
    """threadpool 执行全量探测（阻塞 ssh/subprocess 多），不卡事件循环。"""
    return await run_in_threadpool(_probe_blocking, manual)


def _secs_until_daily(hour: int) -> float:
    now = datetime.now().astimezone()
    tgt = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if tgt <= now:
        tgt = tgt + timedelta(days=1)
    return (tgt - now).total_seconds()


def _daily_status_loop() -> None:
    """每日定点全量采集（daemon 线程；失败不影响循环，次日再采）。"""
    hour = int(os.environ.get("OPUPGRADE_STATUS_HOUR") or "8")
    while True:
        time.sleep(_secs_until_daily(hour))
        try:
            _probe_blocking(manual=False)
            event_log.log("info", "sys", f"每日状态采集完成（{hour:02d}:00）",
                          code="status_daily")
        except Exception as e:
            event_log.log("warn", "sys", f"每日状态采集失败: {e}",
                          code="status_daily_fail")


def _app_version() -> str:
    try:
        with open(os.path.join(PROJECT_DIR, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


_ERR_KEYS = {
    "devices 需为字符串数组": "err_ids",
    "device not found": "err_dev_nf",
    "pve host not found": "err_pve_nf",
    "secret not found": "err_secret_nf",
    "firmware source not found": "err_fw_nf",
    "run not found": "err_run_nf",
    "value 为空": "err_val_empty",
    "ssh_key 需为私钥内容（含 -----BEGIN … PRIVATE KEY-----）": "err_sshkey_pem",
    "id 需为小写字母/数字/-_（1-40 位）": "err_id_fmt",
    "id 已存在": "err_id_exists",
    "label 不能为空": "err_label_empty",
    "无可更新字段（fetch/build/路径）": "err_no_fields",
    "无可更新字段": "err_no_fields",
    "slot 需为 src|archive|output": "err_slot",
    "需要 confirm=true": "err_confirm",
    "删除需 confirm=1": "err_confirm",
    "未配置 build": "err_nobuild",
    "channel 需为 none|email|dingtalk": "err_ch_fmt",
    "mode 需为 fail_only|always": "err_mode_fmt",
    "target 需为 email|dingtalk": "err_target_fmt",
    "未知阶段": "err_stage",
    "缺 host（IP/域名）": "err_host",
    "port 需为整数": "err_port_int",
    "port 需在1-65535": "err_port_range",
    "key_ref 需为 secret:<id> 或绝对路径": "err_keyref",
    "节点名（id）仅限字母、数字与 . _ -": "err_pveid_fmt",
    "需要 host_id 与 vmids": "err_import_args",
    "build 需为 {固件源id: cron} 对象": "err_build_shape",
}


def _err(msg: str, code: int = 400, key: str | None = None,
         p: dict | None = None) -> JSONResponse:
    """结构化错误：error=中文原文（回退/日志），err_key+err_params 供前端按语言渲染。"""
    k = key or _ERR_KEYS.get(msg)
    body = {"error": msg}
    if k:
        body["err_key"] = k
    if p:
        body["err_params"] = p
    return JSONResponse(body, status_code=code)


def _resolve_lang(request: Request) -> str:
    st = store.get_settings().get("lang", "auto")
    if st in ("zh", "en"):
        return st
    al = (request.headers.get("accept-language") or "").lower()
    return "zh" if al.startswith("zh") else "en"


# ---------------- API ----------------

async def api_health(request: Request) -> JSONResponse:
    # 零副作用探针：静态应答，不探测任何设备（健康检查专用）
    return JSONResponse({"ok": True, "version": _app_version(), "ts": _now()})


async def api_i18n(request: Request) -> JSONResponse:
    lang = request.query_params.get("lang") or _resolve_lang(request)
    return JSONResponse({"lang": i18n.resolve(lang), "strings": i18n.STRINGS[i18n.resolve(lang)]})


async def api_config(request: Request) -> JSONResponse:
    cfg = store.public_config()
    return JSONResponse({
        "version": _app_version(),
        "lang": store.get_settings().get("lang", "auto"),
        "theme": store.get_settings().get("theme", "auto"),
        "config": cfg,
    })


async def api_device_refresh(request: Request) -> JSONResponse:
    """单设备定点重采：行内状态/版本格点击 → 单台探测 → SSE row 即时上屏。"""
    dev_id = request.path_params["dev_id"]
    if not any(d.get("id") == dev_id for d in store.list_devices()):
        return _err("device not found", 404)
    row = await run_in_threadpool(_refresh_one_blocking, dev_id)
    if row is None:
        return _err("状态缓存未就绪", 503)
    return JSONResponse(row)


async def api_settings(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    st = store.set_settings(body or {})
    event_log.log("info", "sys", "设置已更新", code="settings_update",
                  lang=st.get("lang"), theme=st.get("theme"))
    return JSONResponse(st)


async def api_status(request: Request) -> JSONResponse:
    """状态读取：默认永远返回上次采集结果（秒开，不触发任何探测）；
    refresh=1 = 手动/关键时刻强制重采（阻塞至采集完成）。"""
    refresh = request.query_params.get("refresh") in ("1", "true")
    if not refresh and _status_cache["data"]:
        data = dict(_status_cache["data"])
        data["cached"] = True
        return JSONResponse(data)
    data = await _probe_to_cache(manual=refresh)
    return JSONResponse(data)


async def api_status_partial(request: Request) -> JSONResponse:
    """关键时刻局部重采：只探指定设备（+可选固件区），合并回缓存。
    设备已不在配置（删除场景）→ 摘除其行。全量只走 ?refresh=1 或每日定点。"""
    body = await _body(request)
    ids = body.get("devices")
    with_fw = bool(body.get("firmware"))
    if ids is not None and (not isinstance(ids, list)
                            or not all(isinstance(x, str) for x in ids)):
        return _err("devices 需为字符串数组")
    data = await run_in_threadpool(_partial_blocking, ids, with_fw)
    return JSONResponse(data)


def _partial_blocking(ids, with_fw: bool) -> dict:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with _status_lock:
        data = dict(_status_cache.get("data") or {})
        rows = list(data.get("devices") or [])
        if ids is not None:
            cfg = {d.get("id"): d for d in store.list_devices()}
            cfg_ids = set(cfg)
            probe_ids = [i for i in ids if i in cfg_ids]
            drop_ids = [i for i in ids if i not in cfg_ids]
            probed = {}
            if probe_ids:
                with ThreadPoolExecutor(max_workers=min(8, len(probe_ids))) as ex:
                    futs = {ex.submit(status_mod.probe_device, cfg[i], store): i
                            for i in probe_ids}
                    for fut in as_completed(futs):
                        try:
                            probed[futs[fut]] = fut.result()
                        except Exception:
                            probed[futs[fut]] = None
            new_rows = []
            for r in rows:                       # 原位替换/摘除，保持顺序
                rid = r.get("id")
                if rid in drop_ids:
                    continue
                if rid in probed:
                    if probed[rid]:
                        new_rows.append(probed[rid])
                else:
                    new_rows.append(r)
            for i in probe_ids:                  # 全新设备（新增）→ 追加
                if i not in {r.get("id") for r in rows} and probed.get(i):
                    new_rows.append(probed[i])
            rows = new_rows
        data["devices"] = rows
        if with_fw:
            data["firmware"] = status_mod.probe_firmware(store)
        data["summary"] = {
            "total": len(rows),
            "online": sum(1 for r in rows if r.get("online")),
            "offline": sum(1 for r in rows if not r.get("online")),
            "need_upgrade": sum(1 for r in rows if r.get("need_upgrade")),
            "snap_over": sum(1 for r in rows if r.get("snap_over")),
        }
        # generated_at 仅代表【全量采集】时刻——定点重采不顶替（否则时间戳被单台刷新拉新、
        # 误导“全队数据很新”）；行数据仍是新的，全量时刻由每日/手动 refresh=1 维护
        _status_cache["data"] = data
        _status_cache["ts"] = time.time()
        _save_status_cache()          # 定点重采同样落盘：否则重启回滚到旧文件（丢新行）
        return data


async def api_device_snapshots(request: Request) -> JSONResponse:
    dev_id = request.path_params["dev_id"]
    dev = next((d for d in store.list_devices() if d.get("id") == dev_id), None)
    if not dev:
        return _err("device not found", 404)
    snaps = status_mod.probe_snapshots(dev, store, store.get_settings())
    keep = int(store.get_snapshot_policy().get("keep_max") or 3)
    return JSONResponse({"device": dev_id, "keep_max": keep, **(snaps or {"error": "no-pve"})})


async def api_pve_vms(request: Request) -> JSONResponse:
    host_id = request.path_params["host_id"]
    res = status_mod.list_pve_vms(store, host_id)
    if res.get("error") == "unknown-host":
        return _err("pve host not found", 404)
    # 标记本节点已导入的 VM（前端灰勾示意、不可重复勾选）
    have = {c.get("vmid") for d in store.list_devices()
            for c in (d.get("entry") or [])
            if c.get("type") == "pve_agent" and c.get("host_ref") == host_id}
    for v in res.get("vms") or []:
        v["imported"] = v.get("vmid") in have
    return JSONResponse(res)


async def api_logs(request: Request) -> JSONResponse:
    q = request.query_params.get("q", "")
    level = request.query_params.get("level", "")
    limit = request.query_params.get("limit", "200")
    try:
        limit_i = int(limit)
    except ValueError:
        limit_i = 200
    sources = request.query_params.getlist("source")
    return JSONResponse({"events": event_log.query(limit=limit_i, q=q, level=level, sources=sources)})


# ---------------- 凭据库（M3） ----------------

SECRET_KINDS = ("ssh_key", "password", "token")   # webhook 归通知卡（钉钉），不进凭据库
KEY_MOUNT_DIR = os.environ.get("OPUPGRADE_KEYS_DIR", "/keys")
_KEY_SKIP = {"known_hosts", "config", "authorized_keys", "authorized_keys2", "environment"}


def mounted_keys() -> list:
    """探测 docker 挂载的密钥目录（如 /keys/id_rsa）；目录不存在/为空 → 空列表
    （前端据此**不显示**挂载选项，DESIGN 约定）。"""
    out = []
    try:
        for n in sorted(os.listdir(KEY_MOUNT_DIR)):
            p = os.path.join(KEY_MOUNT_DIR, n)
            if (not os.path.isfile(p) or n in _KEY_SKIP
                    or n.startswith("known_hosts") or n.endswith(".pub")):
                continue
            out.append({"name": n, "path": p})
    except OSError:
        pass
    return out


def _env_secrets() -> list:
    """部署 env 注入的凭据（如 GITHUB_TOKEN）——列表可见、只读，改删走容器 env。"""
    out = []
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        v = (os.environ.get(k) or "").strip()
        if v:
            out.append({"id": k, "kind": "token", "label": k, "source": "env",
                        "last4": ("…" + v[-4:]) if len(v) >= 4 else ""})
    return out


async def api_secrets_list(request: Request) -> JSONResponse:
    # 只回元数据（label/kind/指纹/时间），明文永不回显；附挂载密钥与 env 凭据
    return JSONResponse({"secrets": secrets_store.list(),
                         "mounted_keys": mounted_keys(),
                         "env_secrets": _env_secrets()})


async def api_secrets_create(request: Request) -> JSONResponse:
    body = await _body(request)
    kind = body.get("kind") or ""
    if kind not in SECRET_KINDS:
        return _err(f"kind 需为 {'/'.join(SECRET_KINDS)}", key="err_kinds", p={"kinds": "/".join(SECRET_KINDS)})
    value = body.get("value") or ""
    if not value:
        return _err("value 为空")
    if kind == "ssh_key" and "PRIVATE KEY" not in value:
        return _err("ssh_key 需为私钥内容（含 -----BEGIN … PRIVATE KEY-----）")
    label = (body.get("label") or "").strip()
    if not label and kind == "ssh_key":
        # 自动增序号命名：key-1、key-2…
        existing = [s for s in secrets_store.list() if s["kind"] == "ssh_key"]
        n = len(existing) + 1
        while any(s["label"] == f"key-{n}" for s in existing):
            n += 1
        label = f"key-{n}"
    sid = (body.get("id") or "").strip()
    if not sid:
        base = re.sub(r"[^a-z0-9]+", "-", (body.get("label") or "secret").lower()).strip("-")[:24]
        sid = f"{base or 'secret'}-{os.urandom(2).hex()}"
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,39}$", sid):
        return _err("id 需为小写字母/数字/-_（1-40 位）")
    if secrets_store.list() and any(s["id"] == sid for s in secrets_store.list()):
        return _err("id 已存在", 409)
    try:
        meta = secrets_store.set(sid, kind, label or sid, value)
    except ValueError as e:
        return _err(str(e), key="err_exc", p={"e": str(e)})
    event_log.log("info", "secrets", f"凭据已保存: {sid}（{kind}）",
                  code="secret_create", sid=sid, kind=kind)
    return JSONResponse(meta, status_code=201)


async def api_secrets_update(request: Request) -> JSONResponse:
    """更新凭据：value 非空 → 换值（重加密+重算指纹）；value 留空 → 仅改 kind/label。"""
    sid = request.path_params["sid"]
    body = await _body(request)
    cur = secrets_store.meta(sid)
    if not cur or not cur.get("kind"):
        return _err("secret not found", 404)
    kind = body.get("kind")
    label = body.get("label")
    value = body.get("value") if isinstance(body.get("value"), str) else ""
    if kind is not None and kind not in SECRET_KINDS:
        return _err(f"kind 需为 {'|'.join(SECRET_KINDS)}", key="err_kinds", p={"kinds": "|".join(SECRET_KINDS)})
    if label is not None and not str(label).strip():
        return _err("label 不能为空")
    try:
        if value:
            rec = secrets_store.set(sid, kind or cur["kind"],
                                    str(label).strip() or cur["label"], value)
        else:
            rec = secrets_store.update_meta(
                sid, kind, str(label).strip() if label else None)
    except ValueError as e:
        return _err(str(e), key="err_exc", p={"e": str(e)})
    event_log.log("info", "sys",
                  f"凭据已更新: {sid}（{'换值' if value else '仅改名称/类型'}）",
                  code="secret_update", sid=sid)
    return JSONResponse(rec)


async def api_secrets_delete(request: Request) -> JSONResponse:
    sid = request.path_params["sid"]
    if not secrets_store.delete(sid):
        return _err("secret not found", 404)
    event_log.log("warn", "secrets", f"凭据已删除: {sid}",
                  code="secret_delete", sid=sid)
    return JSONResponse({"deleted": sid})


# ---------------- 固件系列编辑（M3：fetch / build 渠道） ----------------

FETCH_TYPES = ("local_publish", "http_mirror", "github_release")


def validate_fetch(fetch) -> str:
    if not isinstance(fetch, list) or not fetch:
        return "err_fetch_empty", "fetch 需为非空列表", None
    for c in fetch:
        if not isinstance(c, dict):
            return "err_fetch_item", "fetch 项需为对象", None
        t = c.get("type")
        if t not in FETCH_TYPES:
            return "err_fetch_type", f"未知 fetch 类型: {t}", {"t": t}
        if t == "local_publish":
            # 可选双路径覆盖：固件文件 + 版本文件（均须绝对路径）
            for k in ("file", "date_file"):
                v = c.get(k)
                if v and not str(v).startswith("/"):
                    return "err_fetch_abs", f"local_publish {k} 需为绝对路径: {v}", {"k": k, "v": v}
        if t == "http_mirror":
            u = (c.get("url") or "").strip()
            if u and not (u.startswith("http://") or u.startswith("https://")):
                return "err_fetch_url", f"http_mirror url 需为 http(s) URL: {u}", {"u": u}
            if not u and not c.get("base_url"):
                return "err_fetch_need_url", "http_mirror 需填固件 URL（或旧式 base_url）", None
            df = c.get("date_file")
            if df and not (str(df).startswith("http://") or str(df).startswith("https://")
                           or str(df).startswith("/")):
                return "err_fetch_datefile", "http_mirror date_file 需为 URL 或绝对路径", None
        if t == "github_release":
            if not c.get("repo") or "/" not in str(c.get("repo")):
                return "err_fetch_repo", "github_release 缺 repo（owner/name）", None
            if not c.get("tag_glob"):
                return "github_release 缺 tag_glob"
        d = c.get("deliver") or ""
        if d and d not in ("engine", "device"):
            return "deliver 需为 engine|device"
    return None, "", None


def validate_version(v) -> str:
    if v in (None, "", {}):
        return ""
    if not isinstance(v, dict):
        return "err_ver_obj", "version 需为对象或 null", None
    if not isinstance(v.get("field"), str) or not v.get("field"):
        return "err_ver_field", "version 缺 field（如 DISTRIB_RELEASE / DISTRIB_REVISION）", None
    pats = v.get("patterns")
    if pats is not None and (not isinstance(pats, list)
                             or not all(isinstance(p, str) and p for p in pats)):
        return "err_ver_patterns", "patterns 需为非空字符串数组", None
    fr = v.get("family_regex")
    if fr is not None and not isinstance(fr, str):
        return "err_ver_family_rx", "family_regex 需为字符串", None
    ff = v.get("family_field")
    if ff is not None and not isinstance(ff, str):
        return "err_ver_family_fd", "family_field 需为字符串", None
    return None, "", None


def validate_build(build) -> str:
    if build in (None, {}, ""):
        return ""
    if not isinstance(build, dict):
        return "err_build_obj", "build 需为对象或 null", None
    if not build.get("repo") or "/" not in str(build.get("repo")):
        return "err_build_repo", "build 缺 repo（owner/name）", None
    if not build.get("workflow"):
        return "err_build_wf", "build 缺 workflow（文件名，如 build-openwrt-x86.yml）", None
    return None, "", None


async def api_firmware_update(request: Request) -> JSONResponse:
    src_id = request.path_params["src_id"]
    body = await _body(request)
    sources = store.list_firmware_sources()
    idx = next((i for i, s in enumerate(sources) if s.get("id") == src_id), None)
    if idx is None:
        return _err("firmware source not found", 404)
    changed = []
    if "fetch" in body:
        vk, vm, vp = validate_fetch(body["fetch"])
        if vm:
            return _err(vm, key=vk, p=vp)
        sources[idx]["fetch"] = body["fetch"]
        changed.append("fetch")
    if "build" in body:
        vk, vm, vp = validate_build(body["build"])
        if vm:
            return _err(vm, key=vk, p=vp)
        b = body["build"] or None
        if b:
            # 除 repo / workflow / last_build（用户提供）外，其余一律补默认值——
            # 用户只填关键三项即可用（setdefault 不覆盖已选值）
            b.setdefault("ref", "main")
            b.setdefault("inputs", {})
            b.setdefault("done_action", "notify")
            b.setdefault("watch", True)
            b.setdefault("token_ref", "")
        sources[idx]["build"] = b
        changed.append("build")
    if "version" in body:
        vk, vm, vp = validate_version(body["version"])
        if vm:
            return _err(vm, key=vk, p=vp)
        sources[idx]["version"] = body["version"] or None
        changed.append("version")
    # 三路径字段（迁移第三步）：固件临时 / 正式仓库 / 最新产出 + 版本文件
    for k in ("src_dir", "archive_to", "publish_to", "date_file"):
        if k in body:
            v = body[k]
            if not isinstance(v, str) or (v and not v.startswith("/")):
                return _err(f"{k} 需为绝对路径: {v!r}", key="err_abspath", p={"k": k})
            sources[idx][k] = v
            changed.append(k)
    if not changed:
        return _err("无可更新字段（fetch/build/路径）")
    store.save()
    event_log.log("info", "config", f"固件系列已更新: {src_id}（{','.join(changed)}）",
                  code="fw_update", src_id=src_id, fields=changed)
    return JSONResponse(sources[idx])


# ---------------- 固件三路径预览（迁移第三步：查看版本，只读零写入） ----------------

def _sha256_file(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _sums_match(artifact: str, sums_path: str) -> bool | None:
    """比对 sums 文件中该产物的行；缺产物/缺 sums → None（未知）。纯读。"""
    if not artifact or not os.path.isfile(artifact) or not os.path.isfile(sums_path):
        return None
    want = _sha256_file(artifact)
    if want is None:
        return None
    try:
        with open(sums_path, encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1].lstrip("*") == os.path.basename(artifact):
                    return want.lower() == parts[0].lower()
    except OSError:
        return None
    return None


def _mtime_iso(path: str) -> str:
    try:
        return datetime.fromtimestamp(os.stat(path).st_mtime) \
            .astimezone().isoformat(timespec="seconds")
    except OSError:
        return ""


async def api_firmware_preview(request: Request) -> JSONResponse:
    """三路径查看版本：src=待发布版本目录、archive=归档、output=最新产出。
    只读零写入——绝不清理目录（与 publish 的校验删除严格区分）。"""
    src_id = request.path_params["src_id"]
    slot = request.query_params.get("slot", "")
    if slot not in ("src", "archive", "output"):
        return _err("slot 需为 src|archive|output")
    src = next((s for s in store.list_firmware_sources() if s.get("id") == src_id), None)
    if src is None:
        return _err("firmware source not found", 404)
    if slot == "src":
        d = src.get("src_dir") or ""
        if not d or not os.path.isdir(d):
            return JSONResponse({"slot": slot, "path": d,
                                 "error": f"临时路径不存在: {d or '（未配置）'}", "items": []})
        try:
            names = sorted(
                (n for n in os.listdir(d)
                 if n.startswith("20") and os.path.isdir(os.path.join(d, n))),
                reverse=True)[:50]
        except OSError as e:
            return JSONResponse({"slot": slot, "path": d, "error": str(e), "items": []})
        artifact = src.get("artifact") or ""
        items = []
        for i, n in enumerate(names):
            p = os.path.join(d, n)
            art = os.path.join(p, artifact)
            art_ok = bool(artifact) and os.path.isfile(art)
            item = {"name": n, "mtime": _mtime_iso(p),
                    "artifact_exists": art_ok,
                    "artifact_size": os.path.getsize(art) if art_ok else 0,
                    "sums": os.path.isfile(os.path.join(p, "sha256sums")),
                    "newest": i == 0, "sha": None}
            if i == 0:   # 仅最新目录做完整哈希（有界成本）
                item["sha"] = _sums_match(art, os.path.join(p, "sha256sums"))
            items.append(item)
        return JSONResponse({"slot": slot, "path": d, "items": items})
    if slot == "archive":
        d = src.get("archive_to") or ""
        if not d or not os.path.isdir(d):
            return JSONResponse({"slot": slot, "path": d,
                                 "error": f"正式仓库不存在: {d or '（未配置）'}", "items": []})
        try:
            names = sorted(
                (n for n in os.listdir(d) if os.path.isdir(os.path.join(d, n))),
                reverse=True)[:50]
        except OSError as e:
            return JSONResponse({"slot": slot, "path": d, "error": str(e), "items": []})
        items = [{"name": n, "mtime": _mtime_iso(os.path.join(d, n))} for n in names]
        return JSONResponse({"slot": slot, "path": d, "items": items})
    # output：最新产出 stat + 版本文件 + sha 匹配
    pub = src.get("publish_to") or ""
    df = src.get("date_file") or ""
    stat = {"exists": False, "size": 0, "mtime": ""}
    if pub and os.path.isfile(pub):
        stt = os.stat(pub)
        stat = {"exists": True, "size": stt.st_size,
                "mtime": datetime.fromtimestamp(stt.st_mtime)
                          .astimezone().isoformat(timespec="seconds")}
    cur = ""
    if df:
        try:
            with open(df, encoding="utf-8") as f:
                cur = f.read().strip()
        except OSError:
            pass
    return JSONResponse({
        "slot": slot, "path": pub, "date_file": df, "file": stat, "current": cur,
        "sha": _sums_match(pub, pub + ".sha256sums") if pub else None,
        "sums": (pub + ".sha256sums") if pub else "",
    })


# ---------------- 编译触发 / 状态（M3，零 API watcher 见 watcher.py） ----------------

import httpx  # noqa: E402
import urllib.parse as up  # noqa: E402

from . import fetch as fetch_mod, watcher as watcher_mod  # noqa: E402


def _build_token(b: dict) -> str:
    tr = str(b.get("token_ref") or "")
    if tr.startswith("secret:"):
        return secrets_store.get(tr[7:]) or ""
    # 凭据库缺省 → 环境变量兜底（部署时经 env 注入，不落配置）
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""


async def api_cloud_builds(request: Request) -> JSONResponse:
    return JSONResponse(cloud_monitor.snapshot())


async def api_cloud_check(request: Request) -> JSONResponse:
    cloud_monitor.request_check()
    watcher_mod.request_check(store, event_log, run_manager, secrets_store)
    return JSONResponse(cloud_monitor.snapshot(), status_code=202)


async def api_build_trigger(request: Request) -> JSONResponse:
    """workflow_dispatch 触发（唯一需要 REST 的点：1 次低频 POST；token 走凭据库）。"""
    src_id = request.path_params["src_id"]
    body = await _body(request)
    if not body.get("confirm"):
        return _err("需要 confirm=true", 400)
    src = next((s for s in store.list_firmware_sources() if s.get("id") == src_id), None)
    if not src:
        return _err("firmware source not found", 404)
    b = src.get("build")
    if not b:
        return _err("未配置 build", 400)
    try:
        res = fetch_mod.dispatch_build(store, secrets_store, src_id, log=event_log)
    except ValueError as e:
        # 失败必留痕：toast 只闪2.6秒，事件日志才是可追溯的
        event_log.log("error", "build", f"触发编译失败: {e}",
                      code="build_trigger_fail", src_id=src_id)
        return _err(str(e), 502 if "GitHub" in str(e) else 400, key="err_exc", p={"e": str(e)})
    return JSONResponse(res, status_code=202 if res.get("retrying") else 200)


async def api_build_status(request: Request) -> JSONResponse:
    src_id = request.path_params["src_id"]
    src = next((s for s in store.list_firmware_sources() if s.get("id") == src_id), None)
    if not src:
        return _err("firmware source not found", 404)
    b = src.get("build")
    if not b:
        return _err("未配置 build", 400)
    token = _build_token(b)
    try:
        fp = fetch_mod.build_fingerprint(src, token) if token or (b.get("last_build") or {}).get("url") \
            else ("tag:" + (fetch_mod.github_latest_tag(src) or ""))
    except Exception as e:
        fp = ""
        event_log.log("warn", "build", f"指纹获取失败 {src_id}: {e}",
                      code="build_fp_err", src_id=src_id)
    seen = b.get("last_seen_fingerprint") or ""
    return JSONResponse({
        "repo": b.get("repo"), "workflow": b.get("workflow"),
        "pending": bool(seen) and bool(fp) and fp != seen,
        "latest": fp[:160], "seen": seen[:160],
        "has_token": bool(token),
        "done_action": b.get("done_action") or "notify",
        "watch": b.get("watch", True),
    })


# ---------------- 通知配置 / 测试（M3，机制见 notify.py） ----------------

def _notify_public() -> dict:
    cfg = store.get_notify()
    em = dict(cfg.get("email") or {})
    ding = dict(cfg.get("dingtalk") or {})
    return {
        "channel": cfg.get("channel", "none"),
        "mode": cfg.get("mode", "fail_only"),
        "notify_lang": cfg.get("notify_lang", "zh-CN"),
        "email": {k: em.get(k, "") for k in ("host", "port", "user", "from", "to", "ssl")},
        "email_password_set": bool(em.get("password_ref")),
        "dingtalk": {"webhook": ding.get("webhook", ""),
                     "secret_set": bool(ding.get("secret"))},
    }


async def api_notify_get(request: Request) -> JSONResponse:
    return JSONResponse({"settings": _notify_public(),
                         "env": notify_mod.env_info(),
                         "env_fields": notify_mod.env_fields()})


async def api_notify_save(request: Request) -> JSONResponse:
    body = await _body(request)
    ch = body.get("channel")
    if ch is not None and ch not in ("none", "email", "dingtalk"):
        return _err("channel 需为 none|email|dingtalk")
    mode = body.get("mode")
    if mode is not None and mode not in ("fail_only", "always"):
        return _err("mode 需为 fail_only|always")
    patch = {"channel": ch, "mode": mode, "notify_lang": body.get("notify_lang")}
    em = dict(body.get("email") or {})
    pw = em.pop("password", "")
    if pw:
        secrets_store.set("notify-email", "password", "notify-email", pw)
        em["password_ref"] = "secret:notify-email"
    patch["email"] = em
    ding = dict(body.get("dingtalk") or {})
    if not ding.get("secret"):
        ding.pop("secret", None)          # 空 secret 不覆盖已有值
    patch["dingtalk"] = ding
    store.set_notify(patch)
    event_log.log("info", "notify", "通知配置已更新",
                  code="notify_cfg", channel=ch, mode=mode)
    return JSONResponse({"settings": _notify_public()})


async def api_notify_test(request: Request) -> JSONResponse:
    body = await _body(request)
    target = body.get("target")
    if target not in ("email", "dingtalk"):
        return _err("target 需为 email|dingtalk")
    cfg = dict(store.get_notify())
    cfg["channel"] = target
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        notify_mod.send(cfg, secrets_store, "op-upgrade 【测试】",
                        f"op-upgrade 测试消息 · {now}")
    except Exception as e:
        return _err(f"发送失败: {e}", 502, key="err_sendfail", p={"e": str(e)})
    event_log.log("info", "notify", f"测试通知已发送（{target}）",
                  code="notify_test", target=target)
    return JSONResponse({"sent": True, "target": target,
                         "env_override": notify_mod.env_info()["channel"]})


# ---------------- 结构化计划（M4；调度线程见 scheduler.py） ----------------

def _plan_next() -> dict:
    plan = store.get_plan() or {}
    now = time.time()
    out = {}
    for stg in scheduler_mod.STAGES:
        expr = (plan.get(stg) or "").strip()
        nf = scheduler_mod.next_fire(expr, now) if expr else 0
        out[stg] = (datetime.fromtimestamp(nf).isoformat(timespec="minutes")
                    if nf else "")
    b = plan.get("build")
    if isinstance(b, dict):
        out_build = {}
        for sid, expr in b.items():
            expr = (expr or "").strip()
            nf = scheduler_mod.next_fire(expr, now) if expr else 0
            out_build[sid] = (datetime.fromtimestamp(nf).isoformat(timespec="minutes")
                              if nf else "")
        out["build"] = out_build
    return out


async def api_plan_get(request: Request) -> JSONResponse:
    return JSONResponse({"plan": store.get_plan() or {}, "next": _plan_next()})


async def api_plan_save(request: Request) -> JSONResponse:
    body = await _body(request)
    if not body:
        return _err("无可更新字段")
    allowed = set(scheduler_mod.STAGES) | {"build"}
    unknown = [k for k in body if k not in allowed]
    if unknown:
        return _err(f"未知字段: {unknown}（可用: {list(scheduler_mod.STAGES)} + build）", key="err_unknown_fields", p={"fields": str(unknown)})
    for k, v in body.items():
        if k == "build":
            # build = {固件源id: cron}——不同 type 的固件各自定时发起
            if not isinstance(v, dict):
                return _err("build 需为 {固件源id: cron} 对象")
            valid = {x.get("id") for x in store.list_firmware_sources()}
            for sid, expr in v.items():
                if sid not in valid:
                    return _err(f"build: 固件源不存在 {sid}", key="err_build_nosrc", p={"sid": sid})
                if not str(expr or "").strip():
                    continue
                err = scheduler_mod.validate_cron(str(expr))
                if err:
                    return _err(f"build.{sid}: {err}", 400, key="err_cron", p={"field": f"build.{sid}", "err": err})
        else:
            err = scheduler_mod.validate_cron(str(v or ""))
            if err:
                return _err(f"{k}: {err}", 400, key="err_cron", p={"field": k, "err": err})
    patch = {k: (v if k == "build" else str(v or "")) for k, v in body.items()}
    store.set_plan(patch)
    event_log.log("info", "config", f"计划已更新: {body}", code="plan_update")
    return await api_plan_get(request)


# ---------------- 运行（M2） ----------------

STAGES = ("publish", "snapshot", "snapshot-clean", "upgrade")
CHANNEL_TYPES = ("ssh_lan", "ssh_wan", "pve_agent", "pve_console")
FLAG_TYPES = ("require_confirm", "isolation")


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


async def api_runs_prepare(request: Request) -> JSONResponse:
    body = await _body(request)
    stage = body.get("stage") or ""
    if stage not in STAGES:
        return _err("未知阶段")
    targets = body.get("targets") or []
    token = run_manager.prepare(stage, targets)
    return JSONResponse({"token": token,
                         "destructive": stage in jobs_mod.DESTRUCTIVE_STAGES})


async def api_runs_create(request: Request) -> JSONResponse:
    body = await _body(request)
    stage = body.get("stage") or ""
    targets = body.get("targets") or []
    opts = body.get("opts") or {}
    try:
        run = run_manager.start(stage, targets, opts,
                                confirm_token=body.get("confirm_token") or "",
                                name=body.get("name") or "")
    except jobs_mod.Busy as e:
        return _err(str(e), 409, key="err_exc", p={"e": str(e)})
    except jobs_mod.InvalidConfirm as e:
        return _err(str(e), 400, key="err_exc", p={"e": str(e)})
    except ValueError as e:
        return _err(str(e), 400, key="err_exc", p={"e": str(e)})
    return JSONResponse(run, status_code=201)


async def api_runs_list(request: Request) -> JSONResponse:
    limit = int(request.query_params.get("limit") or 50)
    return JSONResponse({"runs": run_manager.list(limit),
                         "active": run_manager.active()})


async def api_runs_active(request: Request) -> JSONResponse:
    return JSONResponse(run_manager.active() or {})


async def api_runs_get(request: Request) -> JSONResponse:
    run = run_manager.get(request.path_params["run_id"])
    if not run:
        return _err("run not found", 404)
    return JSONResponse(run)


async def api_runs_stop(request: Request) -> JSONResponse:
    return JSONResponse({"stopped":
                         run_manager.request_stop(request.path_params["run_id"])})


async def api_status_events(request: Request) -> StreamingResponse:
    """SSE 状态流：先快照（断线重连不丢当前态），再 row/done/light 实时；15s 心跳。"""
    import queue as _q
    q = _q.Queue(maxsize=512)
    _status_subs.append(q)

    async def gen():
        last_ping = time.time()
        try:
            snap = json.loads(json.dumps(_status_cache.get("data") or {}))
            yield f"data: {json.dumps({'type': 'snapshot', 'data': snap}, ensure_ascii=False)}\n\n"
            last_ping = time.time()
            while True:
                while True:
                    try:
                        evt = q.get_nowait()
                    except Exception:
                        break
                    last_ping = time.time()
                    yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                if time.time() - last_ping > 15:
                    yield ": ping\n\n"
                    last_ping = time.time()
                await asyncio.sleep(0.25)
        finally:
            try:
                _status_subs.remove(q)
            except ValueError:
                pass

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


async def api_run_events(request: Request) -> JSONResponse | StreamingResponse:
    """SSE：先回放快照，再接实时队列（seq 去重）；运行结束发 end 后关闭。"""
    run_id = request.path_params["run_id"]
    if not run_manager.get(run_id):
        return _err("run not found", 404)
    q = run_manager.subscribe(run_id)

    async def gen():
        sent, last_ping = 0, time.time()
        try:
            snap = (run_manager.get(run_id) or {}).get("events") or []
            for ev in snap:
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            sent, last_ping = len(snap), time.time()
            while True:
                progressed = False
                while True:
                    try:
                        ev = q.get_nowait()
                    except Exception:
                        break
                    progressed = True
                    if ev.get("seq", -1) < sent:
                        continue
                    sent = ev.get("seq", sent) + 1
                    last_ping = time.time()
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                cur = run_manager.get(run_id) or {}
                if cur.get("status") in ("success", "failed", "canceled") and not progressed:
                    yield f"data: {json.dumps({'type': 'end', 'status': cur.get('status')})}\n\n"
                    return
                if time.time() - last_ping > 15:
                    yield ": ping\n\n"
                    last_ping = time.time()
                await asyncio.sleep(0.3)
        finally:
            run_manager.unsubscribe(run_id, q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ---------------- 设备 CRUD / 导入（M2） ----------------

def validate_device(d: dict) -> tuple:
    """空串 = 合法（DESIGN §3.1 通道规则）。"""
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,39}$", str(d.get("id") or "")):
        return "err_vid", "id 需为小写字母/数字/-_（1-40 位）", None
    if d.get("kind") not in ("vm", "bare"):
        return "err_vkind", "kind 需为 vm 或 bare", None
    if d.get("role", "normal") not in ("normal", "primary"):
        return "err_vrole", "role 需为 normal 或 primary", None
    if d.get("route") and d.get("route") not in ("direct", "sdwan"):
        return "err_vroute", "route 需为 direct 或 sdwan", None
    entry = d.get("entry") or []
    if not entry:
        return "err_ventry", "至少配置一条进入通道", None
    types = [c.get("type") for c in entry]
    for ty in types:
        if ty not in CHANNEL_TYPES:
            return "err_vch_unknown", f"未知通道类型: {ty}", {"ty": ty}
    if len(set(types)) != len(types):
        return "err_ventry_dup", "通道类型重复（每类至多一条）", None
    for c in entry:
        if c.get("type") in ("ssh_lan", "ssh_wan") and not c.get("host"):
            return "err_vssh_host", "ssh 通道缺少 host", None
        if c.get("type") == "pve_agent" and (not c.get("host_ref") or not c.get("vmid")):
            return "err_vpve_ref", "pve_agent 通道缺少 host_ref/vmid", None
    if d.get("kind") == "bare" and any(str(t).startswith("pve") for t in types):
        return "err_vbare_pve", "bare 形态不能配置 pve 类通道", None
    for f in d.get("flags") or []:
        if f not in FLAG_TYPES:
            return "err_vflag", f"未知 flag: {f}", {"f": f}
    if not isinstance(d.get("automated", True), bool):
        return "err_vauto", "automated 需为布尔值", None
    kr = d.get("key_ref")
    if kr and not (str(kr).startswith("secret:") or str(kr).startswith("/")):
        return "err_vkeyref", "key_ref 需为 secret:<id> 或绝对路径（如 /keys/id_rsa）", None
    return None, "", None


async def api_pve_create(request: Request) -> JSONResponse:
    """新增/更新 PVE——导入流程可先加 PVE 再导入，不再依赖先建设备绕行。"""
    body = await _body(request)
    host = str(body.get("host") or "").strip()
    if not host:
        return _err("缺 host（IP/域名）")
    try:
        port = int(body.get("port") or 22)
    except (TypeError, ValueError):
        return _err("port 需为整数")
    if not (1 <= port <= 65535):
        return _err("port 需在1-65535")
    key_ref = str(body.get("key_ref") or "").strip()
    if key_ref and not (key_ref.startswith("secret:") or key_ref.startswith("/")):
        return _err("key_ref 需为 secret:<id> 或绝对路径")
    orig_id = str(body.get("orig_id") or "").strip()   # 编辑改名：按原 id 定位
    explicit = str(body.get("id") or "").strip()
    pves = store.list_pve_hosts()
    if explicit:
        hid = explicit
        if not re.match(r"^[A-Za-z0-9._-]+$", hid):
            return _err("节点名（id）仅限字母、数字与 . _ -")
    else:
        # 未填名称 → 探测 PVE 内主机名（小写直用作 id），失败回落 pve-<地址>
        hid = "pve-" + re.sub(r"[^a-z0-9.]+", "-", host.lower()).strip("-")
        hn = ""
        try:
            rc, out, _ = sshutil.ssh_cmd(host, port, "hostname",
                                         key=sshutil.key_path(key_ref or None,
                                                               store.get_settings().get("default_key")),
                                         timeout=6)
            if rc == 0:
                hn = (out or "").strip().splitlines()[-1].strip().lower()
        except Exception:
            hn = ""
        if hn and re.match(r"^[a-z0-9._-]+$", hn):
            clash = next((h for h in pves if h.get("id") == hn
                          and not (h.get("host") == host and int(h.get("port") or 22) == port)), None)
            if not clash:
                hid = hn
    idx = next((i for i, h in enumerate(pves)
                if h.get("id") == (orig_id or hid)), None)
    if idx is None:
        dup = next((h for h in pves
                    if h.get("host") == host and int(h.get("port") or 22) == port), None)
        if dup:
            return _err(f"该地址已存在: {dup.get('id')}", 409, key="err_addr_dup", p={"id": dup.get("id")})
        rec = {"id": hid, "host": host, "port": port}
        if key_ref:
            rec["key_ref"] = key_ref
        pves.append(rec)
        created = True
    else:
        old_id = pves[idx].get("id")
        rec = {"id": hid, "host": host, "port": port}
        if key_ref:
            rec["key_ref"] = key_ref
        else:
            rec2 = dict(pves[idx]); rec2.update({"id": hid, "host": host, "port": port})
            rec = rec2
        pves[idx] = rec
        created = False
        if old_id and old_id != hid:            # 改名 → 同步设备 entry.host_ref
            for d in store.list_devices():
                for c in (d.get("entry") or []):
                    if c.get("host_ref") == old_id:
                        c["host_ref"] = hid
            event_log.log("info", "config",
                          f"PVE 改名: {old_id} → {hid}（设备引用已同步）",
                          code="pve_rename", host=hid)
    store.save()
    event_log.log("info", "config",
                  f"PVE 已{'新增' if created else '更新'}: {hid}（{host}:{port}）",
                  code="pve_create" if created else "pve_update", host=hid)
    return JSONResponse({**rec, "created": created},
                        status_code=201 if created else 200)


async def api_pve_delete(request: Request) -> JSONResponse:
    if request.query_params.get("confirm") != "1":
        return _err("删除需 confirm=1", 400)
    hid = request.path_params["host_id"]
    used = [d.get("id") for d in store.list_devices()
            for c in (d.get("entry") or []) if c.get("host_ref") == hid]
    if used:
        return _err(f"设备引用中，先移除这些设备的 pve 渠道: {used}", 409, key="err_pve_inuse", p={"devices": str(used)})
    pves = store.list_pve_hosts()
    idx = next((i for i, h in enumerate(pves) if h.get("id") == hid), None)
    if idx is None:
        return _err("pve host not found", 404)
    pves.pop(idx)
    store.save()
    event_log.log("warn", "config", f"PVE 已删除: {hid}", code="pve_delete", host=hid)
    return JSONResponse({"deleted": hid})


async def api_device_create(request: Request) -> JSONResponse:
    body = await _body(request)
    vk, vm, vp = validate_device(body)
    if vm:
        return _err(vm, key=vk, p=vp)
    devs = store.list_devices()
    if any(d.get("id") == body["id"] for d in devs):
        return _err("id 已存在", 409)
    body.setdefault("automated", True)
    body.setdefault("flags", [])
    devs.append(body)
    store.save()
    event_log.log("info", "config", f"设备已创建: {body['id']}",
                  code="dev_create", device=body["id"])
    return JSONResponse(body, status_code=201)


async def api_device_update(request: Request) -> JSONResponse:
    dev_id = request.path_params["dev_id"]
    body = await _body(request)
    devs = store.list_devices()
    idx = next((i for i, d in enumerate(devs) if d.get("id") == dev_id), None)
    if idx is None:
        return _err("device not found", 404)
    if body.get("id") and body.get("id") != dev_id:
        return _err("不允许修改 id", 400)
    body["id"] = dev_id
    # 拖动设置的执行序（order）不在表单里——整替时保留，防止编辑即丢序
    if "order" not in body and isinstance(devs[idx].get("order"), int):
        body["order"] = devs[idx]["order"]
    vk, vm, vp = validate_device(body)
    if vm:
        return _err(vm, key=vk, p=vp)
    devs[idx] = body
    store.save()
    event_log.log("info", "config", f"设备已更新: {dev_id}",
                  code="dev_update", device=dev_id)
    return JSONResponse(body)


async def api_devices_order(request: Request) -> JSONResponse:
    """保存节点拖动顺序：manual 组与自动组各自组内生效（页面先分组，组内 order 升序）。"""
    body = await _body(request)
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        return _err("ids 需为字符串数组")
    devs = store.list_devices()
    by = {d.get("id"): d for d in devs}
    for x in ids:
        if x not in by:
            return _err(f"设备不存在: {x}")
    # manual/auto 各自组内排序（页面先分组后按 order，order 跨组无意义）
    for i, x in enumerate(ids):
        by[x]["order"] = i
    store.save()
    event_log.log("info", "config", f"自动化顺序已保存（{len(ids)} 台）",
                  code="dev_order")
    return JSONResponse({"ordered": ids})


async def api_device_delete(request: Request) -> JSONResponse:
    if request.query_params.get("confirm") != "1":
        return _err("删除需 confirm=1", 400)
    dev_id = request.path_params["dev_id"]
    devs = store.list_devices()
    idx = next((i for i, d in enumerate(devs) if d.get("id") == dev_id), None)
    if idx is None:
        return _err("device not found", 404)
    devs.pop(idx)
    store.save()
    event_log.log("warn", "config", f"设备已删除: {dev_id}",
                  code="dev_delete", device=dev_id)
    return JSONResponse({"deleted": dev_id})


def _import_id(name: str, vmid: str, used: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or f"vm-{vmid}"
    base = base[:40]
    cid, n = base, 1
    while cid in used:
        n += 1
        cid = f"{base}-{n}"[:40]
    return cid


async def api_devices_import(request: Request) -> JSONResponse:
    """经一个 PVE 节点批量添加（qm list 勾选，DESIGN §3.4）。"""
    body = await _body(request)
    host_id = body.get("host_id") or ""
    vmids = [str(v) for v in (body.get("vmids") or [])]
    if not host_id or not vmids:
        return _err("需要 host_id 与 vmids")
    fw_bind = str(body.get("firmware") or "").strip()
    if fw_bind and not any(x.get("id") == fw_bind
                           for x in store.list_firmware_sources()):
        return _err(f"固件系列不存在: {fw_bind}", key="err_fw_missing", p={"id": fw_bind})
    res = status_mod.list_pve_vms(store, host_id)
    if res.get("error") == "unknown-host":
        return _err("pve host not found", 404)
    if res.get("error"):
        return _err(f"qm list 失败: {res['error']}", 502, key="err_qmpull", p={"e": res["error"]})
    vmap = {v["vmid"]: v for v in res["vms"]}
    devs = store.list_devices()
    used = {d.get("id") for d in devs}
    have = {c.get("vmid") for d in devs for c in (d.get("entry") or [])
            if c.get("type") == "pve_agent" and c.get("host_ref") == host_id}
    created, skipped = [], []
    for vmid in vmids:
        v = vmap.get(vmid)
        if not v:
            skipped.append({"vmid": vmid, "reason": "不存在"})
            continue
        if vmid in have:
            skipped.append({"vmid": vmid, "reason": "已导入"})
            continue
        nid = _import_id(v.get("name", ""), vmid, used)
        used.add(nid)
        devs.append({
            "id": nid, "name": v.get("name") or nid, "kind": "vm",
            "role": "normal", "group": "", "automated": True,
            "entry": [{"type": "pve_agent", "host_ref": host_id, "vmid": vmid}],
            "firmware": fw_bind, "verify": {"strategy": "build_date", "parse": "distrib"},
            "flags": [],
        })
        created.append(nid)
    store.save()
    event_log.log("info", "config",
                  f"PVE 导入：创建 {len(created)} 台，跳过 {len(skipped)} 台",
                  code="dev_import", host=host_id, created=created)
    return JSONResponse({"created": created, "skipped": skipped})


async def index(request: Request) -> HTMLResponse:
    """首页：注入版本号（资源 ?v= 缓存穿透）+ no-cache（HTML 永远回源校验）。"""
    try:
        with open(os.path.join(WEB_DIR, "index.html"), encoding="utf-8") as f:
            html = f.read().replace("__VERSION__", _app_version() or "dev")
        # 资源缓存穿透：构建戳 = 前端资产内容哈希（内容变则必变；
        # 不依赖 mtime——镜像层/同步对 mtime 的保留行为不可控，曾导致戳不动、浏览器焊死旧 JS）
        try:
            import hashlib
            h = hashlib.sha256()
            for n in sorted(os.listdir(WEB_DIR)):
                fp = os.path.join(WEB_DIR, n)
                if os.path.isfile(fp):
                    with open(fp, "rb") as f:
                        h.update(n.encode() + b"\0" + f.read())
            bv = h.hexdigest()[:12]
        except (OSError, ValueError):
            bv = "dev"
        html = html.replace("__BV__", bv)
    except OSError:
        return HTMLResponse("index.html missing", status_code=500)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


class _NoCacheMiddleware(BaseHTTPMiddleware):
    """全站 no-cache（带 ETag 条件请求 → 304）：根治静态资源陈旧缓存
    （旧 CSS 缺 .brand .logo 规则时 <img> 回落 300px 撑爆标题栏的事故）。"""

    async def dispatch(self, request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("Cache-Control", "no-cache")
        return resp


routes = [
    Route("/api/health", api_health),
    Route("/api/i18n", api_i18n),
    Route("/api/config", api_config),
    Route("/api/settings", api_settings, methods=["POST"]),
    Route("/api/status", api_status),
    Route("/api/devices/{dev_id}/refresh", api_device_refresh,
          methods=["POST"]),
    Route("/api/status/events", api_status_events),
    Route("/api/status/refresh", api_status_partial, methods=["POST"]),
    Route("/api/devices/{dev_id}/snapshots", api_device_snapshots),
    Route("/api/pve/{host_id}/vms", api_pve_vms),
    Route("/api/pve", api_pve_create, methods=["POST"]),
    Route("/api/pve/{host_id}", api_pve_delete, methods=["DELETE"]),
    Route("/api/logs", api_logs),
    Route("/api/cloud-builds", api_cloud_builds),
    Route("/api/cloud-builds/check", api_cloud_check, methods=["POST"]),
    Route("/api/secrets", api_secrets_list),
    Route("/api/secrets", api_secrets_create, methods=["POST"]),
    Route("/api/secrets/{sid}", api_secrets_update, methods=["PUT"]),
    Route("/api/secrets/{sid}", api_secrets_delete, methods=["DELETE"]),
    Route("/api/notify", api_notify_get),
    Route("/api/notify", api_notify_save, methods=["POST"]),
    Route("/api/notify/test", api_notify_test, methods=["POST"]),
    Route("/api/plan", api_plan_get),
    Route("/api/plan", api_plan_save, methods=["POST"]),
    Route("/api/runs/prepare", api_runs_prepare, methods=["POST"]),
    Route("/api/runs", api_runs_create, methods=["POST"]),
    Route("/api/runs", api_runs_list),
    Route("/api/runs/active", api_runs_active),
    Route("/api/runs/{run_id}/events", api_run_events),
    Route("/api/runs/{run_id}/stop", api_runs_stop, methods=["POST"]),
    Route("/api/runs/{run_id}", api_runs_get),
    Route("/api/devices/import", api_devices_import, methods=["POST"]),
    Route("/api/devices", api_device_create, methods=["POST"]),
    Route("/api/devices/order", api_devices_order, methods=["POST"]),
    Route("/api/devices/{dev_id}", api_device_update, methods=["PUT"]),
    Route("/api/devices/{dev_id}", api_device_delete, methods=["DELETE"]),
    Route("/api/firmware/{src_id}", api_firmware_update, methods=["PUT"]),
    Route("/api/firmware/{src_id}/preview", api_firmware_preview),
    Route("/api/firmware/{src_id}/build/trigger", api_build_trigger, methods=["POST"]),
    Route("/api/firmware/{src_id}/build/status", api_build_status),
    Mount("/static", StaticFiles(directory=WEB_DIR), name="static"),
    Route("/", index),
]

app = Starlette(routes=routes, middleware=[Middleware(_NoCacheMiddleware)])

# 云编译状态与固件产物分别检查，页面读取仅返回缓存。
if os.environ.get("OPUPGRADE_NO_WATCHER") != "1":
    cloud_monitor.start()
    watcher_mod.start(store, event_log, run_manager, secrets_store)
# 结构化计划调度线程（30s tick；OPUPGRADE_NO_SCHED=1 关闭）
if os.environ.get("OPUPGRADE_NO_SCHED") != "1":
    scheduler_mod.start(store, event_log, run_manager, secrets_store)
# 每日状态采集线程（定点全量 + 失败节点重试×3；随 NO_SCHED 一并关闭）
if os.environ.get("OPUPGRADE_NO_SCHED") != "1":
    threading.Thread(target=_daily_status_loop, daemon=True,
                     name="status-daily").start()
