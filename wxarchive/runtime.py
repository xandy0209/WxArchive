"""运行时路径与微信账号自动探测（同时兼容源码运行与 PyInstaller 桌面 App）。"""
import datetime
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
PKG_DIR = Path(__file__).resolve().parent


def _res_dir():
    """资源根目录：源码模式=项目根；打包后=Contents/Resources（_MEIPASS 指向的 Frameworks 下有同名软链）。"""
    if FROZEN:
        cands = []
        me = getattr(sys, "_MEIPASS", None)
        if me:
            cands.append(Path(me))
        try:
            cands.append(Path(sys.executable).resolve().parent.parent / "Resources")
        except OSError:
            pass
        for c in cands:
            if (c / "tools").is_dir() or (c / "wxarchive").is_dir():
                return c
        return cands[0]
    return PKG_DIR.parent


RES_DIR = _res_dir()
BASE = RES_DIR
TOOLS_DIR = RES_DIR / "tools"
CHATLOG_KEEPER_DIR = TOOLS_DIR / "chatlog-keeper"
BIN_DIR = TOOLS_DIR / "bin"


def _find_data(*rel_parts):
    for root in (RES_DIR, PKG_DIR):
        p = root.joinpath(*rel_parts)
        if p.exists():
            return p
    return RES_DIR.joinpath(*rel_parts)


WX_EMOJI_DIR = _find_data("wxarchive", "assets", "wxemoji") if FROZEN else (PKG_DIR / "assets" / "wxemoji")
WEBUI_PATH = _find_data("wxarchive", "webui.html") if FROZEN else (PKG_DIR / "webui.html")

_DEFAULT_WX_ROOT = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
WX_ROOT = Path(os.environ.get("WXARCHIVE_WX_ROOT") or _DEFAULT_WX_ROOT).expanduser()


def _choose_user_dir():
    env = (os.environ.get("WXARCHIVE_HOME") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if FROZEN:
        return Path.home() / "Library" / "Application Support" / "WxArchive"
    return BASE


USER_DIR = _choose_user_dir()
try:
    USER_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
CONFIG_PATH = USER_DIR / "wxarchive_config.json"
SESSIONS_JSON = USER_DIR / "sessions.json"
SESSIONS_CSV = USER_DIR / "sessions.csv"
LOG_PATH = USER_DIR / "app.log"

_LEGACY_SECRETS = BASE / "tools" / "chatlog-keeper" / "data" / "secrets"
if FROZEN or os.environ.get("WXARCHIVE_HOME"):
    SECRETS_DIR = USER_DIR / "secrets"
else:
    SECRETS_DIR = _LEGACY_SECRETS

_QUIET = os.environ.get("WXARCHIVE_QUIET") == "1"


def log_line(msg):
    """轻量日志：写入用户目录 app.log（打包后无终端时排障用，>1MB 自动轮转一次）。"""
    if _QUIET:
        return
    try:
        p = LOG_PATH
        if p.exists() and p.stat().st_size > (1 << 20):
            old = p.with_suffix(".log.1")
            try:
                if old.exists():
                    old.unlink()
                os.replace(str(p), str(old))
            except OSError:
                pass
        with p.open("a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def default_out_dir():
    if FROZEN:
        root = Path.home() / "Documents" / "微信记录导出"
    else:
        root = BASE / "exports"
    return str(root / datetime.date.today().isoformat())


def _read_user_config():
    try:
        if CONFIG_PATH.exists():
            d = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def list_accounts():
    if not WX_ROOT.is_dir():
        return []
    out = []
    try:
        for d in WX_ROOT.iterdir():
            if d.is_dir() and not d.name.startswith(".") and (d / "db_storage").is_dir():
                out.append(d)
    except OSError:
        return []
    return sorted(out, key=lambda p: p.name)


def _ck_data_dir():
    env = (os.environ.get("CHATLOG_KEEPER_DATA_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / "Library" / "Application Support" / "chatlog-keeper"


def _key_cache_exists(account):
    p = (_ck_data_dir() / "secrets" / "wechat_accounts" /
         (hashlib.sha256(account.encode("utf-8")).hexdigest() + ".key"))
    return p.is_file()


def choose_account():
    env = (os.environ.get("WXARCHIVE_ACCOUNT") or "").strip()
    if env and (WX_ROOT / env / "db_storage").is_dir():
        return env
    cfg = _read_user_config()
    want = str(cfg.get("account") or "").strip()
    accs = [p.name for p in list_accounts()]
    if want and want in accs:
        return want
    if not accs:
        return ""
    keyed = [a for a in accs if _key_cache_exists(a)]
    if len(keyed) == 1:
        return keyed[0]
    if len(accs) == 1:
        return accs[0]
    return (keyed or accs)[0]


def _derive_self_wxid(account):
    if not account:
        return ""
    m = re.match(r"^(.+)_([0-9a-fA-F]{4})$", account)
    if m:
        return m.group(1)
    return account


ACCOUNT = ""
ACC_DIR = WX_ROOT
SELF_WXID = ""
SELF_NAME = "我"


def refresh():
    """重新探测账号目录（App 启动后微信才登录 / 切换账号时可再次调用）。"""
    global ACCOUNT, ACC_DIR, SELF_WXID
    ACCOUNT = choose_account()
    ACC_DIR = (WX_ROOT / ACCOUNT) if ACCOUNT else WX_ROOT
    SELF_WXID = _derive_self_wxid(ACCOUNT)
    return ACCOUNT


refresh()


def _ensure_private_dir():
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(SECRETS_DIR, 0o700)
    except OSError:
        pass


def _write_private(path, text):
    _ensure_private_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(str(tmp), str(path))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def find_uin(account=None):
    """从本机 kvcomm 缓存文件名 key_<uin>_*.statistic 推导当前账号 UIN。
    该文件名里的 md5(uin)[:4] 与微信账号目录后缀（如 wxid_xxxx_e675）一致。"""
    account = account or ACCOUNT
    p = SECRETS_DIR / "wechat_v2_uin.txt"
    try:
        t = p.read_text(encoding="utf-8").strip()
        if t.isdigit():
            return t
    except Exception:
        pass
    suffix = ""
    m = re.match(r"^(.+)_([0-9a-fA-F]{4})$", account or "")
    if m:
        suffix = m.group(2).lower()
    dirs = [
        WX_ROOT.parent / "app_data" / "net" / "kvcomm",
        _DEFAULT_WX_ROOT.parent / "app_data" / "net" / "kvcomm",
        WX_ROOT / account / "app_data" / "net" / "kvcomm" if account else None,
    ]
    loose = []
    for d in dirs:
        if not d or not d.is_dir():
            continue
        try:
            files = sorted(d.glob("key_*"))
        except OSError:
            continue
        for f in files:
            mm = re.match(r"key_(\d+)_", f.name)
            if not mm:
                continue
            uin = mm.group(1)
            if suffix and hashlib.md5(uin.encode("utf-8")).hexdigest()[:4] == suffix:
                return uin
            loose.append(uin)
    loose = sorted(set(loose))
    if len(loose) == 1 and len(list_accounts()) <= 1:
        return loose[0]
    return ""


def ensure_image_secrets(account=None, self_wxid=None, log=None):
    """补齐 V2 图片/UIN 密钥缓存文件（仅当本机缓存缺失时推导并写入用户密钥目录）。"""
    account = account or ACCOUNT
    wxid = self_wxid or SELF_WXID
    info = {"uin": "", "v2_key": "", "wrote_uin": False, "wrote_v2": False}
    if not account or not wxid:
        return info
    uin = find_uin(account)
    if not uin:
        return info
    info["uin"] = uin
    try:
        up = SECRETS_DIR / "wechat_v2_uin.txt"
        cur = up.read_text(encoding="utf-8").strip() if up.exists() else ""
        if cur != uin:
            _write_private(up, uin)
            info["wrote_uin"] = True
    except OSError as e:
        if log:
            log("写入 UIN 缓存失败: %s" % e)
    key = hashlib.md5((uin + wxid).encode("utf-8")).hexdigest()[:16]
    info["v2_key"] = key
    try:
        kp = SECRETS_DIR / "wechat_v2_image_aes.key"
        cur = kp.read_text(encoding="utf-8").strip().lower() if kp.exists() else ""
        if cur != key:
            _write_private(kp, key)
            info["wrote_v2"] = True
    except OSError as e:
        if log:
            log("写入 V2 图片密钥失败: %s" % e)
    return info
