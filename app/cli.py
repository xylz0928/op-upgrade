"""op-upgrade CLI（进程外入口）：与 UI 同一 API 的命令行封装。

用法:
  python3 -m app.cli run <stage> [--only a,b] [--dry-run] [--apply]
  python3 -m app.cli plan            # 打印计划与下次运行
  python3 -m app.cli status          # 舰队状态摘要
外部系统 cron 也可直接调本 CLI（破坏性阶段自动走 prepare→start 令牌流）。
"""
import argparse
import json
import os
import sys
import time
import urllib.request

# 容器内 uvicorn 监听 8080；dev/外部可用 OPUPGRADE_API 覆盖
BASE = os.environ.get("OPUPGRADE_API") or "http://127.0.0.1:8080"
STAGES = ("publish", "snapshot", "snapshot-clean", "upgrade")


def _req(path, data=None, retries: int = 3):
    body = json.dumps(data).encode() if data is not None else None
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(BASE + path, data=body,
                                         headers={"Content-Type": "application/json"},
                                         method="POST" if body is not None else "GET")
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except Exception as e:              # 瞬时故障（重启窗口/连接抖动）→ 重试
            last = e
            time.sleep(2 * (i + 1))
    raise SystemExit(f"op-upgrade: 请求失败 {path}: {last}")


def main() -> int:
    p = argparse.ArgumentParser(prog="op-upgrade")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("stage", choices=list(STAGES))
    r.add_argument("--only", default="", help="逗号分隔设备 id（空 = 自动化成员）")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--apply", action="store_true", help="snapshot-clean 实际执行")
    sub.add_parser("plan")
    sub.add_parser("status")
    args = p.parse_args()

    if args.cmd == "plan":
        d = _req("/api/plan")
        for k in STAGES:
            expr = (d.get("plan", {}).get(k) or "").strip()
            print(f"{k:16s} {expr or '(off)':16s} next: {d.get('next', {}).get(k, '')}")
        return 0

    if args.cmd == "status":
        d = _req("/api/status?refresh=1")
        s = d["summary"]
        print(f"online {s['online']}/{s['total']}  need_upgrade={s['need_upgrade']}  "
              f"snap_over={s['snap_over']}")
        for r_ in d["devices"]:
            print(f"  {r_['id']:16s} {'UP  ' if r_['online'] else 'DOWN'} "
                  f"{r_['build_date'] or '-':12s} exp {r_['expected'] or '-'}")
        return 0

    targets = [x for x in args.only.split(",") if x]
    opts = {}
    if args.dry_run:
        opts["dry_run"] = True
    if args.apply:
        opts["apply"] = True
    token = ""
    if args.stage in ("upgrade", "publish", "snapshot-clean") and not args.dry_run:
        token = _req("/api/runs/prepare",
                     {"stage": args.stage, "targets": targets})["token"]
    run = _req("/api/runs", {"stage": args.stage, "targets": targets, "opts": opts,
                             "confirm_token": token, "name": args.stage})
    rid = run["id"]
    while True:
        time.sleep(3)
        r2 = _req("/api/runs/" + rid)
        if r2["status"] in ("success", "failed", "canceled"):
            print(json.dumps({"run": rid, "status": r2["status"],
                              "summary": r2.get("summary", {})}, ensure_ascii=False))
            for e in r2.get("events", []):
                print(f"  [{e.get('code', '')}] {e['msg']}")
            return 0 if r2["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
