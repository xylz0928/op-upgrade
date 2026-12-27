"""M2 引擎阶段：publish / snapshot / snapshot-clean / upgrade。

- 语义移植自参考脚本（reference/scripts），参数全部来自 config（DESIGN §3）。
- 自动化成员：未显式指定 targets 时只作用于 `automated=true` 的节点（DESIGN §3）。
- 升级状态机结果码（保留原语义）：
    0 成功 / 1 传输失败 / 2 触发失败 / 3 失败但回滚成功 / 4 回滚后仍不可用(或无回滚退路) / 5 已启动但版本不匹配
- 全部写操作仅发生在本阶段函数内；探测复用 status.py（只读）。
"""
import hashlib
import os
import re
import shutil
import subprocess
import time
from datetime import datetime

from . import fetch as fetch_mod
from . import sshutil, status as status_mod
from .store import ConfigStore

VERDIR_RE = re.compile(r"^\d{4}[.-]\d{2}[.-]\d{2}")
SNAPNAME_OK = re.compile(r"^[A-Za-z0-9._-]+$")


# --------------------------------------------------------------------------
# 运行上下文
# --------------------------------------------------------------------------

class StageContext:
    def __init__(self, mgr, run_id: str):
        self.mgr = mgr
        self.run_id = run_id
        run = mgr.get(run_id) or {}
        self.targets: list = run.get("targets") or []
        self.opts: dict = run.get("opts") or {}
        self.trusted: bool = bool(run.get("trusted"))   # True=调度器自动；False=手动（API）
        self.store: ConfigStore = mgr.store
        self.log = mgr.event_log
        self.secrets = getattr(mgr, "secrets", None)
        self.started = time.time()

    def emit(self, msg: str, level: str = "info", code: str = "", **fields) -> None:
        self.mgr.emit(self.run_id, {"level": level, "source": "engine",
                                    "msg": msg, "code": code, **fields})

    def stop(self) -> bool:
        return self.mgr.should_stop(self.run_id)

    @property
    def dry_run(self) -> bool:
        return bool(self.opts.get("dry_run"))


def dispatch(ctx: StageContext):
    stage = (ctx.mgr.get(ctx.run_id) or {}).get("stage")
    fn = {"publish": stage_publish, "snapshot": stage_snapshot,
          "snapshot-clean": stage_snapshot_clean, "upgrade": stage_upgrade}.get(stage)
    if fn is None:
        raise ValueError(f"未知阶段: {stage}")
    results, summary = fn(ctx)
    summary.setdefault("duration_s", round(time.time() - ctx.started, 1))
    summary.setdefault("failed", sum(1 for r in results if r.get("code", 0) != 0))
    summary.setdefault("ok", sum(1 for r in results if r.get("code", 0) == 0))
    summary.setdefault("canceled", 1 if ctx.stop() else 0)
    return results, summary


def _select_devices(ctx: StageContext, vm_only: bool = False,
                    confirm_gated: bool = False) -> list:
    """显式 targets 优先（不过滤）；否则取自动化成员（automated=true）。
    isolation 策略（DESIGN §0）：自动集/批量永不入选，仅“单点名”允许。
    confirm_gated（仅升级阶段传 True）：自动集额外剔除 require_confirm——
    调度是 trusted 无人工确认，require_confirm 类设备不得被 cron 直接升级；快照/清理不受限。"""
    devs = ctx.store.list_devices()
    # 开关只在升级固件时介入（2026-12-25 定调）：manual/isolation/require_confirm
    # 仅 gating 升级；快照与清理是保护动作，不受这些开关约束。
    try:
        stage = ((ctx.mgr.get(ctx.run_id) or {}).get("stage") or "")
    except Exception:
        stage = ""
    gated = stage == "upgrade"
    if ctx.targets:
        want = set(ctx.targets)
        picked = [d for d in devs if d.get("id") in want]
        missing = want - {d.get("id") for d in picked}
        if missing:
            ctx.emit(f"目标不存在: {','.join(sorted(missing))}", level="warn", code="target_missing")
        if gated and len(want) > 1:
            for d in list(picked):
                if "isolation" in (d.get("flags") or []):
                    picked.remove(d)
                    ctx.emit(f"隔离设备不入批量，已剔除: {d.get('id')}",
                             level="warn", code="iso_skip", device=d.get("id"))
    else:
        picked, held = [], []
        for d in devs:
            flags = d.get("flags") or []
            if gated and (not d.get("automated", True) or "isolation" in flags):
                continue
            if confirm_gated and "require_confirm" in flags:
                held.append(d.get("id"))
                continue
            picked.append(d)
        if held:
            ctx.emit(f"require_confirm 设备需人工确认，不入自动化: {','.join(held)}",
                     level="warn", code="confirm_skip")
    if vm_only:
        if ctx.targets:
            # 显式目标：保留（无 pve 通道的由阶段报"无 PVE 通道"）
            picked = [d for d in picked if d.get("kind") == "vm"]
        else:
            # 自动化集：只选真有能力快照的（vm + pve_agent 通道），无能力的静默不参与
            picked = [d for d in picked if d.get("kind") == "vm"
                      and any(c.get("type") == "pve_agent"
                              for c in (d.get("entry") or []))]
    # 排序：拖动设置的 order 升序（页面自上而下=执行序）→ 未排序者殿后
    # → **核心网关(role=primary)永远最后**：网关先动，升级窗口内全网资源会失联
    # → 配置序兜底
    indexed = list(enumerate(picked))
    indexed.sort(key=lambda p: (1 if p[1].get("role") == "primary" else 0,
                                p[1].get("order") if isinstance(p[1].get("order"), int)
                                else 10 ** 6,
                                p[0]))
    return [d for _, d in indexed]


def _any_needs_fw(devs: list, ctx: StageContext) -> bool:
    """范围内是否有“新校验固件”可升：任一设备期望更新/离线/家族不符/无法判定 → True。
    全部已是期望版本且在线 → False（今日无新固件）。"""
    for d in devs:
        expected = status_mod._expected_date(d, ctx.store)
        if not expected:
            return True                      # 无法判定“新”→ 不跳过，宁可跑
        ver = status_mod._probe_version(d, ctx.store, _settings(ctx))
        if not ver.get("online") or not ver.get("family_ok", True):
            return True                      # 离线/错家族 → 让阶段自己去处理
        if (ver.get("build_date") or "") < expected:
            return True                      # 有更新可升
    return False


def _settings(ctx) -> dict:
    return ctx.store.get_settings()


def _ssh_key(ch: dict, dev: dict, ctx: StageContext) -> str | None:
    return sshutil.key_path(ch.get("key_ref") or dev.get("key_ref"),
                            _settings(ctx).get("default_key"))


def _pve_of(dev: dict, ctx: StageContext):
    ch = next((c for c in (dev.get("entry") or []) if c.get("type") == "pve_agent"), None)
    if not ch:
        return None, None
    return ctx.store.pve_host(ch.get("host_ref") or ""), ch.get("vmid")


# --------------------------------------------------------------------------
# sha256 / 版本目录（publish 用；Python 实现避免 busybox sha256sum -c 缺 --ignore-missing）
# --------------------------------------------------------------------------

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sum_for(sums_path: str, filename: str) -> str:
    """从 sha256sums 取该文件哈希（兼容 'hash  name' 与 'hash *name'）。"""
    try:
        with open(sums_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1].lstrip("*") == filename:
                    return parts[0]
    except OSError:
        pass
    return ""


def _upsert_sum(sums_path: str, filename: str, digest: str) -> None:
    lines = []
    try:
        with open(sums_path, encoding="utf-8", errors="replace") as f:
            lines = [ln for ln in f if ln.strip()
                     and (ln.split()[1].lstrip("*") if len(ln.split()) > 1 else "") != filename]
    except OSError:
        pass
    lines.append(f"{digest}  {filename}\n")
    tmp = sums_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.replace(tmp, sums_path)


def _child_ctx(ctx: StageContext, targets, opts) -> StageContext:
    """派生子上下文（同 run，仅 targets/opts 不同）——用于升级成功后的内联清理。"""
    import copy as _copy
    c = _copy.copy(ctx)
    c.targets = list(targets)
    c.opts = dict(opts)
    return c


def _last_upgrade_failed(ctx: StageContext, dev_id: str) -> bool:
    """最近一次包含该设备的 upgrade 运行结果非 0 → True（fail-hold 依据）。"""
    for r in reversed(getattr(ctx.mgr, "runs", []) or []):
        if r.get("stage") != "upgrade":
            continue
        for rec in r.get("results") or []:
            if rec.get("id") == dev_id:
                return rec.get("code", 0) != 0
    return False


# --------------------------------------------------------------------------
# 阶段：publish（移植 1_copy_opimgs + process_firmware）
# --------------------------------------------------------------------------

def stage_publish(ctx: StageContext):
    results = []
    sources = ctx.store.list_firmware_sources()
    if not sources:
        ctx.emit("未配置固件系列", level="warn", code="no_sources")
        return [], {"failed": 1}
    for src in sources:
        sid = src.get("id")
        src_dir = src.get("src_dir") or ""
        artifact = src.get("artifact") or ""
        publish_to = src.get("publish_to") or ""
        date_file = src.get("date_file") or ""
        rec = {"id": sid, "code": 0, "msg": ""}
        # 发布动作挂本地渠道：未启用 local_publish → 不做 临时→正式/直链（配置无关）
        if not any((c or {}).get("type") == "local_publish"
                   for c in (src.get("fetch") or [])):
            rec.update(msg="未启用本地渠道，跳过发布")
            results.append(rec)
            ctx.emit(f"[{sid}] 未启用本地渠道，跳过发布（临时→正式/直链）",
                     code="publish_skip_local", device=sid)
            continue
        if not src_dir or not artifact or not publish_to:
            rec.update(code=1, msg="配置不完整（src_dir/artifact/publish_to）")
            results.append(rec)
            ctx.emit(f"[{sid}] 配置不完整", level="error", code="publish_cfg", device=sid)
            continue
        if not os.path.isdir(src_dir):
            rec.update(code=1, msg=f"源目录不存在: {src_dir}")
            results.append(rec)
            ctx.emit(f"[{sid}] 源目录不存在: {src_dir}", level="error", code="publish_nosrc", device=sid)
            continue

        # 扫版本目录（名以 20 开头，mtime 新→旧）
        try:
            dirs = [os.path.join(src_dir, n) for n in os.listdir(src_dir)
                    if VERDIR_RE.match(n) and os.path.isdir(os.path.join(src_dir, n))]
            dirs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        except OSError as e:
            rec.update(code=1, msg=str(e))
            results.append(rec)
            continue
        ctx.emit(f"[{sid}] 扫描到 {len(dirs)} 个版本目录", code="publish_scan", device=sid)

        chosen = None
        for d in dirs:
            sums = os.path.join(d, "sha256sums")
            art = os.path.join(d, artifact)
            digest = _sum_for(sums, artifact)
            if not digest or not os.path.isfile(art):
                ctx.emit(f"[{sid}] 校验信息缺失，删除目录 {os.path.basename(d)}",
                         level="warn", code="publish_bad", device=sid)
                if not ctx.dry_run:
                    shutil.rmtree(d, ignore_errors=True)
                continue
            actual = _sha256(art)
            if actual != digest:
                ctx.emit(f"[{sid}] sha256 不匹配，删除目录 {os.path.basename(d)}",
                         level="warn", code="publish_bad", device=sid)
                if not ctx.dry_run:
                    shutil.rmtree(d, ignore_errors=True)
                continue
            chosen = (d, art, digest)
            break

        if not dirs:
            # 临时仓无版本目录 = 无新东西可发布（幂等跳过，不算失败——
            # 失败信号保留给“目录在但校验全挂”/配置错/同步失败）
            rec.update(msg="无新版本可发布（跳过）")
            results.append(rec)
            ctx.emit(f"[{sid}] 无新版本可发布（跳过）",
                     code="publish_skip_none", device=sid)
            continue
        if not chosen:
            # 目录存在但全部校验失败 = 推送损坏，真问题
            rec.update(code=1, msg="无有效固件版本")
            results.append(rec)
            ctx.emit(f"[{sid}] 无有效固件版本", level="error", code="publish_none", device=sid)
            continue

        d, art, digest = chosen
        vname = os.path.basename(d)
        m = re.match(r"^(\d{4})[.-](\d{2})[.-](\d{2})", vname)
        vdate = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else \
            datetime.fromtimestamp(os.path.getmtime(d)).strftime("%Y-%m-%d")

        if ctx.dry_run:
            ctx.emit(f"[{sid}] dry-run：将发布 {vname}/{artifact} → {publish_to}（{vdate}）",
                     code="publish_plan", device=sid)
            rec["msg"] = f"dry-run → {vname}"
            results.append(rec)
            continue

        os.makedirs(os.path.dirname(publish_to) or ".", exist_ok=True)
        # 原子发布：同目录临时文件 + os.replace——直链读者（经 SMB 挂载）永远
        # 看到旧版或新版的完整文件，不会读到截断中的半截（copy2 原地写有窗口）
        tmp_pub = publish_to + ".tmp-publish"
        try:
            shutil.copy2(art, tmp_pub)
            os.replace(tmp_pub, publish_to)
        except OSError:
            if os.path.exists(tmp_pub):
                try:
                    os.remove(tmp_pub)
                except OSError:
                    pass
            raise
        if date_file:
            os.makedirs(os.path.dirname(date_file) or ".", exist_ok=True)
            with open(date_file, "w", encoding="utf-8") as f:
                f.write(vdate)
        # 专属校验文件 + 共享 sha256sums（按目标文件名 upsert，多固件共存）
        with open(publish_to + ".sha256sums", "w", encoding="utf-8") as f:
            f.write(f"{digest}  {os.path.basename(publish_to)}\n")
        _upsert_sum(os.path.join(os.path.dirname(publish_to), "sha256sums"),
                    os.path.basename(publish_to), digest)
        ctx.emit(f"[{sid}] 已发布 {vname} → {publish_to}（{vdate}）",
                 code="publish_ok", device=sid)

        # 归档（rsync，镜像内有 rsync）
        archive_to = src.get("archive_to") or ""
        if archive_to:
            if ctx.dry_run:
                ctx.emit(f"[{sid}] dry-run：将归档 → {archive_to}", code="publish_plan", device=sid)
            else:
                os.makedirs(archive_to, exist_ok=True)
                p = subprocess.run(["rsync", "-a", src_dir.rstrip("/") + "/",
                                    archive_to.rstrip("/") + "/"],
                                   capture_output=True, text=True, timeout=3600)
                if p.returncode != 0:
                    ctx.emit(f"[{sid}] 归档失败: {p.stderr[:200]}",
                             level="warn", code="publish_archive_fail", device=sid)
                else:
                    ctx.emit(f"[{sid}] 已归档 → {archive_to}", code="publish_archived", device=sid)

        # 清源：删除所有版本目录（保留架构目录本身）
        for dd in dirs:
            shutil.rmtree(dd, ignore_errors=True)
        ctx.emit(f"[{sid}] 已清理源版本目录（{len(dirs)} 个）",
                 code="publish_cleanup", device=sid)
        rec["msg"] = f"{vname} → {os.path.basename(publish_to)}"
        results.append(rec)

    # 仓库级全树同步（参考原 1_copy_opimgs：整个临时仓镜像到正式仓——受控系列之外的
    # 内容也传递；排除 *.tmp/*.part（原脚本同款）与 @eaDir（存储系统缩略图目录），不删除目标侧）
    st_cfg = _settings(ctx)
    temp_root = (st_cfg.get("temp_root") or "").rstrip("/")
    archive_root = (st_cfg.get("archive_root") or "").rstrip("/")
    has_local = any((c or {}).get("type") == "local_publish"
                    for src in sources for c in (src.get("fetch") or []))
    if temp_root and archive_root and has_local:
        if ctx.dry_run:
            ctx.emit(f"dry-run：将同步临时仓 → {archive_root}",
                     code="publish_repo_plan")
        elif not os.path.isdir(temp_root):
            ctx.emit(f"临时仓不存在: {temp_root}", level="warn",
                     code="publish_repo_nosrc")
        else:
            p = subprocess.run(
                ["rsync", "-a", "--stats", "--exclude", "*.tmp", "--exclude", "*.part",
                 "--exclude", "@eaDir", temp_root + "/", archive_root + "/"],
                capture_output=True, text=True, timeout=3600)
            if p.returncode != 0:
                ctx.emit(f"仓库同步失败: {(p.stderr or '')[:200]}",
                         level="warn", code="publish_repo_fail")
            else:
                mfiles = re.search(r"Number of regular files copied:\s*(\d+)", p.stdout)
                msize = re.search(r"Total file size:\s*([0-9.]+\s*[kMGT]?B)", p.stdout)
                stats = (f"，本次同步 {mfiles.group(1)} 个文件" if mfiles else "") + \
                        (f"，合计 {msize.group(1).strip()}" if msize else "")
                ctx.emit(f"临时仓已同步 → {archive_root}{stats}（只增不减）",
                         code="publish_repo_synced")
    return results, {}


# --------------------------------------------------------------------------
# 阶段：snapshot（Updater-YYMMDDnn 防重命名，DESIGN §4.2）
# --------------------------------------------------------------------------

def _render_prefix(policy: dict, yymmdd: str) -> str:
    tpl = policy.get("name_template") or "Updater-{yymmdd}{nn}"
    prefix = tpl.split("{nn}")[0]
    return prefix.replace("{yymmdd}", yymmdd)


def next_snapshot_name(ctx: StageContext, pve: dict, vmid: str) -> str:
    policy = ctx.store.get_snapshot_policy()
    yymmdd = datetime.now().strftime("%y%m%d")
    prefix = _render_prefix(policy, yymmdd)
    rc, out, _ = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                 f"qm listsnapshot {vmid}",
                                 sshutil.key_path(pve.get("key_ref"),
                                                      _settings(ctx).get("default_key")),
                                 timeout=25, user=pve.get("user") or "root")
    max_nn = 0
    if rc == 0:
        for line in out.splitlines():
            toks = line.split()
            if len(toks) >= 2:
                m = re.match(rf"^{re.escape(prefix)}(\d{{2}})$", toks[1])
                if m:
                    max_nn = max(max_nn, int(m.group(1)))
    if max_nn >= 99:
        raise RuntimeError(f"当日快照序号已达 99（{prefix}99），拒绝创建")
    return f"{prefix}{max_nn + 1:02d}"


def stage_snapshot(ctx: StageContext):
    results = []
    devs = _select_devices(ctx, vm_only=True)
    # 自动快照的“无新固件即跳过”门（2026-12-25 定调：跳过=信息非错误、活着就不是错
    # → info 级、run 记成功、不触发 fail_only 通知；手动运行永不经过此门）
    if ctx.trusted and not ctx.dry_run and not _any_needs_fw(devs, ctx):
        ctx.emit(f"今日无新校验固件，自动{stage_name('snapshot')}跳过（手动不受限）",
                 code="auto_skip_no_fw", stage="snapshot")
        return [], {"skipped": 1}
    if not devs:
        ctx.emit("无可快照节点（需 kind=vm 且有 pve_agent 通道）",
                 level="warn", code="snapshot_none")
        return [], {"failed": 0}
    for dev in devs:
        if ctx.stop():
            break
        did = dev.get("id")
        pve, vmid = _pve_of(dev, ctx)
        if not pve or not vmid:
            results.append({"id": did, "code": 1, "msg": "无 PVE 通道"})
            continue
        try:
            name = next_snapshot_name(ctx, pve, vmid)
        except RuntimeError as e:
            results.append({"id": did, "code": 1, "msg": str(e)})
            ctx.emit(f"[{did}] {e}", level="error", code="snapshot_noname", device=did)
            continue
        if ctx.dry_run:
            ctx.emit(f"[{did}] dry-run：将创建快照 {name}", code="snapshot_plan", device=did)
            results.append({"id": did, "code": 0, "msg": f"dry-run {name}", "snapshot": name})
            continue
        rc, out, err = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                       f"qm snapshot {vmid} {name}",
                                       sshutil.key_path(pve.get("key_ref"),
                                                            _settings(ctx).get("default_key")),
                                       timeout=120, user=pve.get("user") or "root")
        if rc == 0:
            ctx.emit(f"[{did}] 快照已创建：{name}", code="snapshot_ok", device=did, snapshot=name)
            results.append({"id": did, "code": 0, "msg": name, "snapshot": name})
        else:
            msg = (err or out or f"rc={rc}").strip()[:200]
            ctx.emit(f"[{did}] 快照创建失败: {msg}", level="error",
                     code="snapshot_fail", device=did)
            results.append({"id": did, "code": 1, "msg": msg})
    return results, {}


# --------------------------------------------------------------------------
# 阶段：snapshot-clean（仅 ours、默认 dry-run、新→旧逐条删，DESIGN §4.3）
# --------------------------------------------------------------------------

def stage_snapshot_clean(ctx: StageContext):
    apply = bool(ctx.opts.get("apply"))      # 无 apply = dry-run 预览
    results = []
    devs = _select_devices(ctx, vm_only=True)
    policy = ctx.store.get_snapshot_policy()
    keep = int(ctx.opts.get("keep_max") or policy.get("keep_max") or 3)  # 单次可覆盖
    for dev in devs:
        if ctx.stop():
            break
        did = dev.get("id")
        # fail-hold：scheduled/auto 清理跳过“最近一次升级失败”的设备（手动不受限，DESIGN §4.3）
        if ctx.opts.get("auto") and _last_upgrade_failed(ctx, did):
            ctx.emit(f"[{did}] 上次升级失败，自动清理暂停（fail-hold）",
                     level="warn", code="clean_failhold", device=did)
            results.append({"id": did, "code": 0, "msg": "fail-hold 跳过",
                            "skipped": True})
            continue
        snaps = status_mod.probe_snapshots(dev, ctx.store, _settings(ctx)) or {}
        if snaps.get("error"):
            results.append({"id": did, "code": 1, "msg": snaps["error"]})
            continue
        ours = [s for s in snaps.get("items") if s.get("ours")]  # 已按新→旧排序
        keep_items, del_items = ours[:keep], ours[keep:]
        if not del_items:
            ctx.emit(f"[{did}] 本项目快照 {len(ours)} 个，未超保留数 {keep}",
                     code="clean_none", device=did)
            results.append({"id": did, "code": 0, "msg": f"保留 {len(ours)}/{keep}",
                            "keep": len(ours), "delete": []})
            continue
        if not apply:
            ctx.emit(f"[{did}] 预览：保留 {[s['name'] for s in keep_items]}，"
                     f"将删除 {[s['name'] for s in del_items]}",
                     code="clean_preview", device=did)
            results.append({"id": did, "code": 0, "msg": f"预览删除 {len(del_items)}",
                            "keep": len(keep_items),
                            "delete": [s["name"] for s in del_items], "applied": False})
            continue
        pve, vmid = _pve_of(dev, ctx)
        if not pve or not vmid:
            results.append({"id": did, "code": 1, "msg": "无 PVE 通道"})
            continue
        deleted, failed = [], []
        for s in del_items:                      # 新→旧逐条（单子节点重挂，实测安全序）
            name = s["name"]
            if not SNAPNAME_OK.match(name):
                failed.append(name)
                continue
            rc, _, _ = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                       f"qm delsnapshot {vmid} {name}",
                                       sshutil.key_path(pve.get("key_ref"),
                                                            _settings(ctx).get("default_key")),
                                       timeout=60, user=pve.get("user") or "root")
            (deleted if rc == 0 else failed).append(name)
        ctx.emit(f"[{did}] 清理完成：删除 {len(deleted)}，失败 {len(failed)}",
                 level="warn" if failed else "info", code="clean_done", device=did)
        results.append({"id": did, "code": 1 if failed else 0,
                        "msg": f"删 {len(deleted)} 败 {len(failed)}",
                        "keep": len(keep_items), "delete": deleted, "failed": failed,
                        "applied": True})
    return results, {}


# --------------------------------------------------------------------------
# 阶段：upgrade（状态机：获取 → 传输 → hook → 触发 → 等关机 → 等启动 → 验证 → 回滚）
# 结果码：0 成功 / 1 传输失败 / 2 触发失败 / 3 回滚成功 / 4 回滚后不可用 / 5 版本不匹配
# --------------------------------------------------------------------------

def _alive_confirmed(dev: dict, ctx: StageContext) -> tuple:
    """升级后 ssh 不通时的旁路活性确认（2026-12-25 网关滞后场景）：
    vm→PVE agent 能读 guest uptime 即 OS 活着；bare→icmp ping 通即活着。
    返回 (alive: bool, basis: str)。全部不可观测 → (False, "无旁路证据")。"""
    pve, vmid = _pve_of(dev, ctx)
    if pve and vmid:
        up = _uptime_via_agent(pve, vmid, ctx)
        if up >= 0:
            return True, f"PVE agent uptime {int(up)}s"
        return False, "PVE agent 无响应"
    for c in (dev.get("entry") or []):
        if c.get("type") == "ssh_lan":
            if subprocess.run(["ping", "-c", "1", "-W", "2", c.get("host")],
                              capture_output=True).returncode == 0:
                return True, f"ping {c.get('host')} 通"
    return False, "无旁路证据（ping/agent 均不通）"


CODE_TEXT = {0: "成功", 1: "传输失败", 2: "触发失败", 3: "回滚成功",
             4: "回滚后不可用", 5: "版本不匹配", 6: "已重启，版本待人工确认",
             7: "未上线（硬路由无回滚）"}
CODE_TEXT_EN = {0: "ok", 1: "transfer failed", 2: "trigger failed", 3: "rolled back",
                4: "unavailable after rollback", 5: "version mismatch",
                6: "rebooted, version pending manual check",
                7: "not online (bare, no rollback)"}


STAGE_ZH = {"publish": "发布", "snapshot": "快照", "upgrade": "升级",
            "snapshot_clean": "快照清理", "build": "编译", "upgrade_primary": "主升级"}


def stage_name(stage: str, lang: str = "zh") -> str:
    """阶段名按语言渲染（zh 不再裸露 publish/upgrade 等动作词）。"""
    if lang == "zh":
        return STAGE_ZH.get(stage or "", stage or "")
    return stage or ""


def code_text(code: int, lang: str = "zh") -> str:
    """run 结果码文案——按通知语言取（zh/en），通知侧即时切换。"""
    d = CODE_TEXT_EN if lang == "en" else CODE_TEXT
    return d.get(code, "unknown" if lang == "en" else "未知")


def result_label(code: int, text: str) -> str:
    """成功项不显示数字 0，避免把结果码误读为成功数量。"""
    return text if code == 0 else f"{code} {text}"


def _scp_send(file_path: str, ch: dict, dev: dict, ctx: StageContext) -> tuple:
    argv = ["scp", "-O", "-P", str(ch.get("port", 22)),
            "-o", "ConnectTimeout=10", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR"]
    key = _ssh_key(ch, dev, ctx)
    if key:
        argv += ["-i", key]
    argv += [file_path, f"root@{ch.get('host')}:/tmp/"]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=600)
        return p.returncode == 0, (p.stderr or p.stdout or "").strip()[:300]
    except subprocess.TimeoutExpired:
        return False, "scp timeout(600s)"
    except OSError as e:
        return False, str(e)


def _ssh_ch(dev: dict, ctx: StageContext, prefer: str = "ssh_lan"):
    chans = [c for c in (dev.get("entry") or []) if c.get("type") in status_mod.ssh_types(dev)]
    chans.sort(key=lambda c: 0 if c.get("type") == prefer else 1)
    return chans[0] if chans else None


def _agent_exec(dev: dict, ctx: StageContext, cmd: str, timeout: int = 30) -> tuple:
    """经 PVE guest agent 在 guest 内执行命令（ssh 全断时的兜底通道，2026-12-25）。
    返回 (rc, out, err)——rc 取 guest 侧 exitcode（qm guest exec JSON return.exitcode）。
    push 传输经 agent 不现实（无 stdin / guest-file-* 未暴露 / base64 撞 ARG_MAX），
    故传输走 agent-pull（guest 内 wget 静态站），命令走 agent-exec。"""
    pve, vmid = _pve_of(dev, ctx)
    if not pve or not vmid:
        return 255, "", "no pve agent"
    import shlex
    key = sshutil.key_path(pve.get("key_ref"), _settings(ctx).get("default_key"))
    rc, out, err = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                   f"qm guest exec {vmid} -- sh -c {shlex.quote(cmd)}",
                                   key, timeout=timeout, user=pve.get("user") or "root")
    if rc != 0:
        return 255, out, err
    try:
        import json as _json
        j = _json.loads(out)
        r = j.get("return") or {}
        return int(r.get("exitcode", 1)), (r.get("out-data") or ""), (r.get("err-data") or "")
    except Exception:
        return 0, out, ""


def _run_ssh(dev: dict, ctx: StageContext, cmd: str, timeout: int = 25,
             prefer: str = "ssh_lan") -> tuple:
    """按通道序执行；仅连接失败(255)时换下一通道——sdwan 隧道断、外网通时执行链不至全挂
    （direct 单通道天然不换；命令业务性失败 rc!=255 视为已执行，不浪费第二跳）。"""
    chans = [c for c in (dev.get("entry") or []) if c.get("type") in status_mod.ssh_types(dev)]
    chans.sort(key=lambda c: 0 if c.get("type") == prefer else 1)
    last = (2, "", "no ssh channel")
    for ch in chans:
        rc, out, err = sshutil.ssh_cmd(ch.get("host"), ch.get("port", 22), cmd,
                                       _ssh_key(ch, dev, ctx), timeout=timeout,
                                       user=ch.get("user") or "root")
        if rc == 0 or rc != 255:
            return rc, out, err
        last = (rc, out, err)
    # ssh 全部连接失败(255)/无通道 → PVE agent 兜底执行（vm 断网也能走完升级链）
    pve, vmid = _pve_of(dev, ctx)
    if pve and vmid:
        return _agent_exec(dev, ctx, cmd, timeout)
    return last


def _waits(dev: dict, ctx: StageContext) -> dict:
    """等待参数按节点 type 自动匹配（设置页两组，节点零选择——节点内不再有该设置）：
    vm=120/300（原脚本值）、bare=240/600（设备侧×2）。"""
    bare = dev.get("kind") == "bare"
    base = {"shutdown": 240, "reboot": 600} if bare else {"shutdown": 120, "reboot": 300}
    grp = ((_settings(ctx).get("waits") or {}).get("bare" if bare else "vm") or {})
    out = {"shutdown": int(grp.get("shutdown") or base["shutdown"]),
           "reboot": int(grp.get("reboot") or base["reboot"])}
    return out


def _uptime_via_agent(pve: dict, vmid: str, ctx: StageContext) -> float:
    """成功返回 uptime 秒；失败（未启动/agent 不在）返回 -1。"""
    rc, out, _ = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                 f"qm guest exec {vmid} -- cat /proc/uptime 2>/dev/null",
                                 sshutil.key_path(pve.get("key_ref"),
                                                      _settings(ctx).get("default_key")),
                                 timeout=20, user=pve.get("user") or "root")
    if rc != 0:
        return -1.0
    data = status_mod._qm_exec_out(out)
    if data is None:
        return -1.0
    try:
        return float(data.split()[0])
    except (ValueError, IndexError):
        return -1.0


def _wait_down(dev: dict, ctx: StageContext, timeout: int) -> bool:
    """等设备进入关机/重启。vm+pve：agent 失联或 qm stopped（连续2次）；bare：ping 断（连续2次）。"""
    pve, vmid = _pve_of(dev, ctx)
    ctx.emit(f"[{dev.get('id')}] 等待关机（上限 {timeout}s）…",
             code="x_wait_down", device=dev.get("id"), timeout=timeout)
    start, misses, interval = time.time(), 0, 3
    while time.time() - start < timeout:
        if ctx.stop():
            return False
        gone = False
        if pve and vmid:
            up = _uptime_via_agent(pve, vmid, ctx)
            rc, out, _ = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                         f"qm status {vmid}",
                                         sshutil.key_path(pve.get("key_ref"),
                                                              _settings(ctx).get("default_key")),
                                         timeout=15, user=pve.get("user") or "root")
            stopped = rc == 0 and "stopped" in out
            gone = (up < 0) or stopped
        else:
            # 多通道存活判定：任一通道活着 = 未关机；全部失联才算观测到关机。
            # （修复：无内网通道的 wan-only 设备不再因 ip=None 瞬间误判“已关机”）
            chans = [c for c in (dev.get("entry") or [])
                     if c.get("type") in status_mod.ssh_types(dev)]
            alive = False
            for c in chans:
                if c.get("type") == "ssh_lan":
                    if subprocess.run(["ping", "-c", "1", "-W", "1", c.get("host")],
                                      capture_output=True).returncode == 0:
                        alive = True
                        break
                else:
                    rc, _, _ = sshutil.ssh_cmd(c.get("host"), c.get("port", 22), "true",
                                               _ssh_key(c, dev, ctx), timeout=6,
                                               user=c.get("user") or "root")
                    if rc == 0:
                        alive = True
                        break
            if not chans:
                return False              # 无可观测通道 → 不臆断关机
            gone = not alive
        misses = misses + 1 if gone else 0
        if misses >= 2:
            return True
        time.sleep(interval)
    return False


def _wait_up(dev: dict, ctx: StageContext, timeout: int, max_uptime: int = 900) -> bool:
    """等设备回来。vm+pve：agent 恢复且 uptime < max_uptime（真重启过）；bare：ssh 读 uptime 同判据。"""
    pve, vmid = _pve_of(dev, ctx)
    ctx.emit(f"[{dev.get('id')}] 等待上线（上限 {timeout}s）…",
             code="x_wait_up", device=dev.get("id"), timeout=timeout)
    start, interval = time.time(), 5
    while time.time() - start < timeout:
        if ctx.stop():
            return False
        if pve and vmid:
            up = _uptime_via_agent(pve, vmid, ctx)
            if 0 <= up < max_uptime:
                return True
        else:
            rc, out, _ = _run_ssh(dev, ctx, "cat /proc/uptime 2>/dev/null", timeout=12)
            if rc == 0:
                try:
                    if float(out.split()[0]) < max_uptime:
                        return True
                except (ValueError, IndexError):
                    pass
        time.sleep(interval)
    return False


def _verify(dev: dict, ctx: StageContext) -> tuple:
    """返回 (ver_dict, expected_date)。"""
    ver = status_mod._probe_version(dev, ctx.store, _settings(ctx))
    expected = status_mod._expected_date(dev, ctx.store)
    return ver, expected


def _pre_date(dev: dict, ctx: StageContext) -> str:
    """升级前当前编译日期（回滚后验证基准）。"""
    return status_mod._probe_version(dev, ctx.store, _settings(ctx)).get("build_date") or ""


def _rollback(dev: dict, ctx: StageContext, pre_date: str) -> tuple:
    """回滚到最近一个本项目快照。返回 (code, snapshot_name, msg)。"""
    pve, vmid = _pve_of(dev, ctx)
    if not pve or not vmid:
        return 4, "", "无回滚退路（无 PVE 通道）"
    snaps = status_mod.probe_snapshots(dev, ctx.store, _settings(ctx)) or {}
    ours = [s for s in snaps.get("items", []) if s.get("ours")]
    if not ours:
        return 4, "", "无本项目快照可回滚"
    name = ours[0]["name"]                     # 最新 ours（items 已新→旧）
    key = sshutil.key_path(pve.get("key_ref"), _settings(ctx).get("default_key"))
    user = pve.get("user") or "root"
    rc, out, err = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                   f"qm rollback {vmid} {name}", key, timeout=180, user=user)
    if rc != 0:
        # 运行中的 VM 无法 rollback → stop 后重试（原脚本缺这步，此处补齐）
        sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                        f"qm stop {vmid} --skiplock 1", key, timeout=60, user=user)
        rc, out, err = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                       f"qm rollback {vmid} {name}", key, timeout=180, user=user)
        if rc != 0:
            return 4, name, f"回滚失败: {(err or out).strip()[:160]}"
    sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22), f"qm start {vmid}",
                    key, timeout=60, user=user)
    ctx.emit(f"已回滚到 {name}，等待启动…", code="rollback_wait", device=dev.get("id"))
    if not _wait_up(dev, ctx, 240):   # 原脚本固定值（回滚后等待），刻意不入设置卡
        return 4, name, "回滚后设备未启动"
    ver, _ = _verify(dev, ctx)
    if ver.get("online") and (not pre_date or ver.get("build_date") == pre_date):
        return 3, name, "回滚成功（版本恢复）"
    return 4, name, f"回滚后版本仍异常: {ver.get('build_date') or 'offline'}"


def _sha_local(file_path: str) -> str:
    """传输端到端完整性：本地算 sha256（与设备侧比对的基准）。"""
    import hashlib
    h = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _verify_sha(dev: dict, ctx: StageContext, ch: dict, fw_name: str, sha: str) -> bool:
    """路由器侧 sha256 校验（走指定通道）。通过/失败都由调用方落日志。"""
    out = sshutil.ssh_cmd(ch.get("host"), ch.get("port", 22),
                          f'cd /tmp && echo "{sha}  {fw_name}" | sha256sum -c -',
                          _ssh_key(ch, dev, ctx), timeout=120,
                          user=ch.get("user") or "root")
    rc, stdout = out[0], (out[1] if len(out) > 1 else "")
    return rc == 0 and "OK" in (stdout or "")


def _verify_via_agent(dev: dict, ctx: StageContext) -> tuple:
    """ssh 不通时经 PVE agent 直读版本（qm guest exec cat /etc/openwrt_release）——
    网关节点 easytier 关/DDNS 滞后场景也能完成版本裁决。
    返回 (读到版本: bool, res: dict 与 _probe_version 同构)。"""
    pve, vmid = _pve_of(dev, ctx)
    if not pve or not vmid:
        return False, {}
    key = sshutil.key_path(pve.get("key_ref"), _settings(ctx).get("default_key"))
    rc, out, _ = sshutil.ssh_cmd(pve.get("host"), pve.get("port", 22),
                                 f"qm guest exec {vmid} -- cat /etc/openwrt_release",
                                 key, timeout=30, user=pve.get("user") or "root")
    if rc != 0 or not (out or "").strip():
        return False, {}
    text = out
    try:                                    # qm guest exec 标准输出是 JSON
        import json as _json
        j = _json.loads(out)
        text = ((j.get("return") or {}).get("out-data")) or out
    except Exception:
        pass
    res = {"online": True, "build_date": "", "via": "pve_agent",
           "error": "", "family_ok": True}
    status_mod._apply_version(res, text, status_mod.series_version_spec(dev, ctx.store))
    return bool(res.get("build_date")), res


def _transfer(dev: dict, ctx: StageContext, file_path: str, sha: str = "",
              pull_url: str = "") -> tuple:
    """按 entry 通道顺序 scp（ssh_lan → ssh_wan）。返回 (ok, channel, msg)。
    回落策略：每通道最多 3 次「传→路由器侧 sha256 校验」，
    校验不匹配即重传；该通道 3 次耗尽 → 换下一通道再来 3 次；全耗尽才失败。
    传输/校验/重传/换通道全程日志留痕。"""
    did = dev.get("id")
    fw_name = os.path.basename(file_path)
    msg = "无可用传输通道"
    tried = 0
    for ch in (dev.get("entry") or []):
        if ch.get("type") not in status_mod.ssh_types(dev):
            continue
        tried += 1
        tag = (["①", "②", "③", "④", "⑤"] + [str(tried)])[tried - 1]
        ch_desc = f"{tag} {ch.get('type')} {ch.get('host')}:{ch.get('port', 22)}"
        for attempt in range(1, 4):
            ctx.emit(f"传输 {fw_name} → 通道 {ch_desc}（第{attempt}次）",
                     code="xfer_try", device=did, channel=ch.get("type"),
                     desc=ch_desc, attempt=attempt)
            ok, msg = _scp_send(file_path, ch, dev, ctx)
            if not ok:
                ctx.emit(f"[{did}] 通道 {ch_desc} 第{attempt}次传输失败: {msg[:120]} → 重传",
                         level="warn", code="xfer_fail", device=did,
                         channel=ch.get("type"), desc=ch_desc, attempt=attempt)
                continue
            # 路由器侧 sha256 校验（端到端：本地 hash ↔ 设备 hash）——通过/失败都落日志
            if sha:
                vok = _verify_sha(dev, ctx, ch, fw_name, sha)
                if not vok:
                    ctx.emit(f"[{did}] 通道 {ch_desc} 第{attempt}次 sha256 校验未通过"
                             f"（期望 {sha[:16]}…）→ 重传",
                             level="warn", code="xfer_verify_fail", device=did,
                             channel=ch.get("type"), desc=ch_desc, attempt=attempt)
                    continue
                ctx.emit(f"[{did}] sha256 校验通过（通道 {ch_desc}，{sha[:16]}…）",
                         code="xfer_verify_ok", device=did,
                         channel=ch.get("type"), desc=ch_desc, sha=sha)
            ctx.emit(f"[{did}] 传输成功：通道 {ch_desc}（第{attempt}次）",
                     code="xfer_ok", device=did, channel=ch.get("type"),
                     desc=ch_desc, attempt=attempt)
            return True, ch, ""
        ctx.emit(f"[{did}] 通道 {ch_desc} 3 次尝试均失败 → 换下一通道",
                 level="warn", code="xfer_channel_exhausted", device=did,
                 channel=ch.get("type"), desc=ch_desc)
    # ssh 全断 → PVE agent 兜底：guest 内 wget 静态站拉取（push 经 agent 无 stdin 不现实）
    pve, vmid = _pve_of(dev, ctx)
    if pull_url and pve and vmid:
        ctx.emit(f"[{did}] ssh 通道全断 → 经 PVE agent 拉取: {pull_url}",
                 code="xfer_agent_try", device=did, url=pull_url,
                 desc="③ pve_agent 拉取")
        rc, out, err = _agent_exec(
            dev, ctx, f"wget -q -O /tmp/{fw_name} '{pull_url}' && ls -l /tmp/{fw_name}",
            timeout=600)
        if rc != 0:
            ctx.emit(f"[{did}] PVE agent 拉取失败: {(err or out).strip()[:120]}",
                     level="warn", code="xfer_fail", device=did, channel="pve_agent",
                     desc="③ pve_agent 拉取")
            return False, None, f"agent 拉取失败: {(err or out).strip()[:160]}"
        if sha:
            vrc, vout, verr = _agent_exec(
                dev, ctx, f"cd /tmp && echo '{sha}  {fw_name}' | sha256sum -c -",
                timeout=120)
            if vrc != 0 or "OK" not in (vout or ""):
                ctx.emit(f"[{did}] agent 拉取后 sha256 校验未通过 → 失败",
                         level="warn", code="xfer_verify_fail", device=did,
                         channel="pve_agent", desc="③ pve_agent 拉取")
                return False, None, "agent 拉取 sha256 校验未通过"
            ctx.emit(f"[{did}] sha256 校验通过（通道 ③ pve_agent 拉取，{sha[:16]}…）",
                     code="xfer_verify_ok", device=did, channel="pve_agent",
                     desc="③ pve_agent 拉取", sha=sha)
        ctx.emit(f"[{did}] 传输成功：通道 ③ pve_agent 拉取（{fw_name}）",
                 code="xfer_ok", device=did, channel="pve_agent",
                 desc="③ pve_agent 拉取")
        return True, {"type": "pve_agent", "host": pve.get("host"),
                      "port": pve.get("port", 22)}, ""
    return False, None, msg


_SPACE_MARGIN = 4 * 1024 * 1024   # 双份镜像与配置备份之外的基础余量


def _human(n: int) -> str:
    """字节 → 人类可读（空间预检/事件统一用）：GB 优先，其次 MB、KB。"""
    n = int(n or 0)
    if n >= 1073741824:
        return f"{n / 1073741824:.2f}GB"
    if n >= 1048576:
        return f"{n / 1048576:.1f}MB"
    if n >= 1024:
        return f"{n / 1024:.0f}KB"
    return f"{n}B"


def _head_size(url: str) -> int:
    """HEAD 取远端固件体积（设备侧取件时的预检输入）。失败 → 0。"""
    try:
        import httpx
        r = httpx.head(url, timeout=10, follow_redirects=True)
        if r.status_code < 400:
            return int(r.headers.get("content-length") or 0)
    except Exception:
        pass
    return 0


def _space_probe(dev: dict, ctx: StageContext, cfg_bytes: int = 0) -> tuple:
    """(free, total, cfg_bytes)：读取 /tmp 空间并保留已测得的备份体积。"""
    rc, out, _ = _run_ssh(dev, ctx,
                          "df -k /tmp | awk 'NR==2 {print $4*1024, $2*1024}'")
    nums = re.findall(r"\d+", out or "")
    free = int(nums[0]) if nums else 0
    total = int(nums[1]) if len(nums) > 1 else 0
    return free, total, cfg_bytes


def _space_check(dev: dict, ctx: StageContext, fw_size: int,
                 cfg_size: int = 0) -> tuple:
    """升级前空间预检：需 = 双份固件 + 配置备份 + 4MB 余量。
    不足 → 先清 /tmp 旧固件镜像（*.img.gz/*.img/*.bin，学 do_clean 记释放字节）再复测；
    仍不足 → 中止（不传输不触发）。事件全程留痕：剩余空间、是否跳过清理一目了然。"""
    did = dev.get("id")
    free, total, cfg = _space_probe(dev, ctx, cfg_size)
    need = 2 * fw_size + cfg + _SPACE_MARGIN
    enough = free >= need
    tail = "；跳过空间清理（空间充足）" if enough else ""
    ctx.emit(f"[{did}] 空间预检：双份固件 {_human(2 * fw_size)} "
             f"+ 配置备份 {_human(cfg)} "
             f"+ 余量 {_human(_SPACE_MARGIN)} = 需 {_human(need)}；"
             f"可用空间 {_human(free)}（/tmp 总 {_human(total)}）→ {'够' if enough else '不足'}{tail}",
             code="x_space", device=did, free=_human(free), total=_human(total),
             need=_human(need), fw_size=_human(2 * fw_size), cfg=_human(cfg),
             margin=_human(_SPACE_MARGIN), ok="够" if enough else "不足")
    if enough:
        return True, ""
    rc, out, _ = _run_ssh(
        dev, ctx,
        "c=0; f=0; for x in /tmp/*.img.gz /tmp/*.img /tmp/*.bin; do "
        "[ -f \"$x\" ] || continue; s=$(wc -c < \"$x\"); "
        "f=$((f+s)); c=$((c+1)); rm -f \"$x\"; done; echo \"$c $f\"")
    nums = re.findall(r"\d+", out or "")
    cnt = int(nums[0]) if nums else 0
    freed = int(nums[1]) if len(nums) > 1 else 0
    if cnt:
        ctx.emit(f"[{did}] 空间清理：删除 {cnt} 个旧固件镜像，释放 {freed} 字节",
                 code="x_space_clean", device=did)
    else:
        ctx.emit(f"[{did}] 跳过空间清理（/tmp 无旧固件镜像）",
                 code="x_space_clean", device=did)
    rc, out, _ = _run_ssh(dev, ctx, "df -k /tmp | awk 'NR==2 {print $4*1024}'")
    m = re.search(r"\d+", out or "")
    free2 = int(m.group()) if m else free
    if free2 >= need:
        ctx.emit(f"[{did}] 空间复测：可用空间 {_human(free2)} ≥ 需 {_human(need)}，继续升级",
                 code="x_space", device=did, free=_human(free2), need=_human(need),
                 fw_size=_human(2 * fw_size), cfg=_human(cfg),
                 margin=_human(_SPACE_MARGIN), total=_human(total), ok="够")
        return True, ""
    ctx.emit(f"[{did}] 空间不足（清理后仍需 {_human(need)} / 可用 {_human(free2)}），中止",
             level="error", code="x_space_low", device=did,
             free=_human(free2), need=_human(need), fw_size=_human(2 * fw_size),
             cfg=_human(cfg), margin=_human(_SPACE_MARGIN), total=_human(total),
             ok="不足")
    return False, f"空间不足（需 {need} / 可用 {free2}）"


def stage_upgrade(ctx: StageContext):
    results = []
    devs = _select_devices(ctx, vm_only=False, confirm_gated=True)
    # 自动升级的“无新固件即跳过”门（语义同快照门；手动升级/平级/降级永不经过）
    if ctx.trusted and not ctx.dry_run and not _any_needs_fw(devs, ctx):
        ctx.emit(f"今日无新校验固件，自动{stage_name('upgrade')}跳过（手动不受限）",
                 code="auto_skip_no_fw", stage="upgrade")
        return [], {"skipped": 1}
    if not devs:
        ctx.emit("无可升级节点（显式目标为空且无 automated 成员）",
                 level="warn", code="upgrade_none")
        return [], {"failed": 0}
    for dev in devs:
        if ctx.stop():
            ctx.emit("收到停止请求，剩余节点未执行", level="warn", code="run_stopped")
            break
        did = dev.get("id")
        rec = {"id": did, "code": 0, "msg": "", "snapshot": ""}
        t_dev = time.time()
        ctx.emit(f"—— 开始 {did} ——", code="dev_start", device=did)
        if "require_confirm" in (dev.get("flags") or []):
            ctx.emit(f"[{did}] require_confirm 设备（已过确认令牌门）",
                     code="dev_confirm", device=did)
        try:
            _upgrade_one(dev, ctx, rec)
        except Exception as e:                 # 单台异常不拖垮整轮
            rec.update(code=2, msg=f"异常: {e}"[:200])
            ctx.emit(f"[{did}] 升级异常: {e}", level="error", code="x_exc", device=did)
        rec["duration_s"] = round(time.time() - t_dev, 1)
        rec["text"] = CODE_TEXT.get(rec["code"], "未知")
        results.append(rec)
        ctx.emit(f"[{did}] 结果：{result_label(rec['code'], rec['text'])} {rec['msg']}",
                 level="info" if rec["code"] == 0 else "error",
                 code="dev_result", device=did, result=rec["code"],
                 text=rec.get("text", ""), detail=rec.get("msg", ""))
        # after_success 自动清理（DESIGN §4.3）：成功才触发 → 天然 fail-hold；仅 vm+pve；
        # dry-run 绝不触发（零写入承诺——子上下文不继承 dry_run，直接在源头拦）
        if (rec["code"] == 0 and not ctx.stop() and not ctx.dry_run
                and (ctx.store.get_snapshot_policy().get("auto_clean") or "")
                == "after_success"):
            pve_a, vmid_a = _pve_of(dev, ctx)
            if pve_a and vmid_a:
                ctx.emit(f"[{did}] 升级成功 → 快照自动清理（after_success）",
                         code="clean_auto", device=did)
                try:
                    sub = _child_ctx(ctx, [did], {"apply": True, "auto": True})
                    cres, _ = stage_snapshot_clean(sub)
                    if cres:
                        rec["clean"] = cres[0]
                        ctx.emit(f"[{did}] 自动清理: {cres[0].get('msg')}",
                                 code="clean_auto_result", device=did)
                except Exception as e:
                    ctx.emit(f"[{did}] 自动清理异常（不阻断）: {e}",
                             level="warn", code="clean_auto_exc", device=did)
        # 核心网关稳定等待（成功 settle_ok / 失败 settle_fail）
        if dev.get("role") == "primary":
            sw = ((_settings(ctx).get("waits") or {}).get("settle") or {})
            pause = int((sw.get("ok") if rec["code"] == 0 else sw.get("fail")) or 0)
            if pause > 0 and not ctx.stop():
                ctx.emit(f"[{did}] 稳定等待 {pause}s", code="dev_settle", device=did)
                time.sleep(pause)
    return results, {}


def _upgrade_one(dev: dict, ctx: StageContext, rec: dict) -> None:
    """每台设备获取互斥锁；无论前置步骤如何结束均释放锁。"""
    did = dev.get("id")
    lock = "/tmp/.op-upgrade-sysupgrade.lock"
    check = (
        "if pidof sysupgrade >/dev/null 2>&1 || "
        "pgrep -f '[s]ysupgrade -b' >/dev/null 2>&1; then echo busy; exit 3; fi; "
        f"if mkdir {lock} 2>/dev/null; then echo $$ > {lock}/pid; echo locked; "
        "else echo busy; exit 3; fi"
    )
    rc, out, _ = _run_ssh(dev, ctx, check, timeout=15)
    if rc != 0 or "locked" not in (out or ""):
        rec.update(code=1, msg="设备已有升级/备份流程或互斥锁，拒绝重复运行")
        ctx.emit(f"[{did}] 已有升级/备份流程或互斥锁，拒绝重复运行",
                 level="warn", code="x_busy", device=did)
        return
    try:
        _upgrade_one_locked(dev, ctx, rec)
    finally:
        _run_ssh(dev, ctx, f"rm -rf {lock}", timeout=10)


def _upgrade_one_locked(dev: dict, ctx: StageContext, rec: dict) -> None:
    did = dev.get("id")
    # 1) 固件系列与获取链（M3：fetch 有序 failover）
    src = next((s for s in ctx.store.list_firmware_sources()
                if s.get("id") == dev.get("firmware")), None)
    if not src:
        rec.update(code=1, msg="未绑定固件系列")
        return
    chain = [c.get("type", "?") for c in (src.get("fetch") or [{"type": "local_publish"}])]
    if ctx.dry_run:
        rec.update(code=0, msg=f"dry-run：获取链 [{','.join(chain)}]")
        ctx.emit(f"[{did}] dry-run：将按链 [{','.join(chain)}] 获取并升级",
                 code="x_plan", device=did)
        return
    # 2) 预检：当前版本 vs 期望——已是最新则跳过（省一次获取，放获取前）
    #    家族不符绝不视为“已最新”（错家族必须刷对）
    pre_date = _pre_date(dev, ctx)
    ver, expected = _verify(dev, ctx)
    ctx.emit(f"[{did}] 升级前版本 {pre_date or '未知'} → 期望 {expected or '未设'}",
             code="x_ver_before", device=did, before=pre_date or "",
             expected=expected or "")
    # 仅【自动】运行跳过“已是期望版本”；手动允许平级重刷/降级
    if (ctx.trusted and expected and pre_date
            and pre_date == expected and ver.get("online")
            and ver.get("family_ok", True)):
        ctx.emit(f"[{did}] 已是期望版本（{expected}），跳过", code="x_uptodate", device=did)
        rec.update(code=0, msg=f"已最新 {expected}")
        return
    # 3) 获取固件（fetch 链 failover）+ 交付到设备
    got = fetch_mod.resolve(src, dev, ctx)
    if not got:
        rec.update(code=1, msg=f"获取失败（渠道链: {','.join(chain)}）")
        return
    # 3.5 限时配置备份预检；失败或超时不得继续传输。
    probe = ("p=/tmp/.opup-preflight-$$.tgz; "
             "trap 'rm -f $p' EXIT HUP INT TERM; "
             "if timeout 45 sysupgrade -b $p >/dev/null 2>&1 && [ -s $p ]; "
             "then n=$(wc -c < $p); rm -f $p; trap - EXIT HUP INT TERM; "
             "echo backup-ok:$n; else rm -f $p; exit 1; fi")
    prc, pout, perr = _run_ssh(dev, ctx, probe, timeout=55)
    backup_size_match = re.search(r"backup-ok:(\d+)", pout or "")
    if prc != 0 or not backup_size_match or int(backup_size_match.group(1)) <= 0:
        rec.update(code=1, msg="配置备份预检失败或超时；未传输镜像、未触发升级")
        ctx.emit(f"[{did}] 配置备份预检失败或超时，中止升级",
                 level="error", code="x_backup_preflight_fail", device=did)
        return
    if got["kind"] == "local":
        try:
            fw_size = os.stat(got["path"]).st_size
        except OSError:
            fw_size = 0
    else:
        fw_size = _head_size(got.get("url") or "")
    if fw_size <= 0:
        rec.update(code=1, msg="无法确定镜像大小，空间预检失败；未传输镜像")
        ctx.emit(f"[{did}] 无法确定镜像大小，空间预检失败，中止",
                 level="error", code="x_space_unknown", device=did)
        return
    cfg_size = int(backup_size_match.group(1))
    sp_ok, sp_msg = _space_check(dev, ctx, fw_size, cfg_size)
    if not sp_ok:
        rec.update(code=1, msg=sp_msg)
        return
    if got["kind"] == "local":
        sha = _sha_local(got["path"])
        if sha:
            ctx.emit(f"[{did}] 本地 sha256: {sha[:16]}…（传输完整性基准）",
                     code="xfer_sha", device=did, sha=sha)
        # agent-pull 兜底 URL：获取链里的直链通道（静态站与 publish_to 同源）
        pull_url = next((c.get("url") for c in (src.get("fetch") or [])
                         if c.get("url")), "")
        ok, ch, msg = _transfer(dev, ctx, got["path"], sha, pull_url=pull_url)
        if not ok:
            rec.update(code=1, msg=f"传输失败: {msg}")
            return
        fw_name = os.path.basename(got["path"])
    else:
        # device 侧下载：wget + 行级 sums + sha256sum -c（参考脚本的严谨写法）
        fw_name = got["file"]
        ctx.emit(f"[{did}] 设备侧获取: {got['url']}", code="fetch_device", device=did)
        rc, out, err = _run_ssh(dev, ctx, fetch_mod.device_fetch_cmd(
            fw_name, got["url"], got.get("sums") or ""), timeout=600)
        if rc != 0:
            rec.update(code=1, msg=f"设备侧获取/校验失败: {(err or out).strip()[:160]}")
            return
    # 4) 升级前 hook（设备特异逻辑的通用槽，如 openclash 缓存清理）
    for cmd in ((dev.get("hooks") or {}).get("pre_upgrade") or []):
        rc, _, err = _run_ssh(dev, ctx, cmd, timeout=30)
        if rc != 0:
            ctx.emit(f"[{did}] hook 失败(继续): {err[:120]}",
                     level="warn", code="x_hook_fail", device=did)
    # 5) 触发 sysupgrade（nohup 后台，无法捕获退出码——沿用原语义）
    rc, out, err = _run_ssh(dev, ctx,
                            "if pidof sysupgrade >/dev/null 2>&1 || "
                            "pgrep -f '[s]ysupgrade -b' >/dev/null 2>&1; then exit 3; fi; "
                            f"test -f /tmp/{fw_name} || exit 4; "
                            f"nohup /sbin/sysupgrade /tmp/{fw_name} "
                            f"> /tmp/sysupgrade.log 2>&1 </dev/null & echo triggered",
                            timeout=15)
    if rc != 0 or "triggered" not in (out or ""):
        rec.update(code=2, msg=f"触发失败: {err.strip()[:120]}")
        return
    ctx.emit(f"[{did}] sysupgrade 已触发，等待重启…", code="x_triggered", device=did)
    # 6) 等关机；超时仅诊断，不强制重启或自动重试。
    w = _waits(dev, ctx)
    t_down = time.time()
    if not _wait_down(dev, ctx, int(w["shutdown"])):
        rc, out, err = _run_ssh(
            dev, ctx,
            "if pidof sysupgrade >/dev/null 2>&1; then echo SYSUPGRADE_RUNNING; "
            "else echo '---SYSUPGRADE_LOG---'; tail -n 80 /tmp/sysupgrade.log 2>/dev/null; fi",
            timeout=12)
        diagnostic = (out or "") + " " + (err or "")
        ongoing = "SYSUPGRADE_RUNNING" in diagnostic or re.search(
            r"(upgrade|writing|erasing|flashing|image|sysupgrade).*(in progress|ongoing|writing|erasing)|"
            r"(in progress|ongoing|writing|erasing|flashing)", diagnostic, re.I)
        ctx.emit(f"[{did}] 未观测到关机；检查进程和升级日志，未执行强制重启/重试"
                 + ("（升级仍在进行）" if ongoing else "（需人工确认设备状态）"),
                 level="warn", code="x_noshutdown", device=did,
                 active=bool(ongoing), state=("升级进程或日志显示仍在进行" if ongoing
                                               else "需人工确认设备状态"),
                 diagnostic=diagnostic[:500])
    else:
        ctx.emit(f"[{did}] 已观测到关机（{int(time.time() - t_down)}s）",
                 code="x_down", device=did, elapsed=int(time.time() - t_down))
    # 7) 等启动（vm 走 agent + uptime 判据）
    t_up = time.time()
    up_ok = _wait_up(dev, ctx, int(w["reboot"]))
    ctx.emit(f"[{did}] {'已上线' if up_ok else '上线等待超时'}（{int(time.time() - t_up)}s）",
             level="info" if up_ok else "warn", code="x_up", device=did,
             elapsed=int(time.time() - t_up))
    if ctx.stop():
        rec.update(code=4, msg="停止请求（启动等待期）")
        return
    # 8) 验证（升级后再次检查结果版本）
    ver, expected = _verify(dev, ctx)
    ctx.emit(f"[{did}] 升级后版本 {ver.get('build_date') or '未知'}"
             f"（期望 {expected or '未设'}，在线={ver.get('online')}）",
             code="x_ver_after", device=did,
             after=ver.get("build_date") or "", expected=expected or "")
    if not ver.get("online"):
        # 三态裁决（2026-12-25）：ssh 不通 ≠ 刷坏。
        # ① 活着 → 优先经 PVE agent 直读版本完成裁决（网关场景不再“待人工”）；
        #    agent 也读不到 → code6 留人工。
        # ② 未存活 → vm 走回滚；硬路由无回滚这回事 → code7 直报未上线。
        alive, basis = _alive_confirmed(dev, ctx)
        if alive:
            aok, ares = _verify_via_agent(dev, ctx)
            if aok:
                vdate = ares.get("build_date") or ""
                ctx.emit(f"[{did}] ssh 不通，经 PVE agent 读到版本 {vdate}（{basis}）",
                         code="x_ver_agent", device=did, after=vdate,
                         expected=expected or "")
                if not ares.get("family_ok", True):
                    rec.update(code=5, msg=f"家族不符（agent 读 {vdate}）")
                    return
                if expected and vdate != expected:
                    rec.update(code=5, msg=f"实际 {vdate} ≠ 期望 {expected}（agent）")
                    return
                rec.update(code=0, msg=f"{vdate}（agent）")
                return
            ctx.emit(f"[{did}] 已重启且旁路确认活着（{basis}），但 agent 也读不到版本"
                     f" → 不回滚，版本待人工确认",
                     level="warn", code="x_verify_unreachable", device=did,
                     detail=basis)
            rec.update(code=6, msg=f"活着({basis})，版本未验证")
            return
        pve_n, vmid_n = _pve_of(dev, ctx)
        if not pve_n or not vmid_n:
            # 硬路由无回滚 → 直接报未上线失败
            ctx.emit(f"[{did}] 刷后未上线、旁路无存活证据（硬路由无回滚）",
                     level="error", code="x_dead_no_rollback", device=did,
                     detail=basis)
            rec.update(code=7, msg=f"未上线（{basis}）")
            return
        ctx.emit(f"[{did}] 旁路确认未存活（{basis}）→ 按刷失败回滚",
                 level="warn", code="x_dead_rollback", device=did, detail=basis)
        code, snap, msg = _rollback(dev, ctx, pre_date)
        rec.update(code=code, msg=msg, snapshot=snap)
        return
    if not ver.get("family_ok", True):
        # 刷完仍家族不符 → 产物/绑定错误，按版本不匹配上报（不回滚，同原语义）
        rec.update(code=5, msg=f"家族不符（系列 {dev.get('firmware')} 的版本读取未命中）")
        return
    if expected and ver.get("build_date") == expected:
        rec.update(code=0, msg=f"{ver.get('build_date')}")
        return
    if expected and ver.get("build_date") != expected:
        # 已启动但版本不匹配：原脚本返回 5，不回滚
        rec.update(code=5, msg=f"实际 {ver.get('build_date') or '?'} ≠ 期望 {expected}")
        return
    # 无期望版本可比（date_file 缺失）：在线即视为成功
    rec.update(code=0, msg=ver.get("build_date") or "online(no-expected)")
