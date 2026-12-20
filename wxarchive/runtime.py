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
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")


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

if IS_WIN:
    _DEFAULT_WX_ROOT = Path.home() / "Documents" / "xwechat_files"
elif IS_MAC:
    _DEFAULT_WX_ROOT = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
else:
    _DEFAULT_WX_ROOT = Path.home() / "Documents" / "xwechat_files"


def _choose_user_dir():
    env = (os.environ.get("WXARCHIVE_HOME") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if FROZEN:
        if IS_WIN:
            base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            return Path(base) / "WxArchive"
        if IS_MAC:
            return Path.home() / "Library" / "Application Support" / "WxArchive"
        xdg = os.environ.get("XDG_DATA_HOME")
        return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "WxArchive"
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


def _configured_wx_root_for_win():
    """Windows：读取微信 4.x 配置记录（%APPDATA%\\Tencent\\xwechat\\config\\*.ini）中的存储路径。"""
    appdata = (os.environ.get("APPDATA") or "").strip()
    if not appdata:
        return None
    try:
        records = sorted((Path(appdata) / "Tencent" / "xwechat" / "config").glob("*.ini"))
    except OSError:
        return None
    docs = [Path.home() / "Documents", Path.home() / "OneDrive" / "Documents",
            Path.home() / "OneDrive" / "文档"]
    for record in records:
        try:
            raw = record.read_bytes()[:4097]
        except OSError:
            continue
        if len(raw) > 4096:
            continue
        for enc in ("utf-8-sig", "mbcs", "gbk"):
            try:
                value = raw.decode(enc).strip().strip("\x00").strip()
                break
            except (UnicodeError, LookupError):
                value = ""
        if not value:
            continue
        if value.lower().rstrip(":") in ("mydocument", "mydocuments"):
            for d in docs:
                cand = d / "xwechat_files"
                if cand.is_dir():
                    return cand
            continue
        try:
            base = Path(value)
            if not base.is_absolute():
                continue
            cand = base if base.name.lower() == "xwechat_files" else base / "xwechat_files"
            if cand.is_dir():
                return cand
        except (OSError, ValueError):
            continue
    return None


def _discover_wx_root():
    """按平台自动探测微信 4.x 数据根目录（xwechat_files）；找不到时返回默认路径。"""
    env = (os.environ.get("WXARCHIVE_WX_ROOT") or "").strip()
    if env:
        return Path(env).expanduser()
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            custom = str((cfg or {}).get("wx_root") or "").strip()
            if custom and Path(custom).expanduser().is_dir():
                return Path(custom).expanduser()
    except Exception:
        pass
    if IS_WIN:
        cands = []
        configured = _configured_wx_root_for_win()
        if configured is not None:
            cands.append(configured)
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            root = Path(letter + ":/")
            try:
                if root.exists():
                    cands.append(root / "wechat files" / "xwechat_files")
                    cands.append(root / "xwechat_files")
            except OSError:
                pass
        for docs in (Path.home() / "Documents", Path.home() / "OneDrive" / "Documents",
                     Path.home() / "OneDrive" / "文档", Path.home()):
            cands.append(docs / "xwechat_files")
        for c in cands:
            try:
                if c.is_dir():
                    return c
            except OSError:
                continue
        return _DEFAULT_WX_ROOT
    if IS_MAC:
        return _DEFAULT_WX_ROOT
    for cand in (Path.home() / "Documents" / "xwechat_files",
                 Path.home() / ".xwechat_files"):
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue
    return _DEFAULT_WX_ROOT


WX_ROOT = _discover_wx_root()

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
    """与 chatlog_keeper.core._path_resolver.data_dir() 保持一致的密钥数据根目录。"""
    env = (os.environ.get("CHATLOG_KEEPER_DATA_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "chatlog-keeper" / "data"
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / "chatlog-keeper"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "chatlog-keeper"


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
    if IS_WIN:
        # Windows 上优先用 chatlog-keeper 的私密写入（自动收紧 ACL），保证其 read_secret_text 能读取
        try:
            ck = str(CHATLOG_KEEPER_DIR)
            if os.path.isdir(ck) and ck not in sys.path:
                sys.path.insert(0, ck)
            from chatlog_keeper.core._secrets import write_secret_text
            if write_secret_text(path, text):
                return
        except Exception:
            pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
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
    if IS_WIN:
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        for rel in (("Tencent", "xwechat", "net", "kvcomm"),
                    ("Tencent", "xwechat", "net_1", "kvcomm"),
                    ("Tencent", "xwechat", "ilink", "kvcomm"),
                    ("Tencent", "xwechat", "roam", "ilink", "kvcomm"),
                    ("Tencent", "WeChat", "kvcomm")):
            dirs.append(appdata.joinpath(*rel))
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
