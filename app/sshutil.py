"""系统 ssh 封装（M1 只读探测用）。

- 系统 ssh + 显式选项；BatchMode=yes（无交互，缺凭据立即失败 = 探测的正确语义）。
- StrictHostKeyChecking=no + UserKnownHostsFile=/dev/null：容器内 ephemeral known_hosts
  （OP 终端 host key 频繁变化，与现有脚本/DSH 约定一致）。
- key 以文件路径传入（-i），不进 argv 明文；M2 传输时 scp 强制 -O（dropbear 只认 legacy scp）。
"""
import subprocess

BASE_OPTS = [
    "-o", "ConnectTimeout=10",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR",
]


def ssh_cmd(host: str, port, cmd: str, key: str | None = None, timeout: int = 25,
            user: str = "root") -> tuple[int, str, str]:
    """执行一条远端命令，返回 (rc, stdout, stderr)；超时 rc=124。"""
    if not host:
        return 2, "", "no host"
    argv = ["ssh", "-p", str(port or 22), *BASE_OPTS]
    if key:
        argv += ["-i", key]
    argv += [f"{user}@{host}", cmd]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as e:
        return 127, "", str(e)


def key_path(ref: str | None, default: str | None) -> str | None:
    """key_ref 解析：
    - `secret:<id>` → SecretStore 物化路径（凭据库，M3）
    - 绝对路径直接用；否则视为 /keys 下文件名；空 → default。
    """
    r = (ref or "").strip()
    if r.startswith("secret:"):
        return _secret_resolver(r[7:]) if _secret_resolver else None
    r = r or (default or "").strip()
    if not r:
        return None
    if not r.startswith("/"):
        r = "/keys/" + r
    return r


_secret_resolver = None


def set_secret_resolver(fn) -> None:
    """main 启动时注入：secret:<id> → 物化后的私钥文件路径。"""
    global _secret_resolver
    _secret_resolver = fn
