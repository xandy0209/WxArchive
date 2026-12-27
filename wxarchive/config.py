"""配置读写：导出目录、Web 端口。"""
import json
import os
from pathlib import Path

from . import runtime

BASE = runtime.BASE
CONFIG_PATH = runtime.CONFIG_PATH


def default_out_dir():
    return runtime.default_out_dir()


DEFAULTS = {
    "out_dir": "",
    "port": 8765,
    "auto_check_update": True,
}


def _merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    cfg = _merge(DEFAULTS, {})
    if CONFIG_PATH.exists():
        try:
            cfg = _merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    # 旧版配置里的上传字段已废弃：加载时直接丢弃，下次保存即清理
    cfg.pop("upload", None)
    if not (cfg.get("out_dir") or "").strip():
        cfg["out_dir"] = default_out_dir()
    try:
        cfg["port"] = int(cfg.get("port") or 8765)
    except (TypeError, ValueError):
        cfg["port"] = 8765
    v = cfg.get("auto_check_update")
    if isinstance(v, str):
        cfg["auto_check_update"] = v.strip().lower() not in ("0", "false", "off", "no", "")
    else:
        cfg["auto_check_update"] = bool(v) if v is not None else True
    return cfg


def save_config(cfg):
    data = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(str(tmp), str(CONFIG_PATH))
    return cfg
