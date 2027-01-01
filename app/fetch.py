"""固件获取渠道（M3）：local_publish / http_mirror / github_release。

- 有序 failover：按 firmware_sources[].fetch 列表依次尝试。
- **零 API**（DESIGN §3.2）：
  - github tag 发现 = git smart-HTTP `info/refs`（pkt-line 解析，免 REST 配额、公开仓免 token）；
    可选 `last_build.txt` raw 指针优先（KEY=日期 体积 UTC）。
  - 拉取 = 直拼 `releases/download/<tag>/<asset>`（+ 同目录 sha256sums）。
- deliver:
  - `engine`：引擎下载到缓存并本地校验 → 走 scp 交付
  - `device`：设备侧 `wget + grep 行级 sums + sha256sum -c`（参考脚本的严谨写法）
- 所有失败均发事件，返回 None 由调用方记 code 1。
"""
import fnmatch
import os
import re
import threading
import time

import httpx

CACHE_DIR_NAME = "cache"
_UA = {"User-Agent": "git/2.40.0"}

# 触发编译失败后的重试策略：每次等待 60 秒，最多重试 5 次（首次失败后共 6 次请求）
DISPATCH_RETRY_DELAY = 60
DISPATCH_RETRY_MAX = 5


class BuildDispatchError(ValueError):
    """GitHub 触发请求失败；retryable 表示该错误是否值得等待后重试。"""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


# --------------------------------------------------------------------------
# GitHub 零 API：tag 发现
# --------------------------------------------------------------------------

def _pkt_lines(data: bytes):
    """解析 git smart-HTTP 响应的 pkt-line 序列，产出 payload 行。"""
    i, n = 0, len(data)
    while i + 4 <= n:
        try:
            ln = int(data[i:i + 4], 16)
        except ValueError:
            break
        if ln == 0:                      # flush-pkt
            i += 4
            continue
        if ln < 4 or i + ln > n:
            break
        yield data[i + 4:i + ln]
        i += ln


def github_tags(repo: str, token: str = "") -> list:
    """列出仓库 tags（零 REST API）。返回 [tag名]。"""
    url = f"https://github.com/{repo}/info/refs?service=git-upload-pack"
    headers = dict(_UA)
    auth = None
    if token:
        auth = ("x-access-token", token)
    r = httpx.get(url, headers=headers, auth=auth, timeout=30, follow_redirects=True)
    r.raise_for_status()
    tags = []
    for line in _pkt_lines(r.content):
        try:
            s = line.decode("utf-8", "replace")
        except Exception:
            continue
        if "\x00" in s:
            s = s.split("\x00", 1)[1]    # 首行能力声明后的服务端首行
        for m in re.finditer(r"([0-9a-f]{40}) refs/tags/([^\s^{}]+)", s):
            name = m.group(2)
            if name not in tags:
                tags.append(name)
    return tags


def _last_build_line(url: str, key: str) -> str:
    """读固定版本指针文件（raw 直读，零配额），返回 KEY 对应整行
    （KEY=日期 体积 UTC——整行比日期细，能识别同日覆盖重建）。"""
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        if r.status_code >= 400:
            return ""
        for line in r.text.splitlines():
            if line.startswith(key + "="):
                return line.strip()
    except Exception:
        pass
    return ""


def _last_build_date(url: str, key: str) -> str:
    """指针行里的日期（YYYY-MM-DD）。"""
    line = _last_build_line(url, key)
    if line:
        parts = line.split()
        if len(parts) >= 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[1]):
            return parts[1]
    return ""


def build_fingerprint(src: dict, token: str = "") -> str:
    """编译版本指纹（watcher 判定“有新版”用）：
    优先 last_build 指针整行（同日覆盖可辨），否则最新 tag 名。"""
    b = src.get("build") or {}
    lb = b.get("last_build") or {}
    if lb.get("url") and lb.get("key"):
        line = _last_build_line(lb["url"], lb["key"])
        if line:
            return "lb:" + line
    t = github_latest_tag(src, token)
    return f"tag:{t}" if t else ""


def github_latest_tag(src: dict, token: str = "") -> str:
    """按 tag_glob 选最新 tag：last_build 指针日期优先，否则字典序最大（Ryyyy-mm-dd 约定）。"""
    gh = {}
    for c in (src.get("fetch") or []):
        if c.get("type") == "github_release":
            gh = c
            break
    if not gh:
        return ""
    repo = gh.get("repo") or ""
    glob = gh.get("tag_glob") or "*"
    if not repo:
        return ""
    try:
        tags = github_tags(repo, token)
    except Exception:
        return ""
    matched = [t for t in tags if fnmatch.fnmatch(t, glob)]
    if not matched:
        return ""
    lb = gh.get("last_build") or {}
    if lb.get("url") and lb.get("key"):
        d = _last_build_date(lb["url"], lb["key"])
        if d:
            hit = [t for t in matched if d in t]
            if hit:
                return sorted(hit)[-1]
    return sorted(matched)[-1]


# --------------------------------------------------------------------------
# 下载与校验
# --------------------------------------------------------------------------

def _verify_sums(dest: str, sums_url: str, match_name: str, token: str = "") -> tuple:
    """按 sums 行校验已下载文件；match_name = sums 里登记的文件名（与缓存名可不同）。"""
    if not sums_url:
        return True, ""
    auth = ("x-access-token", token) if token else None
    try:
        rs = httpx.get(sums_url, auth=auth, timeout=60, follow_redirects=True, headers=_UA)
        if rs.status_code >= 400:
            return False, f"sums HTTP {rs.status_code}"
        digest = ""
        for line in rs.text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].lstrip("*") == match_name:
                digest = parts[0]
                break
        if not digest:
            return False, f"sums 中未找到 {match_name}"
        from .engine import _sha256
        if _sha256(dest) != digest:
            return False, "sha256 不匹配"
        return True, ""
    except Exception as e:
        return False, str(e)[:200]


def _download_verify(url: str, sums_url: str, dest: str, token: str = "",
                     match_name: str = "") -> tuple:
    """引擎侧下载 + sha256 校验。已有缓存先校验（命中即免重下）。
    match_name = sums 匹配名（默认 basename(dest)）。返回 (ok, msg)。"""
    match = match_name or os.path.basename(dest)
    if os.path.isfile(dest):
        ok, msg = _verify_sums(dest, sums_url, match, token)
        if ok:
            return True, ""            # 缓存命中
        try:
            os.remove(dest)            # 校验不过 → 重下
        except OSError:
            pass
    auth = ("x-access-token", token) if token else None
    try:
        with httpx.stream("GET", url, auth=auth, timeout=600,
                          follow_redirects=True, headers=_UA) as r:
            if r.status_code >= 400:
                return False, f"HTTP {r.status_code}"
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
        return _verify_sums(dest, sums_url, match, token)
    except Exception as e:
        return False, str(e)[:200]


def device_fetch_cmd(file_name: str, url: str, sums_url: str) -> str:
    """设备侧获取+校验命令（下载到 /tmp，行级 sums 后 sha256sum -c）。"""
    cmd = f"cd /tmp && wget --no-check-certificate -O '{file_name}' '{url}'"
    if sums_url:
        cmd += (f" && wget --no-check-certificate -O '{file_name}.sums' '{sums_url}'"
                f" && grep -E '[[:space:]]\\*?{re.escape(file_name)}$' '{file_name}.sums' > '{file_name}.mine'"
                f" && sha256sum -c '{file_name}.mine'")
    return cmd


# --------------------------------------------------------------------------
# 渠道解析（有序 failover）
# --------------------------------------------------------------------------

def resolve(src: dict, dev: dict, ctx) -> dict | None:
    """按 fetch 链获取固件。返回:
    {"kind":"local","path":...} | {"kind":"device","file":...,"url":...} | None
    """
    channels = src.get("fetch") or [{"type": "local_publish"}]
    token = ""
    for c in channels:
        ctype = c.get("type")
        if ctype == "github_release":
            if str(c.get("token_ref", "")).startswith("secret:") \
                    and getattr(ctx, "secrets", None):
                token = ctx.secrets.get(c["token_ref"][7:]) or ""
            if not token:
                # 仅 github 渠道回落 env（不把 token 发给镜像站等第三方）
                token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        ctx.emit(f"获取渠道尝试：{ctype}", code="fetch_try", device=dev.get("id"))
        try:
            if ctype == "local_publish":
                # 可双路径覆盖：channel.file 指定固件文件（缺省 = 系列 publish_to）
                p = c.get("file") or src.get("publish_to") or ""
                if p and os.path.isfile(p):
                    return {"kind": "local", "path": p, "channel": ctype,
                            "date_file": c.get("date_file") or src.get("date_file") or ""}
                ctx.emit(f"local_publish 不存在: {p}", level="warn",
                         code="fetch_miss", device=dev.get("id"))
            elif ctype == "http_mirror":
                file_name = c.get("file") or os.path.basename(src.get("publish_to") or "")
                if (c.get("url") or "").strip():
                    # 双 URL 直填：固件完整链接（跨站/子路径偏差均可）
                    url = c["url"].strip()
                    file_name = os.path.basename(url.split("?")[0]) or file_name
                else:
                    base = (c.get("base_url") or "").rstrip("/")
                    if not base or not file_name:
                        ctx.emit("http_mirror 配置不完整（需 url 或 base_url/file）",
                                 level="warn", code="fetch_cfg", device=dev.get("id"))
                        continue
                    url = f"{base}/{file_name}"
                sums = f"{url}.sha256sums"
                if (c.get("deliver") or "device") == "engine":
                    dest = _cache_path(ctx, file_name)
                    ok, msg = _download_verify(url, sums, dest, token, match_name=file_name)
                    if ok:
                        return {"kind": "local", "path": dest, "channel": ctype}
                    ctx.emit(f"engine 下载失败: {msg}", level="warn",
                             code="fetch_fail", device=dev.get("id"))
                else:
                    return {"kind": "device", "file": file_name, "url": url,
                            "sums": sums, "channel": ctype}
            elif ctype == "github_release":
                tag = github_latest_tag(src, token)
                if not tag:
                    ctx.emit(f"github tag 解析失败（repo/glob 无匹配）", level="warn",
                             code="fetch_fail", device=dev.get("id"))
                    continue
                repo = c.get("repo")
                asset = c.get("asset") or os.path.basename(src.get("publish_to") or "")
                url = f"https://github.com/{repo}/releases/download/{tag}/{asset}"
                ctx.emit(f"github 最新 tag: {tag}", code="fetch_tag",
                         device=dev.get("id"), tag=tag)
                if (c.get("deliver") or "engine") == "device":
                    sums = (f"https://github.com/{repo}/releases/download/{tag}/sha256sums"
                            if c.get("verify", True) else "")
                    return {"kind": "device", "file": asset, "url": url,
                            "sums": sums, "channel": ctype, "tag": tag}
                dest = _cache_path(ctx, f"{repo.replace('/', '-')}-{tag}-{asset}")
                sums = (f"https://github.com/{repo}/releases/download/{tag}/sha256sums"
                        if c.get("verify", True) else "")
                ok, msg = _download_verify(url, sums, dest, token, match_name=asset)
                if ok:
                    return {"kind": "local", "path": dest, "channel": ctype, "tag": tag}
                ctx.emit(f"github 下载失败: {msg}", level="warn",
                         code="fetch_fail", device=dev.get("id"))
        except Exception as e:
            ctx.emit(f"渠道 {ctype} 异常: {e}", level="warn",
                     code="fetch_exc", device=dev.get("id"))
    return None


def _cache_path(ctx, name: str) -> str:
    d = os.path.join(getattr(ctx.store, "data_dir", "/data"), CACHE_DIR_NAME)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, name)


def dispatch_build(store, secrets, src_id: str, log=None) -> dict:
    """手动与计划派发共用入口；监控记账失败不能引起重复派发。

    首次请求失败且属于可重试错误（网络异常、GitHub 5xx/403/429）时，
    后台每 60 秒重试一次，最多 5 次；返回 retrying 标记，不阻塞调用方。
    """
    at = _iso_now()
    try:
        result = _dispatch(store, secrets, src_id, log)
    except (ValueError, httpx.HTTPError) as exc:
        if _dispatch_retryable(exc) and DISPATCH_RETRY_MAX > 0:
            _log(log, "warn", "build",
                 f"触发编译失败: {exc}；{DISPATCH_RETRY_DELAY}s 后重试"
                 f"（1/{DISPATCH_RETRY_MAX}）",
                 code="build_retry_pending", src_id=src_id,
                 attempt=1, max=DISPATCH_RETRY_MAX, delay=DISPATCH_RETRY_DELAY)
            _start_retry(store, secrets, src_id, log)
            return {"queued": False, "retrying": True,
                    "retry_after_s": DISPATCH_RETRY_DELAY,
                    "attempts": DISPATCH_RETRY_MAX, "error": str(exc)}
        _record_dispatch(store, src_id, at, log, error=type(exc).__name__)
        raise
    _record_dispatch(store, src_id, at, log, run_id=result.get("run_id"))
    return result


def _iso_now() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _record_dispatch(store, src_id, at, log, *, error=None, run_id=None):
    """云编译监控记账；记账失败绝不能引起重复派发。"""
    monitor = getattr(store, "cloud_monitor", None)
    if monitor is None:
        return
    try:
        monitor.dispatched(src_id, at, error=error, run_id=run_id)
    except Exception:
        _log(log, "warn", "build", "编译状态记账失败",
             code="cloud_record_error", src_id=src_id)


def _dispatch_retryable(exc) -> bool:
    if isinstance(exc, BuildDispatchError):
        return exc.retryable
    return isinstance(exc, httpx.HTTPError)


def _log(log, level, source, msg, **fields):
    if log is not None:
        log.log(level, source, msg, **fields)


def _start_retry(store, secrets, src_id, log):
    threading.Thread(target=_retry_dispatch,
                     args=(store, secrets, src_id, log),
                     daemon=True, name=f"build-retry-{src_id}").start()


def _retry_dispatch(store, secrets, src_id, log):
    """首次派发失败后的后台重试：每 60s 一次，最多 DISPATCH_RETRY_MAX 次。"""
    for attempt in range(1, DISPATCH_RETRY_MAX + 1):
        time.sleep(DISPATCH_RETRY_DELAY)
        at = _iso_now()
        try:
            result = _dispatch(store, secrets, src_id, log)
        except Exception as exc:
            if not _dispatch_retryable(exc) or attempt >= DISPATCH_RETRY_MAX:
                _record_dispatch(store, src_id, at, log, error=type(exc).__name__)
                _log(log, "error", "build",
                     f"触发编译失败（重试 {attempt} 次后仍失败）: {exc}",
                     code="build_retry_fail", src_id=src_id,
                     attempt=attempt, max=DISPATCH_RETRY_MAX)
                return
            _log(log, "warn", "build",
                 f"触发编译失败: {exc}；{DISPATCH_RETRY_DELAY}s 后重试"
                 f"（{attempt + 1}/{DISPATCH_RETRY_MAX}）",
                 code="build_retry_pending", src_id=src_id,
                 attempt=attempt + 1, max=DISPATCH_RETRY_MAX, delay=DISPATCH_RETRY_DELAY)
            continue
        _record_dispatch(store, src_id, at, log, run_id=result.get("run_id"))
        _log(log, "info", "build",
             f"触发编译重试成功（第 {attempt} 次）: {src_id}",
             code="build_retry_ok", src_id=src_id, attempt=attempt)
        return


def _dispatch(store, secrets, src_id: str, log=None) -> dict:
    from urllib.parse import quote
    src = next((x for x in store.list_firmware_sources() if x.get("id") == src_id), None)
    if not src:
        raise ValueError("firmware source not found")
    b = src.get("build")
    if not b:
        raise ValueError("未配置 build")
    tr = str(b.get("token_ref") or "")
    token = secrets.get(tr[7:]) or "" if tr.startswith("secret:") else ""
    if not token:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        raise ValueError("build 缺 token（凭据库绑定 token_ref 或注入 env）")
    try:
        baseline = build_fingerprint(src, token)
    except Exception:
        baseline = ""
    url = (f"https://api.github.com/repos/{b['repo']}/actions/workflows/"
           f"{quote(b['workflow'])}/dispatches")
    r = httpx.post(url,
                   json={"ref": b.get("ref") or "main", "inputs": b.get("inputs") or {}},
                   headers={"Authorization": f"Bearer {token}",
                            "Accept": "application/vnd.github+json"},
                   timeout=30)
    if r.status_code not in (200, 201, 204):
        raise BuildDispatchError(
            f"GitHub HTTP {r.status_code}: {r.text[:200]}",
            retryable=r.status_code >= 500 or r.status_code in (403, 429))
    if baseline:
        b["last_seen_fingerprint"] = baseline
    from datetime import datetime
    b["dispatched_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    store.save()
    if log is not None:
        log.log("info", "build", f"已触发编译: {b['repo']} {b['workflow']}",
                code="build_trigger", src_id=src_id)
    result = {"queued": True, "baseline": baseline[:120]}
    if r.content:
        try:
            data = r.json()
            rid = data.get("workflow_run_id") if isinstance(data, dict) else None
            if type(rid) is int and rid > 0:
                result["run_id"] = rid
        except ValueError:
            pass
    return result
