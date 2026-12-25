"""配置存储：JSON 落盘（0600，原子写）——复用 DockerKeeper ConfigStore 模式。

- 落盘格式 JSON（DESIGN §7 定稿：标准库零依赖，弃 YAML/PyYAML 控镜像体积）。
- M1 无 secret 字段；字段模型预留 *_ref（M3 SecretStore 接线）。
"""
import copy
import json
import os

DEFAULT_CONFIG = {
    "settings": {
        "lang": "auto",
        "theme": "auto",
        "default_key": "/keys/id_rsa",   # ssh 默认私钥路径（容器内），设备可用 key_ref 覆盖
    },
    "pve_hosts": [],                     # [{id, host, port, key_ref?}]
    "firmware_sources": [],              # 见 DESIGN §3（fetch/build 字段 M2/M3 接线）
    "devices": [],                       # 见 DESIGN §3（entry 通道有序列表）
    "snapshot_policy": {
        "marker": "Updater-",
        "legacy_markers": [],
        "name_template": "Updater-{yymmdd}{nn}",
        "keep_max": 3,
        "auto_clean": "after_success",
    },
    "plan": {
        "publish": "",
        "snapshot": "",
        "upgrade": "",
        "upgrade_primary": "",
        "snapshot_clean": "",
    },
    "notify": {
        "channel": "none",
        "mode": "fail_only",
        "email": {},
        "dingtalk": {},
        "notify_lang": "zh-CN",
    },
}

# 公开输出时需要脱敏的段（M3 起含明文密码/webhook；M1 先按结构裁）
_SECRET_SECTIONS = ("notify",)


class ConfigStore:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "config.json")
        os.makedirs(data_dir, exist_ok=True)
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self._data = json.load(f)
            self._merge_defaults()
        else:
            self._data = copy.deepcopy(DEFAULT_CONFIG)
            self.save()

    def _merge_defaults(self) -> None:
        """旧配置补新键（前向兼容），不覆盖已有值。"""
        changed = False

        def merge(base: dict, extra: dict) -> None:
            nonlocal changed
            for k, v in extra.items():
                if k not in base:
                    base[k] = copy.deepcopy(v)
                    changed = True
                elif isinstance(v, dict) and isinstance(base[k], dict):
                    merge(base[k], v)

        merge(self._data, DEFAULT_CONFIG)
        if changed:
            self.save()

    @property
    def data(self) -> dict:
        return self._data

    def save(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    # ---------- settings（M1 仅 lang/theme 可写） ----------
    def get_settings(self) -> dict:
        return self._data.setdefault("settings", copy.deepcopy(DEFAULT_CONFIG["settings"]))

    def set_settings(self, patch: dict) -> dict:
        st = self.get_settings()
        for k in ("lang", "theme"):
            if k in patch and patch[k] in ("auto", "zh", "en", "light", "dark"):
                st[k] = patch[k]
        # 仓库根（临时仓 → 正式仓 全树同步）：绝对路径或空串（清除）
        for k in ("temp_root", "archive_root"):
            if k in patch:
                v = patch[k]
                if isinstance(v, str) and (v == "" or v.startswith("/")):
                    st[k] = v
        # 默认密钥：凭据下拉“跟随默认”的指向（挂载路径或 secret:<id>）
        if "default_key" in patch:
            v = patch["default_key"]
            if isinstance(v, str) and (v.startswith("/") or v.startswith("secret:")):
                st["default_key"] = v
        # 等待参数（两组，按 type 自动匹配）：仅收10-7200秒的整数
        if isinstance(patch.get("waits"), dict):
            wcur = dict(st.get("waits") or {})
            for grp in ("vm", "bare"):
                g = patch["waits"].get(grp)
                if not isinstance(g, dict):
                    continue
                gcur = dict(wcur.get(grp) or {})
                for k in ("shutdown", "reboot"):
                    try:
                        v = int(g.get(k))
                    except (TypeError, ValueError):
                        continue
                    if 10 <= v <= 7200:
                        gcur[k] = v
                if gcur:
                    wcur[grp] = gcur
            g = patch["waits"].get("settle")
            if isinstance(g, dict):
                gcur = dict(wcur.get("settle") or {})
                for k in ("ok", "fail"):
                    try:
                        v = int(g.get(k))
                    except (TypeError, ValueError):
                        continue
                    if 10 <= v <= 7200:
                        gcur[k] = v
                if gcur:
                    wcur["settle"] = gcur
            if wcur:
                st["waits"] = wcur
        self.save()
        return st

    # ---------- 只读段访问 ----------
    def list_devices(self) -> list:
        return self._data.get("devices") or []

    def list_firmware_sources(self) -> list:
        return self._data.get("firmware_sources") or []

    def list_pve_hosts(self) -> list:
        return self._data.get("pve_hosts") or []

    def get_snapshot_policy(self) -> dict:
        return self._data.get("snapshot_policy") or copy.deepcopy(DEFAULT_CONFIG["snapshot_policy"])

    def get_plan(self) -> dict:
        return self._data.get("plan") or {}

    def set_plan(self, patch: dict) -> dict:
        p = dict(self.get_plan())
        for k in ("publish", "snapshot", "upgrade", "snapshot_clean"):
            if k in patch:
                p[k] = (patch[k] or "").strip()
        if isinstance(patch.get("build"), dict):
            p["build"] = {str(a): str(b or "").strip()
                          for a, b in patch["build"].items()}
        self._data["plan"] = p
        self.save()
        return p

    # ---------- notify（M3；email 明文只进 SecretStore，这里只存 ref） ----------
    def get_notify(self) -> dict:
        return self._data.get("notify") or copy.deepcopy(DEFAULT_CONFIG["notify"])

    def set_notify(self, patch: dict) -> dict:
        n = self.get_notify()
        for k in ("channel", "mode", "notify_lang"):
            if k in patch and patch[k] is not None:
                n[k] = patch[k]
        if isinstance(patch.get("email"), dict):
            em = dict(n.get("email") or {})
            em.update({k: v for k, v in patch["email"].items()
                       if k not in ("password", "password_ref")})
            if "password_ref" in patch["email"]:
                em["password_ref"] = patch["email"]["password_ref"]
            n["email"] = em
        if isinstance(patch.get("dingtalk"), dict):
            d = dict(n.get("dingtalk") or {})
            d.update(patch["dingtalk"])
            n["dingtalk"] = d
        self.save()
        return n

    def pve_host(self, host_id: str):
        for h in self.list_pve_hosts():
            if h.get("id") == host_id:
                return h
        return None

    # ---------- 公开输出（脱敏） ----------
    def public_config(self) -> dict:
        out = {k: copy.deepcopy(v) for k, v in self._data.items() if k not in _SECRET_SECTIONS}
        n = copy.deepcopy(self._data.get("notify") or {})
        email = n.get("email") or {}
        ding = n.get("dingtalk") or {}
        out["notify"] = {
            "channel": n.get("channel", "none"),
            "mode": n.get("mode", "fail_only"),
            "notify_lang": n.get("notify_lang", "zh-CN"),
        }
        return out
