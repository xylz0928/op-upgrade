"""M1 只读探测引擎：设备版本矩阵 / 快照清单 / 固件版本 / PVE 虚机清单。

全部只读：ssh cat、qm guest exec cat、qm listsnapshot、qm list、本地文件 stat/read。
零副作用（不写目标设备、不写 PVE；唯一写入是本项目自己的 JSONL 日志，且仅手动刷新与错误记）。
设计依据：DESIGN.md §3.1（通道有序 failover、重启判定 PVE 化留 M2）。
"""
import time
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from . import sshutil
from .logs import EventLog
from .store import ConfigStore

_DISTRIB_RE = re.compile(r"^DISTRIB_(?:REVISION|RELEASE)=(.*)$", re.M)
_RDATE_RE = re.compile(r"R(\d{4}-\d{2}-\d{2})")
_SNAP_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SNAP_TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")


def _field_value(text: str, field: str) -> str | None:
    """取 /etc/openwrt_release 中 `FIELD='…'` 的值（去引号）；无该字段返回 None。"""
    m = re.search(rf"^{re.escape(field)}=(.*)$", text or "", re.M)
    if not m:
        return None
    return m.group(1).strip().strip("'\"")


def extract_version(text: str, spec: dict | None) -> tuple:
    """按**系列版本读取策略**提取 (date, family_ok, note)（DESIGN §3）。

    - spec 缺省 → 兼容旧行为：双字段抓 `R(\d{4}-\d{2}-\d{2})`，family_ok=True。
    - spec = {field, patterns[], family_regex, family_field?}：
      · field：取值字段——**Official=DISTRIB_RELEASE / LEDE=DISTRIB_REVISION**（两者不同值）
      · patterns：按序尝试；三组捕获（YY.MM.DD，LEDE 新式 `R26.11.22`）→ 归一 `20YY-MM-DD`
      · family_regex：对 family_field（默认 DISTRIB_DESCRIPTION）匹配，失败 = 家族不符
        （LEDE 的 DISTRIB_RELEASE 是裸版本号不可靠 → 家族判定走 DESCRIPTION，学 opota 插件）
    """
    text = text or ""
    fam_ok, note = True, ""
    if spec:
        ff = spec.get("family_field") or "DISTRIB_DESCRIPTION"
        fr = spec.get("family_regex") or ""
        if fr:
            fv = _field_value(text, ff)
            if fv is None or not re.search(fr, fv):
                fam_ok = False
                note = "family-mismatch"
        fv = _field_value(text, spec.get("field") or "")
        if fv is None:
            return "", fam_ok, note or "field-missing"
        for pat in spec.get("patterns") or [r"R(\d{4}-\d{2}-\d{2})"]:
            m = re.search(pat, fv)
            if m:
                g = m.groups()
                if len(g) >= 3:
                    yy, mm, dd = g[0], g[1], g[2]
                    year = f"20{yy}" if len(yy) == 2 else yy
                    date = f"{year}-{int(mm):02d}-{int(dd):02d}"
                else:
                    date = g[0]
                return date, fam_ok, note
        return "", fam_ok, note or "no-date-match"
    # 兼容旧行为（未配置 version 策略的系列）
    for m in _DISTRIB_RE.finditer(text):
        d = _RDATE_RE.search(m.group(1))
        if d:
            return d.group(1), True, ""
    return "", True, ""


def extract_build_date(text: str) -> str:
    """兼容入口：无策略时的双字段 R-日期提取。"""
    return extract_version(text, None)[0]


def series_version_spec(dev: dict, store) -> dict | None:
    """设备所绑固件系列的 version 读取策略（无绑定/无配置 → None=旧行为）。"""
    fid = dev.get("firmware")
    if not fid:
        return None
    for s in store.list_firmware_sources():
        if s.get("id") == fid:
            return s.get("version") or None
    return None


def _dev_key(dev: dict, ch: dict, settings: dict) -> str | None:
    return sshutil.key_path(ch.get("key_ref") or dev.get("key_ref"), settings.get("default_key"))


_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_date(v: str) -> str:
    """版本文件内容必须是单行 YYYY-MM-DD，否则视为无效（防注释头等污染期望版本）。"""
    v = (v or "").strip().splitlines()[0].strip() if (v or "").strip() else ""
    return v if _DATE_ONLY_RE.match(v) else ""


def _read_date_source(src_str: str) -> str:
    """读版本文件：http(s) URL → GET（60s TTL 缓存，零副作用只读，URL 勿指向自身）；否则本地路径。"""
    src_str = (src_str or "").strip()
    if not src_str:
        return ""
    if src_str.startswith("http://") or src_str.startswith("https://"):
        import time as _time
        cache = getattr(_read_date_source, "_cache", None)
        if cache is None:
            cache = _read_date_source._cache = {}
        hit = cache.get(src_str)
        if hit and _time.time() - hit[0] < 60:
            return hit[1]
        val = ""
        try:
            import httpx
            r = httpx.get(src_str, timeout=15, follow_redirects=True)
            if r.status_code < 400:
                val = _clean_date(r.text)
        except Exception:
            val = ""
        cache[src_str] = (_time.time(), val)
        return val
    try:
        with open(src_str, encoding="utf-8") as f:
            return _clean_date(f.read())
    except OSError:
        return ""


def _expected_date(dev: dict, store: ConfigStore) -> str:
    """期望编译日期：
    ① fetch 链上第一个配置了 date_file 的渠道（本地路径或镜像站 URL）
    ② 回落固件系列的 date_file（原有行为）。"""
    fid = dev.get("firmware")
    if not fid:
        return ""
    for src in store.list_firmware_sources():
        if src.get("id") == fid:
            for c in src.get("fetch") or []:
                df = c.get("date_file")
                if df:
                    val = _read_date_source(df)
                    if val:
                        return val
            df = src.get("date_file") or ""
            try:
                with open(df, encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                return ""
    return ""


_TTL: dict = {}   # key -> (ts, value)：状态探测短缓存


def _ttl(key: str, secs: int = 60):
    hit = _TTL.get(key)
    if hit and time.time() - hit[0] < secs:
        return True, hit[1]
    return False, None


def _ttl_put(key: str, val):
    _TTL[key] = (time.time(), val)
    return val


def _remote_size(url: str):
    """HEAD 取远端体积（跟随重定向，零下载；60s 缓存）。失败 → None。"""
    ok, v = _ttl("size:" + url)
    if ok:
        return v
    n = None
    try:
        import httpx
        r = httpx.head(url, timeout=10, follow_redirects=True)
        if r.status_code < 400:
            n = int(r.headers.get("content-length") or 0) or None
    except Exception:
        n = None
    return _ttl_put("size:" + url, n)


def _probe_chain(src: dict) -> dict:
    """按获取链顺序探测「当前版本/大小」：首个可读渠道胜出，并标记获取源
    （via.idx>1 即上游渠道故障的可见信号——正是 failover 的观测点）。"""
    chans = src.get("fetch") or []
    fails = []
    for i, c in enumerate(chans):
        t = (c or {}).get("type")
        via = {"idx": i + 1, "type": t}
        try:
            if t == "local_publish":
                df = c.get("date_file") or src.get("date_file") or ""
                cur = _read_date_source(df) if df else ""
                pub = c.get("file") or src.get("publish_to") or ""
                size = mtime = None
                if pub and os.path.isfile(pub):
                    stt = os.stat(pub)
                    size = stt.st_size
                    mtime = datetime.fromtimestamp(stt.st_mtime) \
                        .astimezone().isoformat(timespec="seconds")
                if cur or size:
                    return {"current": cur, "size": size, "mtime": mtime,
                            "via": via, "error": ""}
            elif t == "http_mirror":
                df = c.get("date_file") or ""
                cur = _read_date_source(df) if df else ""
                if (c.get("url") or "").strip():
                    url = c["url"].strip()
                else:
                    base = (c.get("base_url") or "").rstrip("/")
                    fn = c.get("file") or os.path.basename(src.get("publish_to") or "")
                    url = f"{base}/{fn}" if base and fn else ""
                size = _remote_size(url) if url else None
                if cur or size:
                    return {"current": cur, "size": size, "mtime": None,
                            "via": via, "error": ""}
            elif t == "github_release":
                cur = ""
                lb = c.get("last_build") or {}
                if lb.get("url") and lb.get("key"):
                    ok, d = _ttl("ghdate:" + lb.get("url", "") + "|" + lb.get("key", ""))
                    if not ok:
                        from .fetch import _last_build_date
                        d = _ttl_put("ghdate:" + lb.get("url", "") + "|" + lb.get("key", ""),
                                     _last_build_date(lb["url"], lb["key"]))
                    cur = d or ""
                if not cur:
                    from .fetch import github_latest_tag
                    tkey = "ghtag:" + (c.get("repo") or "") + "|" + (c.get("tag_glob") or "")
                    ok, tag = _ttl(tkey, 300)
                    if not ok:
                        tag = _ttl_put(tkey, github_latest_tag(src, ""))
                    m = re.search(r"R(\d{4}-\d{2}-\d{2})", tag or "")
                    cur = m.group(1) if m else ""
                size = None
                glob = c.get("tag_glob") or ""
                repo = c.get("repo") or ""
                asset = c.get("asset") or os.path.basename(src.get("publish_to") or "")
                if cur and glob.endswith("*") and repo and asset:
                    tag_c = glob[:-1] + cur   # 约定 tag = glob前缀 + 日期
                    size = _remote_size(
                        f"https://github.com/{repo}/releases/download/{tag_c}/{asset}")
                if cur or size:
                    return {"current": cur, "size": size, "mtime": None,
                            "via": via, "error": ""}
            fails.append(f"{i + 1}:{t}")
        except Exception:
            fails.append(f"{i + 1}:{t}")
    if not chans:
        return {"current": "", "size": None, "mtime": None, "via": None, "error": ""}
    return {"current": "", "size": None, "mtime": None, "via": None,
            "error": "获取链全部失败（" + ", ".join(fails) + "）"}


def _apply_version(res: dict, text: str, spec) -> None:
    """按系列策略填 build_date/family_ok/error（家族错配优先于无日期）。"""
    date, fam_ok, note = extract_version(text, spec)
    res["build_date"] = date
    res["family_ok"] = fam_ok
    if not fam_ok:
        res["error"] = "family-mismatch"
    elif not date:
        res["error"] = "no-distrib"
    elif note:
        res["version_note"] = note


def _probe_version(dev: dict, store: ConfigStore, settings: dict) -> dict:
    """按 entry 通道有序 failover 取版本；返回 {online, build_date, via, error}。"""
    res = {"online": False, "build_date": "", "via": "", "error": "",
           "family_ok": True}
    spec = series_version_spec(dev, store)
    tried = []
    for ch in dev.get("entry") or []:
        t = ch.get("type")
        if t in ssh_types(dev):          # direct 不走外网通道（路由模式分流）
            tried.append(t)
            rc, out, err = sshutil.ssh_cmd(
                ch.get("host"), ch.get("port", 22),
                "cat /etc/openwrt_release 2>/dev/null",
                _dev_key(dev, ch, settings), timeout=25, user=ch.get("user") or "root")
            if rc == 0 and out.strip():
                res["online"] = True
                res["via"] = t
                _apply_version(res, out, spec)
                return res
            tried[-1] = f"{t}({rc})"
        elif t == "pve_agent":
            tried.append(t)
            pve = store.pve_host(ch.get("host_ref") or "")
            vmid = ch.get("vmid")
            if not pve or not vmid:
                tried[-1] = f"{t}(bad-ref)"
                continue
            rc, out, err = sshutil.ssh_cmd(
                pve.get("host"), pve.get("port", 22),
                f"qm guest exec {vmid} -- cat /etc/openwrt_release 2>/dev/null",
                sshutil.key_path(pve.get("key_ref"), settings.get("default_key")),
                timeout=30, user=pve.get("user") or "root")
            if rc == 0 and out.strip():
                data = _qm_exec_out(out)
                if data is not None:
                    res["online"] = True
                    res["via"] = t
                    _apply_version(res, data, spec)
                    return res
                tried[-1] = f"{t}(bad-json)"
            else:
                tried[-1] = f"{t}({rc})"
        # pve_console：M1 不自动化（救援线，DESIGN §3.1）
    res["error"] = res["error"] or ("unreachable:" + ",".join(tried) if tried else "no-channel")
    return res


def _qm_exec_out(raw: str) -> str | None:
    """解析 `qm guest exec` 的 JSON 输出，取 out-data（非 0 退出码返回 None）。"""
    try:
        obj = json.loads(raw)
    except ValueError:
        # qm 可能在 JSON 前后带杂行：截取首个 { 到最后一个 }
        try:
            obj = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        except (ValueError, IndexError):
            return None
    if int(obj.get("exitcode", 1)) != 0:
        return None
    return obj.get("out-data") or ""


def route_of(dev: dict) -> str:
    """节点路由模式：direct=仅内网通道；sdwan=内网(隧道)优先+外网回退。
    缺省推断：有 ssh_lan → direct；只有外网 → sdwan（wan-only 设备不能被内网过滤掉）。"""
    r = str(dev.get("route") or "").strip()
    if r in ("direct", "sdwan"):
        return r
    return "direct" if any(c.get("type") == "ssh_lan"
                           for c in dev.get("entry") or []) else "sdwan"


def ssh_types(dev: dict) -> tuple:
    """direct 仅走内网（无内网通道时退化为全通道，避免 wan-only 失联）；sdwan 全通道。"""
    has_lan = any(c.get("type") == "ssh_lan" for c in dev.get("entry") or [])
    if route_of(dev) == "direct" and has_lan:
        return ("ssh_lan",)
    return ("ssh_lan", "ssh_wan")


def probe_snapshots(dev: dict, store: ConfigStore, settings: dict) -> dict | None:
    """快照清单（仅 vm 类、有 pve_agent 通道的设备）；归属按 marker 过滤（DESIGN §4.2）。"""
    ch = next((c for c in (dev.get("entry") or []) if c.get("type") == "pve_agent"), None)
    if not ch:
        return None
    pve = store.pve_host(ch.get("host_ref") or "")
    vmid = ch.get("vmid")
    if not pve or not vmid:
        return {"error": "bad-pve-ref", "items": [], "ours": 0, "theirs": 0}
    rc, out, err = sshutil.ssh_cmd(
        pve.get("host"), pve.get("port", 22), f"qm listsnapshot {vmid}",
        sshutil.key_path(pve.get("key_ref"), settings.get("default_key")),
        timeout=25, user=pve.get("user") or "root")
    if rc != 0:
        return {"error": f"ssh({rc})", "items": [], "ours": 0, "theirs": 0}
    policy = store.get_snapshot_policy()
    markers = [policy.get("marker") or "Updater-"] + list(policy.get("legacy_markers") or [])
    items = []
    for line in out.splitlines():
        toks = line.split()
        if len(toks) < 3:
            continue
        name = toks[1]
        date = time = ""
        for i, tk in enumerate(toks):
            if _SNAP_DATE_RE.match(tk):
                date = tk
                if i + 1 < len(toks) and _SNAP_TIME_RE.match(toks[i + 1]):
                    time = toks[i + 1]
                break
        if not date:
            continue
        items.append({
            "name": name,
            "date": date,
            "time": time,
            "ours": any(name.startswith(m) for m in markers if m),
        })
    items.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
    ours = sum(1 for x in items if x["ours"])
    return {"error": "", "items": items, "ours": ours, "theirs": len(items) - ours}


def probe_device(dev: dict, store: ConfigStore) -> dict:
    settings = store.get_settings()
    ver = _probe_version(dev, store, settings)
    snaps = probe_snapshots(dev, store, settings) if dev.get("kind") == "vm" else None
    expected = _expected_date(dev, store)
    keep = int(store.get_snapshot_policy().get("keep_max") or 3)
    over = bool(snaps and not snaps.get("error") and snaps.get("ours", 0) > keep)
    # 仅"比期望旧"才算需升级；比期望新 = 超前（如 OTA 先行），不算告警
    need_upgrade = bool(ver["online"] and expected and ver["build_date"]
                        and ver["build_date"] < expected)
    return {
        "id": dev.get("id"),
        "name": dev.get("name") or dev.get("id"),
        "kind": dev.get("kind", "bare"),
        "role": dev.get("role", "normal"),
        "group": dev.get("group", ""),
        "firmware": dev.get("firmware", ""),
        "automated": bool(dev.get("automated", True)),
        "flags": list(dev.get("flags") or []),
        "family_ok": bool(ver.get("family_ok", True)),
        "online": ver["online"],
        "build_date": ver["build_date"],
        "expected": expected,
        "via": ver["via"],
        "error": ver["error"],
        "need_upgrade": need_upgrade,
        "snapshots": snaps,
        "snap_over": over,
        "route": route_of(dev),
        "entry": [{"type": c.get("type"), "host": c.get("host", ""),
                   "port": c.get("port", ""), "vmid": c.get("vmid", ""),
                   "host_ref": c.get("host_ref", "")} for c in (dev.get("entry") or [])],
    }


def probe_firmware(store: ConfigStore) -> list:
    """固件系列当前发布状态（本地文件读，零副作用）。"""
    devs = store.list_devices()
    out = []
    for src in store.list_firmware_sources():
        date_file = src.get("date_file") or ""
        publish_to = src.get("publish_to") or ""
        chain = _probe_chain(src)
        cur = chain["current"]
        stat = {"exists": chain["size"] is not None,
                "size": chain["size"] or 0, "mtime": chain["mtime"] or ""}
        out.append({
            "id": src.get("id"),
            "name": src.get("name") or src.get("id"),
            "artifact": src.get("artifact", ""),
            "publish_to": publish_to,
            "date_file": date_file,
            "src_dir": src.get("src_dir") or "",
            "archive_to": src.get("archive_to") or "",
            "current": cur,
            "via": chain["via"],
            "chain_error": chain["error"],
            "file": stat,
            "fetch": src.get("fetch") or [{"type": "local_publish"}],
            "version": src.get("version"),
            "build": src.get("build"),
            "referenced_by": [d.get("id") for d in devs if d.get("firmware") == src.get("id")],
        })
    return out


def list_pve_vms(store: ConfigStore, host_id: str, settings: dict | None = None) -> dict:
    """`qm list` 只读预览（M1 为批量添加铺垫，DESIGN §3.4）。"""
    pve = store.pve_host(host_id)
    if not pve:
        return {"error": "unknown-host", "vms": []}
    settings = settings or store.get_settings()
    rc, out, err = sshutil.ssh_cmd(
        pve.get("host"), pve.get("port", 22), "qm list",
        sshutil.key_path(pve.get("key_ref"), settings.get("default_key")),
        timeout=25, user=pve.get("user") or "root")
    if rc != 0:
        return {"error": f"ssh({rc})", "vms": []}
    vms = []
    for line in out.splitlines():
        toks = line.split()
        if len(toks) < 2 or not toks[0].isdigit():
            continue  # 表头/杂行
        vms.append({
            "vmid": toks[0],
            "name": toks[1],
            "status": toks[2] if len(toks) > 2 else "",
            "mem": toks[3] if len(toks) > 3 else "",
        })
    return {"error": "", "vms": vms}


def collect_status(store: ConfigStore, log: EventLog | None = None,
                   manual: bool = False, on_row=None) -> dict:
    """全舰队并行探测 → 状态矩阵 + 汇总。
    on_row：行级流式回调——每台完成即回调，慢的/重试中的/离线的
    不阻塞已出结果的行上屏。"""
    devs = store.list_devices()
    rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(probe_device, d, store): d for d in devs}
        for fut in as_completed(futs):
            dev = futs[fut]
            try:
                _row = fut.result()
                rows.append(_row)
                if on_row is not None:
                    on_row(_row)
            except Exception as e:  # 单台异常不拖垮整体
                rows.append({
                    "id": dev.get("id"), "name": dev.get("name") or dev.get("id"),
                    "kind": dev.get("kind", "bare"), "role": dev.get("role", "normal"),
                    "group": dev.get("group", ""), "firmware": dev.get("firmware", ""),
                    "online": False, "build_date": "", "expected": "", "via": "",
                    "error": f"probe-exc:{e}", "need_upgrade": False,
                    "snapshots": None, "snap_over": False, "entry": [],
                })
    # 失败节点单独重试：最多3次、每台、间隔5s（瞬时抖动不冤枉在线设备）
    failed = [r for r in rows if not r.get("online")]
    if failed:
        pos = {r.get("id"): i for i, r in enumerate(rows)}
        by_id = {d.get("id"): d for d in devs}
        def _retry_one(dev):
            """单台重试：3次、间隔5s；恢复即返回 (id, row|None, attempt)。"""
            did = dev.get("id")
            for attempt in (1, 2, 3):
                time.sleep(5)
                try:
                    nr = probe_device(dev, store)
                except Exception:
                    nr = None
                if nr and nr.get("online"):
                    return did, nr, attempt
            return did, None, 0

        # 并行重试（全局负载审计定案）：串行版耗时 = 失败台数 × (5s×3 + 探测超时)
        # 叠加——实测1台离线就把全量刷新拖到74s、3台将破2分钟；
        # 并行后墙钟 ≈ max(5s×3 + 单台探测)，与失败台数无关。
        todo = [by_id[r.get("id")] for r in failed if r.get("id") in by_id]
        with ThreadPoolExecutor(max_workers=8) as ex2:
            for did, nr, attempt in ex2.map(_retry_one, todo):
                if nr is not None:
                    rows[pos[did]] = nr
                    if on_row is not None:
                        on_row(nr)                # 重试恢复 → 再推一次该行
                    if log is not None:
                        log.log("info", "status",
                                f"{did} 探测重试后恢复（第{attempt}次）",
                                code="probe_retry_ok", device=did)
                elif log is not None:
                    log.log("warn", "status",
                            f"{did} 探测失败，已重试3次仍不可达",
                            code="probe_retry_fail", device=did)

    order = {d.get("id"): i for i, d in enumerate(devs)}
    rows.sort(key=lambda r: order.get(r.get("id"), 999))
    firmware = probe_firmware(store)
    summary = {
        "total": len(rows),
        "online": sum(1 for r in rows if r["online"]),
        "offline": sum(1 for r in rows if not r["online"]),
        "need_upgrade": sum(1 for r in rows if r.get("need_upgrade")),
        "snap_over": sum(1 for r in rows if r.get("snap_over")),
    }
    if log is not None and manual:
        log.log("info", "status", f"手动探测完成：{summary['online']}/{summary['total']} 在线",
                code="status_probe", **summary)
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "summary": summary,
        "devices": rows,
        "firmware": firmware,
        "keep_max": int(store.get_snapshot_policy().get("keep_max") or 3),
    }
