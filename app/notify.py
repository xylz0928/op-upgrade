"""通知（M3）：机制完全复用 DockerKeeper `notify.py`，内容 = 升级运行报告（DESIGN §3.5）。

- 单选通道 `email | dingtalk | none`；env 优先（NOTIFY_*），系统内配置兜底。
- email = smtplib（SSL/STARTTLS，密码走 SecretStore ref）；
  钉钉 = webhook + HMAC-SHA256 加签（sign 的 = 必须 urlencode）+ 18000 UTF-8 字节保守截断。
- mode: fail_only（默认，run 收尾有失败/取消才发）| always。
- **run 级聚合**：一次跑（1 台或多台）只发一条；运行中零即时告警（唯一例外：计划错过，
  由调用方用 send_custom）。
- 发送失败绝不阻塞业务，只记 JSONL。
"""
import base64
import hashlib
import hmac
import os
import time
import urllib.parse
from datetime import datetime

import httpx

from .engine import CODE_TEXT, code_text, stage_name


def env_info() -> dict:
    """env 透传探测（前端据此灰显系统内设置）。"""
    email_env = bool(os.environ.get("NOTIFY_EMAIL_HOST") and os.environ.get("NOTIFY_EMAIL_TO"))
    ding_env = bool(os.environ.get("NOTIFY_DINGTALK_WEBHOOK"))
    ch = (os.environ.get("NOTIFY_CHANNEL") or "").strip().lower()
    if ch not in ("email", "dingtalk"):
        ch = "email" if email_env else ("dingtalk" if ding_env else "none")
    mode = (os.environ.get("NOTIFY_MODE") or "").strip()
    lang = (os.environ.get("NOTIFY_LANG") or "").strip()
    return {"channel": ch, "email": email_env, "dingtalk": ding_env,
            "mode": mode if mode in ("fail_only", "always") else None,
            "notify_lang": lang if lang in ("zh-CN", "en-US") else None}


def env_fields() -> dict:
    """逐字段 env 值（灰显用）；密码/secret 只回 set 标记。"""
    return {
        "email": {
            "host": os.environ.get("NOTIFY_EMAIL_HOST") or "",
            "port": os.environ.get("NOTIFY_EMAIL_PORT") or "",
            "user": os.environ.get("NOTIFY_EMAIL_USER") or "",
            "from": os.environ.get("NOTIFY_EMAIL_FROM") or "",
            "to": os.environ.get("NOTIFY_EMAIL_TO") or "",
            "password_set": bool(os.environ.get("NOTIFY_EMAIL_PASSWORD")),
        },
        "dingtalk": {
            "webhook": os.environ.get("NOTIFY_DINGTALK_WEBHOOK") or "",
            "secret_set": bool(os.environ.get("NOTIFY_DINGTALK_SECRET")),
        },
    }


def _email_cfg(cfg: dict, secrets) -> dict:
    if env_info()["email"]:
        return {
            "host": os.environ.get("NOTIFY_EMAIL_HOST"),
            "port": int(os.environ.get("NOTIFY_EMAIL_PORT") or 465),
            "user": os.environ.get("NOTIFY_EMAIL_USER") or "",
            "password": os.environ.get("NOTIFY_EMAIL_PASSWORD") or "",
            "from": os.environ.get("NOTIFY_EMAIL_FROM") or "",
            "to": os.environ.get("NOTIFY_EMAIL_TO") or "",
            "ssl": (os.environ.get("NOTIFY_EMAIL_SSL") or "1") not in ("0", "false"),
        }
    e = dict((cfg.get("email") or {}))
    ref = e.pop("password_ref", None)
    e["password"] = (secrets.get(ref[7:]) if ref and str(ref).startswith("secret:")
                     and secrets else "") or e.get("password") or ""
    return e


def _ding_cfg(cfg: dict) -> dict:
    if env_info()["dingtalk"]:
        return {"webhook": (os.environ.get("NOTIFY_DINGTALK_WEBHOOK") or "").strip(),
                "secret": (os.environ.get("NOTIFY_DINGTALK_SECRET") or "").strip()}
    d = dict(cfg.get("dingtalk") or {})
    return d


def _send_email(e: dict, subject: str, text: str, html: str | None = None) -> None:
    import smtplib
    from email.mime.text import MIMEText
    host, port = e.get("host"), int(e.get("port") or 465)
    if not host or not e.get("to"):
        raise RuntimeError("email 缺少 host/to")
    msg = MIMEText(html or text, "html" if html else "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = e.get("from") or e.get("user") or ""
    msg["To"] = e["to"]
    smtp = smtplib.SMTP_SSL(host, port, timeout=20) if (e.get("ssl", True) or port == 465) \
        else smtplib.SMTP(host, port, timeout=20)
    try:
        if not e.get("ssl", True) and port != 465:
            smtp.starttls()
        if e.get("user"):
            smtp.login(e["user"], e.get("password") or "")
        smtp.sendmail(msg["From"], [x.strip() for x in e["to"].split(",") if x.strip()],
                      msg.as_string())
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


def _send_dingtalk(d: dict, title: str, text: str) -> None:
    url = d.get("webhook") or ""
    if not url:
        raise RuntimeError("钉钉缺少 webhook")
    secret = (d.get("secret") or "").strip()
    if secret:
        ts = str(int(time.time() * 1000))
        sign = base64.b64encode(
            hmac.new(secret.encode(), f"{ts}\n{secret}".encode(),
                     hashlib.sha256).digest()).decode()
        # encodeURIComponent 语义：'=' 必须编码（漏编码 → errcode 310000）
        url = f"{url}&timestamp={ts}&sign={urllib.parse.quote(sign, safe='')}"
    maxb = 18000
    if len(text.encode("utf-8")) > maxb:
        cut = text.encode("utf-8")[:maxb - 160].decode("utf-8", errors="ignore")
        text = cut.rstrip() + "\n\n…(truncated)"
    r = httpx.post(url, json={"msgtype": "markdown",
                              "markdown": {"title": title, "text": text}},
                   timeout=15)
    if r.status_code >= 400:
        raise RuntimeError(f"钉钉 HTTP {r.status_code}: {r.text[:160]}")
    body = r.json() if "json" in (r.headers.get("content-type") or "") else {}
    if isinstance(body, dict) and body.get("errcode"):
        raise RuntimeError(f"钉钉 errcode={body.get('errcode')}: {body.get('errmsg')}")


# --------------------------------------------------------------------------
# 运行报告（run 级聚合，DESIGN §3.5 内容层）
# --------------------------------------------------------------------------

_EMOJI = {0: "✅", 5: "🟡"}


def _fmt_dur(sec) -> str:
    sec = max(0, int(round(float(sec or 0))))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m}m" if m else f"{h}h"


def run_report(run: dict, lang: str = "zh") -> tuple:
    """(subject, markdown, html) —— 一次跑一条（DESIGN §3.5）；按通知语言双语渲染。"""
    zh = lang != "en"
    results = run.get("results") or []
    ok = sum(1 for r in results if r.get("code") == 0)
    fail = len(results) - ok
    dur = _fmt_dur((run.get("summary") or {}).get("duration_s"))
    _st = stage_name(run.get("stage"), lang)
    subject = (f"op-upgrade · {_st}：成功 {ok} 项 / 失败 {fail} 项 · 耗时 {dur}"
               if zh else
               f"op-upgrade · {_st}: {ok} succeeded / {fail} failed · {dur}")
    if run.get("name") and run.get("name") != run.get("stage"):
        subject = f"{run['name']} · {subject}"

    lines_ok, lines_fail, snap_lines = [], [], []
    for r in results:
        code = r.get("code", 1)
        emoji = _EMOJI.get(code, "❌")
        text = code_text(code, lang)
        # 成功项不显示数字 0：否则“0 成功”会被读成成功数量为零。
        # 非零结果保留退出码，便于直接定位失败类型。
        label = text if code == 0 else f"{code} {text}"
        line = f"{emoji} `{r.get('id')}` **{label}**"
        if code != 0 and r.get("msg"):
            line += f" — `{str(r['msg'])[:160]}`"
        (lines_ok if code == 0 else lines_fail).append(line)
        if r.get("snapshot"):
            snap_lines.append(f"🔄 `{r.get('id')}` " +
                              (f"回滚到 {r['snapshot']}" if zh
                               else f"rolled back to {r['snapshot']}"))
        if r.get("delete"):
            snap_lines.append(f"🗑 `{r.get('id')}` " +
                              (f"清理快照 {len(r['delete'])} 个: " if zh
                               else f"cleaned {len(r['delete'])} snapshots: ") +
                              ", ".join(r["delete"][:6]))
        if r.get("applied") is False and r.get("delete"):
            snap_lines[-1] = f"👁 `{r.get('id')}` " + \
                (f"清理预览（未执行）: " if zh else "clean preview (not applied): ") + \
                ", ".join(r["delete"][:6])
        c = r.get("clean")
        if c:
            snap_lines.append(f"🧹 `{r.get('id')}` " +
                              (f"自动清理: {c.get('msg')}" if zh
                               else f"auto-clean: {c.get('msg')}"))

    md = [f"### {subject}",
          f"**{run.get('finished_at') or run.get('created_at')}** · run `{run.get('id')}`"]
    if lines_fail:
        md += ["", (f"**失败（{len(lines_fail)}）**" if zh
                    else f"**Failed ({len(lines_fail)})**")]
        md += [f"{i}. {ln}" for i, ln in enumerate(lines_fail, 1)]
    if lines_ok:
        md += ["", (f"**成功（{len(lines_ok)}）**" if zh
                    else f"**Succeeded ({len(lines_ok)})**")]
        md += [f"{i}. {ln}" for i, ln in enumerate(lines_ok, 1)]
    if snap_lines:
        md += ["", ("**快照动作**" if zh else "**Snapshot actions**")] + \
               [f"- {ln}" for ln in snap_lines]
    md_text = "\n".join(md)

    rows = []
    for r in results:
        code = r.get("code", 1)
        color = "#16a34a" if code == 0 else ("#e0a013" if code == 5 else "#dc2626")
        emoji = _EMOJI.get(code, "❌")
        detail = str(r.get("msg") or "")[:220] if code != 0 else ""
        label = text if code == 0 else f"{code} {text}"
        rows.append(
            f'<tr><td style="color:{color};font-weight:700;padding-right:6px">{emoji}</td>'
            f'<td style="font-family:ui-monospace,Menlo,monospace;padding-right:8px">'
            f'<b>{r.get("id")}</b></td>'
            f'<td style="color:{color};white-space:nowrap">{label}</td>'
            f'<td style="color:#555;font-size:12px">{detail}</td></tr>')
    html = ('<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif">'
            '<h3 style="margin:0 0 4px;font-size:16px"> + ("op-upgrade 运行报告" if zh else "op-upgrade run report") + </h3>'
            f'<div style="color:#444;font-size:13px">{subject}<br>'
            f'{run.get("finished_at") or run.get("created_at")} · run {run.get("id")}</div>'
            '<table style="border-collapse:collapse;margin-top:8px;width:100%;font-size:13px">'
            + "".join(rows) + "</table></div>")
    return subject, md_text, html


def send_run(store, secrets, run: dict, event_log=None) -> None:
    """run 收尾自动通知（fail_only 默认；运行中零告警）。"""
    try:
        cfg = store.get_notify() if hasattr(store, "get_notify") else {}
        env = env_info()
        ch = env["channel"] if env["channel"] not in (None, "", "none") \
            else (cfg.get("channel") or "none")
        if ch in (None, "", "none"):
            return
        mode = env.get("mode") or cfg.get("mode") or "fail_only"
        failed = int((run.get("summary") or {}).get("failed") or 0)
        if mode == "fail_only" and not failed and run.get("status") != "canceled":
            return
        lang = "en" if cfg.get("notify_lang") == "en-US" else "zh"
        subject, md, html = run_report(run, lang)
        send(cfg, secrets, subject, md, html=html)
        if event_log:
            event_log.log("info", "notify", f"通知已发送（通道 {ch}）",
                          code="notify_sent", run_id=run.get("id"), channel=ch)
    except Exception as e:
        if event_log:
            event_log.log("error", "notify", f"通知发送失败: {e}",
                          code="notify_fail", run_id=run.get("id"))
        return


def send(cfg: dict, secrets, subject: str, text: str, html: str | None = None) -> None:
    env = env_info()
    ch = env["channel"] if env["channel"] not in (None, "", "none") \
        else (cfg.get("channel") or "none")
    if ch == "email":
        _send_email(_email_cfg(cfg, secrets), subject, html or text,
                    html=html if html else None)
    elif ch == "dingtalk":
        _send_dingtalk(_ding_cfg(cfg), subject, text)
    else:
        raise RuntimeError("channel=none")


def send_custom(store, secrets, subject: str, text: str, event_log=None) -> None:
    """非 run 事件通知（计划错过 / watcher 检出新版等唯一例外）。"""
    try:
        cfg = store.get_notify() if hasattr(store, "get_notify") else {}
        send(cfg, secrets, subject, text)
        if event_log:
            event_log.log("info", "notify", f"通知已发送: {subject}",
                          code="notify_sent")
    except Exception as e:
        if event_log:
            event_log.log("error", "notify", f"通知发送失败: {e}", code="notify_fail")
