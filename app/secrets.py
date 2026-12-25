"""凭据库：AES-GCM 加密落盘，master key 走 env `SECRET_KEY`（不进配置卷、不进备份明文）。

- ref 模型（同 DockerKeeper）：配置里只存 `<field>_ref`，明文永不出现在 config.json / API / 日志。
- SECRET_KEY 未设时兜底生成 data_dir/.master.key（0600）并记警告——开发可用，生产应走 env。
- ssh 私钥类凭据按需物化到 data_dir/secret_keys/<id>（0600），供 `ssh -i` 使用。
"""
import base64
import hashlib
import json
import os
import secrets as pysecrets
import tempfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class SecretStore:
    def __init__(self, data_dir: str, log=None):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "secrets.json")
        # 物化目录放 /tmp（容器本地 FS，POSIX 权限可靠）：
        # 数据卷可能是 CIFS 等 nounix 挂载（chmod 无效，file_mode 强制 0755），
        # ssh 私钥 755 会被拒绝（UNPROTECTED PRIVATE KEY FILE）。/tmp 重启丢失 → 每次懒物化。
        self.keys_dir = os.path.join(tempfile.gettempdir(), "opup-secret-keys")
        self.log = log
        self._key = self._load_master_key()
        self._data = self._load()

    # ---------- master key ----------
    def _load_master_key(self) -> bytes:
        env = (os.environ.get("SECRET_KEY") or "").strip()
        if env:
            try:
                return bytes.fromhex(env) if len(env) == 64 else hashlib.sha256(env.encode()).digest()
            except ValueError:
                return hashlib.sha256(env.encode()).digest()
        mk = os.path.join(self.data_dir, ".master.key")
        try:
            with open(mk, "rb") as f:
                raw = f.read().strip()
            if len(raw) == 64:
                return bytes.fromhex(raw.decode())
        except OSError:
            pass
        raw = pysecrets.token_hex(32)
        os.makedirs(self.data_dir, exist_ok=True)
        with open(mk, "w", encoding="utf-8") as f:
            f.write(raw)
        os.chmod(mk, 0o600)
        if self.log:
            self.log.log("warn", "secrets",
                         "SECRET_KEY 未设置，已生成本地 .master.key（生产请改用 env）",
                         code="secret_master_local")
        return bytes.fromhex(raw)

    # ---------- 存取 ----------
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def set(self, sid: str, kind: str, label: str, value: str) -> dict:
        if not value:
            raise ValueError("value 为空")
        nonce = os.urandom(12)
        ct = AESGCM(self._key).encrypt(nonce, value.encode("utf-8"), sid.encode())
        fp = ""
        if kind == "ssh_key":
            fp = "sha256:" + hashlib.sha256(value.encode()).hexdigest()[:16]
        elif value:
            fp = "…" + value[-4:]
        from datetime import datetime
        self._data[sid] = {
            "kind": kind, "label": label or sid, "fingerprint": fp,
            "created": datetime.now().astimezone().isoformat(timespec="seconds"),
            "nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ct).decode(),
        }
        self._save()
        if kind == "ssh_key":
            self.materialize(sid)          # 立即物化，路径可被 key_ref 引用
        return self.meta(sid)

    def update_meta(self, sid: str, kind: str | None = None,
                    label: str | None = None) -> dict:
        """只改 kind/label，不动加密值（编辑时 value 留空走此路径）。"""
        rec = self._data.get(sid)
        if not rec:
            raise KeyError(sid)
        if kind:
            rec["kind"] = kind
        if label:
            rec["label"] = label
        self._save()
        if rec.get("kind") == "ssh_key":
            self.materialize(sid)
        return self.meta(sid)

    def get(self, sid: str) -> str | None:
        ent = self._data.get(sid)
        if not ent:
            return None
        try:
            pt = AESGCM(self._key).decrypt(
                base64.b64decode(ent["nonce"]), base64.b64decode(ent["ct"]), sid.encode())
            return pt.decode("utf-8")
        except Exception:
            return None

    def delete(self, sid: str) -> bool:
        if sid not in self._data:
            return False
        del self._data[sid]
        self._save()
        try:
            os.remove(os.path.join(self.keys_dir, sid))
        except OSError:
            pass
        return True

    def meta(self, sid: str) -> dict:
        ent = self._data.get(sid) or {}
        # 指纹仅 ssh_key 返回（sha256 不可逆）；password/token 等的“…末4位”属明文片段，一律不回传
        fp = ent.get("fingerprint", "") if ent.get("kind") == "ssh_key" else ""
        return {"id": sid, "kind": ent.get("kind", ""), "label": ent.get("label", ""),
                "fingerprint": fp, "created": ent.get("created", "")}

    def list(self) -> list:
        return [self.meta(k) for k in self._data]

    def materialize(self, sid: str) -> str | None:
        """解密 ssh key → secret_keys/<sid>（0600），返回路径（供 ssh -i）。"""
        val = self.get(sid)
        if val is None:
            return None
        os.makedirs(self.keys_dir, exist_ok=True)
        p = os.path.join(self.keys_dir, sid)
        with open(p, "w", encoding="utf-8") as f:
            f.write(val)
        os.chmod(p, 0o600)
        return p
