"""核心导出引擎：只读解密微信 4.x 数据库与媒体，把会话导出为可浏览归档。

被 scan.py / web.py / cli.py 共用。不写微信原库，只读快照。
"""
import os
import gc
import sys
import re
import json
import shutil
import hashlib
import sqlite3
import html as _html
import tempfile
import datetime
import subprocess
import wave
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

from . import runtime  # noqa: E402
from . import mediatools  # noqa: E402

PKG_DIR = Path(__file__).resolve().parent
BASE = runtime.BASE
if str(runtime.CHATLOG_KEEPER_DIR) not in sys.path:
    sys.path.insert(0, str(runtime.CHATLOG_KEEPER_DIR))
from chatlog_keeper import wechat_db as w  # noqa: E402
from chatlog_keeper import wechat_image as wi  # noqa: E402

# chatlog-keeper 默认把 V2 密钥缓存放在包内 data/secrets；打包后包内只读/路径不可写，
# 这里统一指向运行时密钥目录（源码模式 = 原来的 tools/chatlog-keeper/data/secrets）。
wi._V2_KEY_CACHE_PATH_FN = lambda: runtime.SECRETS_DIR / "wechat_v2_image_aes.key"
wi._V2_UIN_CACHE_PATH_FN = lambda: runtime.SECRETS_DIR / "wechat_v2_uin.txt"

ACCOUNT = runtime.ACCOUNT
SELF_WXID = runtime.SELF_WXID
SELF_NAME = "我"
WX_ROOT = runtime.WX_ROOT
ACC_DIR = runtime.ACC_DIR
DB_STORAGE = ACC_DIR / "db_storage"
MSG_DIR = ACC_DIR / "msg"

HEVC_BIN = runtime.BIN_DIR / "hevc2jpg"
WXGF2IMG = runtime.BIN_DIR / "wxgfx2img"
SILK_DEC = runtime.BIN_DIR / "silk_decoder"
V2_KEY = None
V2_XOR = None
EMOJI_KEY = None
WX_EMOJI_DIR = runtime.WX_EMOJI_DIR
WX_EMOJI_TOKEN_RE = re.compile(r"\[([^\[\]\n]{1,8})\]")
_WX_EMOJI_CACHE = None

KIND_BY_TYPE = {
    1: "text", 3: "image", 34: "voice", 42: "card", 43: "video", 47: "emoji",
    48: "location", 49: "appmsg", 50: "voip", 10000: "system",
}
APPMSG_SUB = {6: "file", 5: "link", 19: "forward", 57: "quote",
              33: "miniprogram", 2000: "transfer", 2001: "redpacket"}

# WorkBuddy 预览服务只放行这些扩展名（其余 404），页面内下载资源一律走
# “白名单扩展名 ASCII 硬链接别名 + fetch→Blob 保存”。本地 HTTP 服务下同样可用。
WEB_ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".wav", ".mp3",
                   ".mp4", ".m4a", ".ogg", ".json", ".html", ".htm", ".js", ".css"}


# ---------------------------------------------------------------- 基础工具

def esc(s):
    return _html.escape(str(s), quote=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ts_str(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def norm_fname(name):
    """Normalize WeChat duplicate-download suffixes: "a (1).pdf" / "a(2).pdf" -> "a.pdf"."""
    stem, ext = os.path.splitext((name or "").strip())
    stem = re.sub(r"\s*[\(（]\d+[\)）]$", "", stem)
    return (stem + ext).lower()


def human_size(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else ("%d B" % n)
        n /= 1024.0


def safe_name(name, maxlen=80):
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", name or "").strip("._")
    return (s or "unnamed")[:maxlen]


def conv_dir_name(idx, name):
    return "%s_%s" % (idx, safe_name(name))


def web_alias(sdir, src_path, rel_dir, stem):
    """Create an ASCII, whitelisted-extension hardlink of `src_path` under sdir/rel_dir/stem+ext.
    Returns path relative to sdir (posix)."""
    src_path = Path(src_path)
    ext = src_path.suffix.lower()
    if ext not in WEB_ALLOWED_EXT:
        ext = ".json"
    dest_dir = sdir / rel_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (stem + ext)
    if dest.exists():
        dest.unlink()
    try:
        os.link(src_path, dest)
    except OSError:
        shutil.copy2(src_path, dest)
    return str(dest.relative_to(sdir)).replace(os.sep, "/")


def detect_ext(data):
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"\x89PNG":
        return "png"
    if data[:3] == b"GIF":
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] in (b"wxgf",):
        return "wxgf"
    return "bin"


# ---------------------------------------------------------------- 数据库

def _noop(*a, **k):
    return None


def refresh_runtime():
    """重新探测账号/路径（App 启动后再登录微信或切换账号时调用）。"""
    global ACCOUNT, SELF_WXID, WX_ROOT, ACC_DIR, DB_STORAGE, MSG_DIR
    runtime.refresh()
    ACCOUNT = runtime.ACCOUNT
    SELF_WXID = runtime.SELF_WXID
    WX_ROOT = runtime.WX_ROOT
    ACC_DIR = runtime.ACC_DIR
    DB_STORAGE = ACC_DIR / "db_storage"
    MSG_DIR = ACC_DIR / "msg"
    return ACCOUNT


def key_status():
    """当前账号与数据库密钥缓存状态（供 Web/桌面界面判断是否需要先「获取密钥」）。"""
    refresh_runtime()
    st = {"account": ACCOUNT, "wx_root": str(WX_ROOT),
          "account_dir": bool(ACCOUNT and DB_STORAGE.is_dir()), "key": False, "message": ""}
    if not st["account_dir"]:
        st["message"] = "未检测到电脑版微信数据目录（%s），请确认已安装并登录微信。" % WX_ROOT
        return st
    try:
        st["key"] = bool(w.load_cached_wechat_key_for_account(ACCOUNT))
    except Exception:
        st["key"] = False
    if not st["key"]:
        st["message"] = "未找到微信数据库密钥缓存，请先点击右上角「获取密钥」（需要电脑版微信已登录）。"
    return st


def load_dbs(tmpdir, log=_noop):
    """解密全部 message_*.db 分片 + contact.db + media_0.db 到临时目录。"""
    refresh_runtime()
    if not ACCOUNT or not DB_STORAGE.is_dir():
        raise RuntimeError("未检测到电脑版微信数据目录（%s），请确认已安装并登录微信" % WX_ROOT)
    key = w.load_cached_wechat_key_for_account(ACCOUNT)
    if not key:
        raise RuntimeError("未找到微信数据库密钥缓存，请先获取密钥（点击界面「获取密钥」，或命令行运行 keyrun.py extract-key --source wechat --method active --data-root %s）" % WX_ROOT)
    con_db = Path(tmpdir) / "contact.db"
    media_db = Path(tmpdir) / "media_0.db"
    # 微信 4.x 消息按分片存于 message_0.db / message_1.db / ...（手机迁移会带来更早的历史分片）
    shards = sorted(
        (p for p in (DB_STORAGE / "message").glob("message_*.db")
         if re.fullmatch(r"message_\d+\.db", p.name)),
        key=lambda p: int(re.search(r"(\d+)", p.name).group(1)),
    )
    msg_dbs = []
    for i, sp in enumerate(shards):
        out = Path(tmpdir) / ("message_shard_%d.db" % i)
        if w._decrypt_db_v4(sp, key, out):
            msg_dbs.append(out)
            log("分片: %s -> %s" % (sp.name, out.name))
        else:
            log("警告: 解密 %s 失败，已跳过" % sp.name)
    if not msg_dbs:
        raise RuntimeError("解密消息分片失败")
    if not w._decrypt_db_v4(DB_STORAGE / "contact" / "contact.db", key, con_db):
        raise RuntimeError("解密 contact.db 失败")
    if not w._decrypt_db_v4(DB_STORAGE / "message" / "media_0.db", key, media_db):
        raise RuntimeError("解密 media_0.db 失败")
    return msg_dbs, con_db, media_db


def open_shards(msg_dbs):
    """每个分片打开连接并读取自己的 Name2Id 映射（rowid -> wxid，不能跨分片混用）。"""
    shard_info = []
    try:
        for mdb in msg_dbs:
            con = sqlite3.connect(str(mdb))
            con.text_factory = bytes
            cur = con.cursor()
            name2id = {}
            for rid, uname in cur.execute("select rowid, user_name from Name2Id"):
                name2id[int(rid)] = (uname.decode("utf-8", "replace") if isinstance(uname, bytes) else (uname or ""))
            tabs = set(r[0].decode() if isinstance(r[0], bytes) else r[0]
                       for r in cur.execute("select name from sqlite_master where type='table'"))
            shard_info.append((cur, name2id, tabs))
    except Exception:
        close_shards(shard_info)
        raise
    return shard_info


def close_shards(shard_info):
    """关闭 open_shards 打开的全部分片连接。

    Windows 下临时目录里的解密分片只要还有打开的句柄，退出 TemporaryDirectory
    清理时就会抛 PermissionError [WinError 32]；必须在删临时目录前显式关闭。
    """
    for item in shard_info or ():
        try:
            cur = item[0]
            con = getattr(cur, "connection", None)
            if con is not None:
                con.close()
        except Exception:
            pass


def load_voice_index(media_db):
    """VoiceInfo(chat_name_id, local_id, svr_id, voice_data[SILK_V3]) -> lookup by (cid, local_id) / (cid, svr_id)."""
    con = sqlite3.connect(str(media_db))
    try:
        names = {int(i): (u or "") for i, u in con.execute("select rowid, user_name from Name2Id")}
        idx = {}
        for cn, li, sv, blob in con.execute(
                "select chat_name_id, local_id, svr_id, voice_data from VoiceInfo"):
            uname = names.get(int(cn))
            if not uname or not blob:
                continue
            idx[("l", uname, int(li))] = blob
            idx[("s", uname, str(sv or ""))] = blob
        return idx
    finally:
        con.close()


def load_video_index(root=None):
    """msg/video/<YYYY-MM>/<md5>.mp4（原件）+ <md5>_thumb.jpg（消息缩略图）+ <md5>.jpg（较大预览图）
    -> {md5: {"mp4": Path, "thumb": Path, "preview": Path}}。

    视频消息 XML 里没有这个 md5 文件名；它藏在消息行的 packed_info_data（protobuf）里，
    是 local path hash，与 XML 的 md5/newmd5 不同。归属键 = packed_info_data 里的 32 位 hex。
    """
    root = Path(root or (MSG_DIR / "video"))
    idx = {}
    if not root.is_dir():
        return idx
    for dirpath, _dirnames, filenames in os.walk(str(root)):
        for name in filenames:
            low = name.lower()
            entry = None
            kind = None
            if low.endswith(".mp4") and re.fullmatch(r"[0-9a-f]{32}\.mp4", low):
                kind, entry = "mp4", low[:-4]
            elif low.endswith("_thumb.jpg") and re.fullmatch(r"[0-9a-f]{32}_thumb\.jpg", low):
                kind, entry = "thumb", low[:-10]
            elif low.endswith(".jpg") and re.fullmatch(r"[0-9a-f]{32}\.jpg", low):
                kind, entry = "preview", low[:-4]
            elif low.endswith(".png") and re.fullmatch(r"[0-9a-f]{32}\.png", low):
                kind, entry = "preview", low[:-4]
            if kind is None:
                continue
            p = Path(dirpath) / name
            slot = idx.setdefault(entry, {})
            # 同 hash 多份（极少见）时优先保留真实 mp4 / 较大预览图
            old = slot.get(kind)
            if old is None or (kind == "preview" and old.stat().st_size < p.stat().st_size):
                slot[kind] = p
    return idx


def parse_video_meta(raw):
    """<videomsg length="文件字节数" playlength="秒" md5/newmd5/originsourcemd5 ...>。"""
    meta = {"length": 0, "play": 0, "md5s": []}
    if not raw:
        return meta
    m = re.search(r"<videomsg\b([^>]*)>", raw)
    attrs = m.group(1) if m else raw
    ml = re.search(r'\blength="(\d+)"', attrs)
    if ml:
        meta["length"] = int(ml.group(1))
    mp = re.search(r'\bplaylength="(\d+)"', attrs)
    if mp:
        meta["play"] = int(mp.group(1))
    for a in re.findall(r'\b(?:md5|newmd5|originsourcemd5|rawmd5)="([0-9a-fA-F]{32})"', attrs):
        meta["md5s"].append(a.lower())
    return meta


def video_hash_from_packed(packed, video_idx):
    """从 packed_info_data（bytes）里取第一个 32 位 hex；优先取能在本地 video 索引命中的。"""
    if not packed:
        return ""
    try:
        pb = bytes(packed) if isinstance(packed, (bytes, bytearray, memoryview)) else str(packed).encode("latin1", "ignore")
    except Exception:
        return ""
    cands = [x.decode("ascii") for x in re.findall(rb"[0-9a-f]{32}", pb)]
    for cand in cands:
        if cand in video_idx:
            return cand
    return cands[0] if cands else ""


def emoji_key():
    """表情文件密钥：md5(f"{uin}{wxid}EMOTICON") 的 16 字节摘要（AES-128-CBC，key=IV）。
    uin 取运行时密钥目录的 wechat_v2_uin.txt（与 V2 图片同源），缺失时从本机 kvcomm 缓存推导。"""
    global EMOJI_KEY
    if EMOJI_KEY is not None:
        return EMOJI_KEY
    uin = None
    try:
        runtime.ensure_image_secrets(account=ACCOUNT, self_wxid=SELF_WXID)
        p = wi._V2_UIN_CACHE_PATH_FN()
        if p.exists():
            t = p.read_text(encoding="utf-8").strip()
            if t.isdigit():
                uin = t
    except Exception:
        uin = None
    if not uin:
        uin = runtime.find_uin(ACCOUNT)
    if not uin:
        raise RuntimeError("未找到微信 UIN（wechat_v2_uin.txt），无法解密自定义表情")
    EMOJI_KEY = hashlib.md5(("%s%sEMOTICON" % (uin, SELF_WXID)).encode()).digest()
    return EMOJI_KEY


def load_emoji_index():
    """md5 -> 加密表情缓存文件（cache/<YYYY-MM>/Emoticon/<xx>/<md5> 优先，business/emoticon/Persist/<xx>/<md5> 兜底）。"""
    idx = {}
    def scan(root, pattern, prio):
        if not root.is_dir():
            return
        for p in sorted(root.glob(pattern)):
            if not p.is_file():
                continue
            h = p.name.lower()
            if not re.fullmatch(r"[0-9a-f]{32}", h):
                continue
            cur = idx.get(h)
            if cur is None or cur[0] < prio:
                idx[h] = (prio, p)
    cache_root = ACC_DIR / "cache"
    if cache_root.is_dir():
        for i, mdir in enumerate(sorted(cache_root.glob("*/Emoticon"))):
            scan(mdir, "*/*", 100 + i)
    scan(ACC_DIR / "business" / "emoticon" / "Persist", "*/*", 1)
    return {k: v[1] for k, v in idx.items()}


def load_wx_emoji_index():
    """微信内置小黄脸表情（文本消息里的 [微笑]/[抱拳]/[OK] 等标记）。
    返回 (exact, lower)：name -> wxarchive/assets/wxemoji/<name>.png。"""
    global _WX_EMOJI_CACHE
    if _WX_EMOJI_CACHE is not None:
        return _WX_EMOJI_CACHE
    exact = {}
    if WX_EMOJI_DIR.is_dir():
        for p in sorted(WX_EMOJI_DIR.glob("*.png")):
            exact[p.stem] = p
    lower = {}
    for n, p in exact.items():
        lower.setdefault(n.lower(), p)
    _WX_EMOJI_CACHE = (exact, lower)
    return _WX_EMOJI_CACHE


def decrypt_emoji(path):
    """AES-128-CBC(key=IV=md5(f"{uin}{wxid}EMOTICON")) + PKCS7 解密表情缓存文件。"""
    try:
        from Crypto.Cipher import AES
        from Crypto.Util import Padding
        data = Path(path).read_bytes()
        k = emoji_key()
        dec = AES.new(k, AES.MODE_CBC, k).decrypt(data)
        try:
            dec = Padding.unpad(dec, 16)
        except Exception:
            pass
        return dec
    except Exception:
        return None


def convert_emoji(data, tmpdir):
    """解密后的表情字节 -> (ext, bytes, note)。
    GIF/PNG/JPEG/WEBP 原样；wxgf（微信 HEVC 容器）由 HEVC 解码工具（macOS VideoToolbox / Windows ffmpeg）转 JPEG（单帧）或动画 GIF（多帧）。"""
    if not data:
        return None, None, "空内容"
    if data[:3] == b"GIF":
        return "gif", data, ""
    if data[:4] == b"\x89PNG":
        return "png", data, ""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", data, ""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", data, ""
    if data[:4] == b"wxgf":
        if WXGF2IMG.exists():
            inp = Path(tmpdir) / "emo_in.wxgf"
            outp = Path(tmpdir) / "emo_out.bin"
            inp.write_bytes(data)
            if outp.exists():
                outp.unlink()
            try:
                r = subprocess.run([str(WXGF2IMG), str(inp), str(outp)],
                                   capture_output=True, timeout=90)
            except Exception as e:
                return None, None, "wxgf 转换异常: %s" % e
            if r.returncode != 0 or not outp.exists() or outp.stat().st_size < 100:
                err = (r.stderr or b"").decode("utf-8", "replace").strip()[:120]
                return None, None, "wxgf 转换失败(rc=%s %s)" % (r.returncode, err)
            out = outp.read_bytes()
            if out[:3] == b"GIF":
                return "gif", out, ""
            if out[:3] == b"\xff\xd8\xff":
                return "jpg", out, ""
            if out[:4] == b"\x89PNG":
                return "png", out, ""
            return None, None, "wxgf 输出格式未知"
        # Windows / 无预编译工具：Python 解析 + ffmpeg 解码（mediatools）
        return mediatools.wxgf_to_emoji(data)
    return None, None, "未知表情格式: %s" % data[:8].hex()


def build_contacts(con_db):
    global SELF_NAME
    con = sqlite3.connect(str(con_db))
    try:
        out = {}
        for username, nick, remark, alias in con.execute(
                "select username, nick_name, remark, alias from contact"):
            out[username] = {
                "nick": nick or "", "remark": remark or "", "alias": alias or "",
            }
    finally:
        con.close()
    me = out.get(SELF_WXID) or {}
    me_name = (me.get("remark") or me.get("nick") or "").strip()
    SELF_NAME = ("我（%s）" % me_name) if me_name else "我"
    return out


def display_name(wxid, contacts):
    if not wxid:
        return "未知"
    if wxid == SELF_WXID:
        return SELF_NAME
    c = contacts.get(wxid)
    if c:
        return c["remark"] or c["nick"] or wxid
    return wxid


def init_image_keys(log=_noop):
    global V2_KEY, V2_XOR
    runtime.ensure_image_secrets(account=ACCOUNT, self_wxid=SELF_WXID, log=log)
    V2_KEY = wi.load_cached_v2_key()
    V2_XOR = wi.derive_v2_xor_key(ACC_DIR / "msg" / "attach")
    if V2_KEY is None:
        log("警告: 未找到 V2 图片 AES 密钥（%s）" % wi._V2_KEY_CACHE_PATH_FN())
    if V2_XOR is None:
        log("警告: 未找到 V2 XOR 密钥（%s）" % wi._V2_UIN_CACHE_PATH_FN())


def decrypt_dat_bytes(path, tmpdir):
    """Decrypt one WeChat .dat (legacy XOR / V1 / V2 + wxgf HEVC→JPEG).
    Returns (ext, bytes, variant, derived_label)."""
    data = path.read_bytes()
    variant = wi._detect_encrypt_variant(data[:16])
    out = None
    if variant == "v2":
        if V2_KEY is None:
            return None, None, variant, None
        out = wi._decrypt_v1v2(data, V2_KEY, V2_XOR if V2_XOR is not None else 0x88)
    elif variant == "v1":
        out = wi._decrypt_v1v2(data, wi._V1_FIXED_AES_KEY, 0x88)
    elif variant == "legacy_xor":
        k = wi._derive_v1_key(data[:16])
        if k is not None:
            out = wi._xor_decrypt(data, k)
    if not out:
        return None, None, variant, None
    ext = detect_ext(out)
    if ext == "wxgf":
        jpg = None
        if HEVC_BIN.exists():
            inp = Path(tmpdir) / "conv_in.wxgf"
            outp = Path(tmpdir) / "conv_out.jpg"
            inp.write_bytes(out)
            if outp.exists():
                outp.unlink()
            try:
                r = subprocess.run([str(HEVC_BIN), str(inp), str(outp)],
                                   capture_output=True, timeout=90)
            except Exception:
                r = None
            if r is not None and r.returncode == 0 and outp.exists() and outp.stat().st_size > 1000:
                jpg = outp.read_bytes()
        if jpg is None:
            jpg = mediatools.wxgf_to_jpeg(out)
        if jpg:
            return "jpg", jpg, variant, "decrypt_%s+wxgf2jpeg" % variant
        return None, None, variant, None
    return ext, out, variant, "decrypt_%s" % variant


# ---------------------------------------------------------------- 消息解析

def parse_appmsg_title(xml_str):
    m = re.search(r"<appmsg[^>]*>.*?<title>(.*?)</title>", xml_str, re.S)
    return m.group(1) if m else ""


def summarize_refer_content(rtype_str, content):
    """Human summary of the quoted (refermsg) message content."""
    c = (content or "").strip()
    rt = int(rtype_str) if (rtype_str or "").isdigit() else 0
    if rt == 1:
        return re.sub(r"\s+", " ", c).strip()[:200]
    if rt == 3:
        return "[图片]"
    if rt == 34:
        m = re.search(r'voicelength="(\d+)"', c)
        if m:
            return "[语音 %ds]" % max(1, int(m.group(1)) // 1000)
        return "[语音]"
    if rt == 43:
        return "[视频]"
    if rt == 47:
        return "[表情]"
    if rt == 48:
        return "[位置]"
    if rt == 42:
        return "[名片]"
    if rt == 49:
        mm = re.search(r"<type>(\d+)</type>", c)
        sub2 = int(mm.group(1)) if mm else 0
        mt = re.search(r"<title>(.*?)</title>", c, re.S)
        t2 = _html.unescape(mt.group(1)).strip() if mt else ""
        label = {6: "文件", 5: "链接", 19: "合并转发", 57: "引用", 2000: "转账",
                 2001: "红包"}.get(sub2, "卡片")
        return "[%s%s]" % (label, (" " + t2[:60]) if t2 else "")
    if rt == 10000:
        return re.sub(r"\s+", " ", c).strip()[:120]
    if c and not c.lstrip().startswith("<"):
        return re.sub(r"\s+", " ", c).strip()[:160]
    return "[消息]"


def parse_quote(raw, body):
    """Parse an appmsg quote reply (refermsg). Returns dict or None.

    Quote replies may carry <refermsg> with appmsg <type> 57 (usual) or 1.
    """
    src = body or raw or ""
    i = src.find("<msg")
    if i < 0:
        return None
    src = src[i:]
    root = None
    try:
        root = ET.fromstring(src)
    except Exception:
        root = None
    if root is None:
        return None
    appmsg = root.find("appmsg")
    if appmsg is None:
        return None
    refer = appmsg.find("refermsg")
    if refer is None:
        return None

    def gt(tag):
        n = refer.find(tag)
        return (n.text or "").strip() if n is not None and n.text else ""

    rtype = gt("type")
    sender = gt("displayname") or gt("chatusr")
    content = gt("content")
    title = (appmsg.findtext("title") or "").strip()
    ct = gt("createtime")
    q = {
        "type": int(rtype) if rtype.isdigit() else 0,
        "wxid": gt("chatusr") or gt("fromusr"),
        "sender": sender,
        "summary": summarize_refer_content(rtype, content),
        "text": title,
        "svrid": gt("svrid"),
        "ts": int(ct) if ct.isdigit() else None,
    }
    if q["type"] == 3:
        mm = re.search(r'md5="([0-9a-fA-F]{32})"', content)
        if mm:
            q["img_md5"] = mm.group(1).lower()
    return q


FWD_DTYPES = {1: "text", 2: "image", 3: "voice", 4: "video", 5: "link",
              6: "location", 8: "file", 17: "forward", 19: "forward"}


def _fwd_item_text(kind, title, desc):
    """合并转发内层单条消息的展示文本。"""
    d = (desc or "").strip()
    t = (title or "").strip()
    if kind == "text":
        return d or "[消息]"
    if kind == "image":
        return d or "[图片]"
    if kind == "voice":
        return d or "[语音]"
    if kind == "video":
        return d or "[视频]"
    if kind == "link":
        if t and d:
            return "[链接] %s — %s" % (t, d)
        return "[链接] %s" % (t or d or "")
    if kind == "file":
        return "[文件] %s" % (t or d or "")
    if kind == "forward":
        return "[合并转发] %s" % (t or d or "")
    if kind == "location":
        return d or "[位置]"
    return d or ("[%s]" % (t or kind))


def parse_forward(raw, body=None):
    """解析 appmsg type=19（合并转发）的 recorditem。

    recorditem 是 CDATA 包裹的 <recordinfo> XML：
      <datalist count=N><dataitem datatype=K>
        datatype: 1文本 2图片 3语音 4视频 5链接 6位置 8文件 17/19合并转发
        <datadesc> 内容/摘要，<datatitle> 链接/文件标题，
        <sourcename> 发送人，<sourcetime> 时间
    返回 {"title","count","items":[{"datatype","kind","sender","time","title","desc","text"}]} 或 None。
    """
    src = body or raw or ""
    title = ""
    mt = re.search(r"<appmsg[^>]*>.*?<title>(.*?)</title>", src, re.S)
    if mt:
        title = _html.unescape(mt.group(1)).strip()
    ri = (re.search(r"<recorditem>\s*<!\[CDATA\[(.*?)\]\]>\s*</recorditem>", src, re.S)
          or re.search(r"<recorditem>(.*?)</recorditem>", src, re.S))
    if not ri:
        return None
    rec = ri.group(1).strip()
    if not rec.startswith("<"):
        rec = _html.unescape(rec)
    rec = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", rec)
    items = []
    root = None
    try:
        root = ET.fromstring(rec)
    except Exception:
        root = None
    if root is not None:
        t2 = (root.findtext("title") or "").strip()
        if t2:
            title = t2
        if not title:
            title = (root.findtext("info") or "").strip()[:60]
        dl = root.find("datalist")
        if dl is not None:
            for it in list(dl):
                try:
                    dt = int(it.get("datatype") or 0)
                except Exception:
                    dt = 0
                kind = FWD_DTYPES.get(dt, "other")

                def tx(tag, _it=it):
                    n = _it.find(tag)
                    return (n.text or "").strip() if n is not None and n.text else ""

                desc = tx("datadesc")
                ttl = tx("datatitle")
                item = {
                    "datatype": dt, "kind": kind,
                    "sender": tx("sourcename"),
                    "time": tx("sourcetime") or tx("srcMsgCreateTime"),
                    "title": ttl, "desc": desc,
                }
                # 内层图片的缓存匹配信息：datasize/thumbsize/fullmd5/thumbfullmd5
                ts = tx("thumbsize")
                if not ts:
                    g = it.find("group")
                    if g is not None:
                        ts = (g.findtext("thumbfilesize") or "").strip()
                try:
                    item["size"] = int(tx("datasize") or 0)
                except Exception:
                    item["size"] = 0
                try:
                    item["tsize"] = int(ts or 0)
                except Exception:
                    item["tsize"] = 0
                item["md5"] = tx("fullmd5").lower()
                item["tmd5"] = tx("thumbfullmd5").lower()
                item["text"] = _fwd_item_text(kind, ttl, desc)
                items.append(item)
    else:
        # 兜底：正则拆 <dataitem>
        for m in re.finditer(r"<dataitem\b([^>]*)>(.*?)</dataitem>", rec, re.S):
            attrs, inner = m.group(1), m.group(2)
            mdt = re.search(r'datatype="(\d+)"', attrs)
            dt = int(mdt.group(1)) if mdt else 0
            kind = FWD_DTYPES.get(dt, "other")

            def gx(tag, _in=inner):
                mm = re.search(r"<%s>(.*?)</%s>" % (tag, tag), _in, re.S)
                return _html.unescape(mm.group(1)).strip() if mm else ""

            desc, ttl = gx("datadesc"), gx("datatitle")
            try:
                isz = int(gx("datasize") or 0)
            except Exception:
                isz = 0
            try:
                itsz = int(gx("thumbsize") or gx("thumbfilesize") or 0)
            except Exception:
                itsz = 0
            item = {"datatype": dt, "kind": kind, "sender": gx("sourcename"),
                    "time": gx("sourcetime") or gx("srcMsgCreateTime"),
                    "title": ttl, "desc": desc,
                    "size": isz, "tsize": itsz,
                    "md5": gx("fullmd5").lower(), "tmd5": gx("thumbfullmd5").lower(),
                    "text": _fwd_item_text(kind, ttl, desc)}
            items.append(item)
    if not items:
        # 没有 datalist 时退回外层 <des> 逐行摘要
        md = re.search(r"<des>(.*?)</des>", src, re.S)
        if md:
            for ln in _html.unescape(md.group(1)).split("\n"):
                ln = ln.strip()
                if not ln:
                    continue
                who, _, txt = ln.partition(": ")
                items.append({"datatype": 0, "kind": "text",
                              "sender": who if txt else "", "time": "",
                              "title": "", "desc": txt or ln,
                              "text": txt or ln})
    if not items:
        return None
    return {"title": title or "聊天记录", "count": len(items), "items": items}


LINK_URL_RE = re.compile(r"^https?://", re.I)


def parse_link(body=None):
    """解析 appmsg type=5（链接/分享卡片）。

    XML 字段：<title> 标题、<des> 摘要（可空）、<url> 链接、<sourcedisplayname> 来源名、
    <sourceusername> 来源号、<md5>/<cdnthumbmd5> 缩略图 md5。
    返回 {"title","desc","url","source","source_username","thumb_md5"} 或 None。
    """
    src = body or ""
    if not re.search(r"<type>\s*5\s*</type>", src):
        return None

    def gt(tag, _s=src):
        for mm in re.finditer(r"<%s(?:\s[^>]*)?>(.*?)</%s>" % (tag, tag), _s, re.S):
            v = (mm.group(1) or "").strip()
            if v.startswith("<![CDATA[") and v.endswith("]]>"):
                v = v[9:-3].strip()
            if v:
                return _html.unescape(v).strip()
        return ""

    title = gt("title")
    desc = gt("des")
    url = gt("url")
    source = gt("sourcedisplayname")
    su = gt("sourceusername")
    tmd5 = (gt("md5") or gt("cdnthumbmd5")).strip().lower()
    if not (title or desc or url):
        return None
    if not title:
        title = url or desc[:60]
    return {"title": title, "desc": desc, "url": url, "source": source,
            "source_username": su, "thumb_md5": tmd5}


def parse_miniprogram(body=None):
    """解析 appmsg type=33（微信小程序分享卡片）。

    XML 字段：<title> 卡片标题、<sourcedisplayname> 小程序名称、
    <weappinfo> 内 username/appid/version/pagepath/weappiconurl/weapppagethumbrawurl/shareId、
    <appattach> 内 cdnthumbmd5/cdnthumblength/cdnthumbwidth/cdnthumbheight、<md5>、<url>。
    注：分享卡片的 <url> 通常为 mp.weixin.qq.com/mp/waerrpage 占位链接（已失效），
    页面不提供跳转，仅保留可溯源元数据。返回 dict 或 None。
    """
    src = body or ""
    if not re.search(r"<type>\s*33\s*</type>", src):
        return None
    am = re.search(r"<appmsg[\s>].*?</appmsg>", src, re.S)
    seg = am.group(0) if am else src

    def gt(tag, _s=seg):
        for mm in re.finditer(r"<%s(?:\s[^>]*)?>(.*?)</%s>" % (tag, tag), _s, re.S):
            v = (mm.group(1) or "").strip()
            if v.startswith("<![CDATA[") and v.endswith("]]>"):
                v = v[9:-3].strip()
            if v:
                return _html.unescape(v).strip()
        return ""

    wi_m = re.search(r"<weappinfo[\s>].*?</weappinfo>", seg, re.S)
    wseg = wi_m.group(0) if wi_m else seg
    title = gt("title")
    source = gt("sourcedisplayname")
    wx_username = gt("username", wseg)
    appid = gt("appid", wseg)
    url = gt("url")
    if not appid and url:
        mu = re.search(r"[?&#]appid=([A-Za-z0-9_]+)", url)
        if mu:
            appid = mu.group(1)
    if "waerrpage" in url:
        url = ""
    pagepath = gt("pagepath", wseg) or gt("publisherId", seg)
    if not pagepath:
        pp = gt("publisherId", seg)
        if pp and appid and pp.startswith("wxapp_" + appid):
            pagepath = pp[len("wxapp_" + appid):]
    if not source and wx_username:
        source = wx_username[:-4] if wx_username.endswith("@app") else wx_username
    if not title:
        title = gt("des") or "小程序"
    try:
        tw = int(gt("cdnthumbwidth") or 0)
    except Exception:
        tw = 0
    try:
        th = int(gt("cdnthumbheight") or 0)
    except Exception:
        th = 0
    # pagepath 形如 "pages/xxx/xxx?k=v&..."：路径与 query 分开，
    # 1) 从 query 中找可用的 H5 网页链接（如全景 url=、问卷星 checkLink=）用于浏览器打开；
    # 2) 用 appid + path + query 拼微信官方明文 URL Scheme（weixin://dl/business/?...）拉起小程序。
    path_part, _, query_part = (pagepath or "").partition("?")
    web_url = ""
    if query_part:
        try:
            for pk, pv in urllib.parse.parse_qsl(query_part, keep_blank_values=True):
                if not re.match(r"^https?://", pv, re.I):
                    continue
                if pk.lower() in ("cover", "coverurl", "image", "img", "thumb", "icon",
                                  "pic", "avatar", "weappiconurl"):
                    continue
                if re.search(r"\.(?:jpe?g|png|gif|webp|bmp|svg)(?:$|[?#])",
                             pv.split("?", 1)[0], re.I):
                    continue
                web_url = pv
                break
        except Exception:
            web_url = ""
    scheme = ""
    if appid and path_part:
        enc_path = urllib.parse.quote(path_part.lstrip("/"), safe="/")
        scheme = "weixin://dl/business/?appid=%s&path=%s" % (
            urllib.parse.quote(appid, safe=""), enc_path)
        if query_part:
            scheme += "&query=" + urllib.parse.quote(query_part, safe="")
        scheme += "&env_version=release"
    mp = {
        "title": title,
        "source": source,
        "username": wx_username,
        "appid": appid,
        "version": gt("version", wseg),
        "pagepath": pagepath,
        "icon_url": gt("weappiconurl", wseg),
        "cover_url": gt("weapppagethumbrawurl", wseg),
        "thumb_md5": (gt("md5") or gt("cdnthumbmd5")).lower(),
        "thumb_width": tw,
        "thumb_height": th,
        "share_id": gt("shareId", wseg),
        "url": url,
        "web_url": web_url,
        "scheme": scheme,
    }
    return {k: v for k, v in mp.items() if v not in ("", 0, None)}


MP_GLYPH_SVG = (
    '<svg class="mp-glyph" viewBox="0 0 32 32" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<path d="M16 16c-2.3-3.5-4.8-5.2-7.5-5.2A5.4 5.4 0 0 0 3.1 16a5.4 5.4 0 0 0 5.4 5.2'
    'c2.7 0 5.2-1.7 7.5-5.2zm0 0c2.3 3.5 4.8 5.2 7.5 5.2a5.4 5.4 0 0 0 5.4-5.2 5.4 5.4 0 0 0'
    '-5.4-5.2c-2.7 0-5.2 1.7-7.5 5.2z" fill="none" stroke="#07c160" stroke-width="2.4" '
    'stroke-linejoin="round"/></svg>'
)


def render_miniprogram_bubble(mp):
    """小程序分享卡渲染：标题 + 示意封面（卡片封面图仅存于微信客户端）+ 底部来源与「小程序」标记。
    整张卡片可点击：优先用 pagepath 中内嵌的 H5 网页链接（新标签页打开），
    否则用 appid + pagepath 拼出的微信明文 URL Scheme（weixin://dl/business/?...）拉起小程序。"""
    title = mp.get("title") or "小程序"
    source = mp.get("source") or ""
    meta = []
    if mp.get("appid"):
        meta.append("appid " + mp["appid"])
    if mp.get("version"):
        meta.append("版本 " + str(mp["version"]))
    tip = "小程序" + ((" · " + source) if source else "")
    if meta:
        tip += " · " + " · ".join(meta)
    web_url = mp.get("web_url") or ""
    safe_web = web_url if re.match(r"^https?://", web_url, re.I) else ""
    scheme = mp.get("scheme") or ""
    safe_scheme = scheme if scheme.startswith("weixin://") else ""
    if safe_web:
        target = safe_web
        act = "网页打开 ↗"
        tip += " · 点击在新标签页打开对应网页（需联网）"
    elif safe_scheme:
        target = safe_scheme
        act = "微信打开 ↗"
        tip += " · 点击调用微信打开小程序"
    else:
        target = ""
        act = "需在微信打开"
        tip += "（无可用跳转链接）"
    cover = '<div class="mp-cover"><span class="mp-tile">%s</span></div>' % MP_GLYPH_SVG
    foot = ('<div class="mp-foot"><span class="mp-ico">%s</span>'
            '<span class="mp-src">%s</span><span class="mp-kind">小程序</span>'
            '<span class="mp-open">%s</span></div>'
            % (MP_GLYPH_SVG, esc(source or "小程序"), act))
    inner = ('<div class="mp-title">%s</div>%s%s' % (esc(title), cover, foot))
    if target:
        tgt = ' target="_blank" rel="noopener noreferrer"' if safe_web else ""
        return ('<a class="bubble mp" href="%s"%s title="%s">%s</a>'
                % (esc(target), tgt, esc(tip), inner))
    return '<div class="bubble mp" title="%s">%s</div>' % (esc(tip), inner)


FINDER_GLYPH_SVG = (
    '<svg class="fx-glyph" viewBox="0 0 32 32" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<circle cx="16" cy="16" r="13" fill="none" stroke="#fa9d3b" stroke-width="2.2"/>'
    '<path d="M13.2 10.6 22 16 13.2 21.4Z" fill="#fa9d3b"/></svg>'
)


def finder_duration_text(value):
    """视频号动态时长（秒）→ 'm:ss' / 'h:mm:ss'。"""
    try:
        sec = int(float(value))
    except Exception:
        return ""
    if sec <= 0:
        return ""
    if sec >= 3600:
        return "%d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)
    return "%d:%02d" % (sec // 60, sec % 60)


def finder_usable_url(url):
    """视频号卡片可用于「打开」的链接：仅接受 http(s)，排除「版本过低请升级」占位链接。

    51 视频号的媒体直链在 <finderFeed><mediaList><media><url>（host 为 wxapp.tc.qq.com /
    finder.video.qq.com 等 CDN）；外层 <appmsg><url> 绝大多数是 support.weixin.qq.com 占位页。
    """
    u = (url or "").strip()
    if not re.match(r"^https?://", u, re.I):
        return ""
    m = re.match(r"^https?://([^/:?#]+)", u, re.I)
    host = (m.group(1) if m else "").lower()
    if host == "support.weixin.qq.com":
        return ""
    return u


def parse_finder(body=None):
    """解析视频号类 appmsg：51 视频号动态（finderFeed）/ 63 视频号直播（finderLive）/
    50 视频号名片（findernamecard）/ 35 旧视频号卡片（title/des）。

    微信卡片里的 <title> 多为「当前版本不支持展示该内容…」占位提示，真实信息在
    <finderFeed> 等节点里：nickname 作者、desc 文案、bizNickname 认证主体、
    mediaList 首项含封面 URL 与 videoPlayDuration。返回仅含非空字段的 dict 或 None。
    url：可用于「打开」的 CDN 直链（仅 51 视频/35 旧卡片可能有；图集/直播/名片/占位链接为空），
    微信只在消息 XML 里保留下发时的签名直链，token 约 1~2 天过期，过期后 CDN 返回 400。
    """
    src = body or ""
    mm = re.search(r"<appmsg.*?<type>(\d+)</type>", src, re.S)
    if not mm:
        return None
    sub = int(mm.group(1))
    if sub not in (51, 63, 50, 35):
        return None

    def gt(tag, seg):
        for m in re.finditer(r"<%s(?:\s[^>]*)?>(.*?)</%s>" % (tag, tag), seg or "", re.S):
            v = (m.group(1) or "").strip()
            if v.startswith("<![CDATA[") and v.endswith("]]>"):
                v = v[9:-3].strip()
            if v:
                return _html.unescape(v).strip()
        return ""

    def seg_of(tag):
        m = re.search(r"<%s[\s>].*?</%s>" % (tag, tag), src, re.S)
        return m.group(0) if m else ""

    fx = {}
    if sub == 51:
        f = seg_of("finderFeed")
        fx = {"kind": "feed", "author": gt("nickname", f), "desc": gt("desc", f),
              "username": gt("username", f), "biz": gt("bizNickname", f),
              "object_id": gt("objectId", f), "feed_type": gt("feedType", f)}
        me = re.search(r"<media[\s>].*?</media>", f, re.S)
        if me:
            ms = me.group(0)
            fx["media_type"] = gt("mediaType", ms)
            fx["duration"] = gt("videoPlayDuration", ms)
            if not fx["desc"]:
                fx["desc"] = gt("title", ms)
            fx["url"] = finder_usable_url(gt("url", ms))
        if not fx.get("url"):
            # 少数 51 消息外层 <appmsg><url> 直接就是 CDN 直链（其余是升级提示占位页）
            fx["url"] = finder_usable_url(gt("url", seg_of("appmsg")))
    elif sub == 63:
        f = seg_of("finderLive")
        # 直播外层偶尔出现的 CDN 链接是封面图（20304 stodownload），不是可回放的直播流，不入 url
        fx = {"kind": "live", "author": gt("nickname", f), "desc": gt("desc", f),
              "username": gt("finderUsername", f), "biz": gt("bizNickname", f),
              "object_id": gt("finderLiveID", f), "live_status": gt("liveStatus", f)}
    elif sub == 50:
        f = seg_of("findernamecard")
        fx = {"kind": "card", "author": gt("nickname", f),
              "auth_job": gt("auth_job", f), "username": gt("username", f)}
    else:  # 35
        am = seg_of("appmsg")
        fx = {"kind": "video", "desc": gt("title", am) or gt("des", am),
              "url": finder_usable_url(gt("url", am))}
    fx = {k: v for k, v in fx.items() if v not in ("", None)}
    if not (fx.get("author") or fx.get("desc") or fx.get("auth_job")):
        return None
    return fx


def finder_display(fx):
    """视频号类消息的纯文本摘要（用于搜索定位 / messages.json 的 text 字段）。"""
    kind = fx.get("kind") or "feed"
    author = fx.get("author") or ""
    desc = fx.get("desc") or ""
    if kind == "card":
        extra = fx.get("auth_job") or ""
        if author and extra:
            return "[视频号名片 %s: %s]" % (author, extra)
        return "[视频号名片 %s]" % (author or extra or "")
    head = "视频号直播" if kind == "live" else "视频号"
    if author and desc:
        return "[%s %s: %s]" % (head, author, desc)
    if desc:
        return "[%s: %s]" % (head, desc)
    if author:
        return "[%s %s]" % (head, author)
    return "[%s]" % head


def render_finder_bubble(fx, rich=None):
    """视频号卡片：本地缓存封面（如有）+ 文案 + 底部「视频号 · 作者」栏 + 打开入口。

    rich：文本渲染函数（export_one 内的 render_rich_text，负责表情与换行）。
    微信不把视频号视频/图集保存到本地，只有消息 XML 下发的 CDN 直链（fx["url"]，
    token 约 1~2 天过期）能打开：有直链时整张卡片是 <a target="_blank">，点击先由
    chat.html 脚本 HEAD 探测直链，仍有效则新标签播放，已过期（400）则提示回微信查看原消息；
    无直链（图集无首图 / 直播 / 名片 / 占位链接）渲染为不可跳转的卡片，点击给出同样提示。
    """
    if rich is None:
        rich = lambda s: esc(s or "").replace("\n", "<br>")
    kind = fx.get("kind") or "feed"
    author = fx.get("author") or ""
    desc = fx.get("desc") or ""
    biz = fx.get("biz") or ""
    if kind == "card":
        desc = desc or fx.get("auth_job") or ""
        badge, overlay = "视频号名片", ""
    elif kind == "live":
        badge, overlay = "视频号直播", "直播"
    else:
        badge, overlay = "视频号", finder_duration_text(fx.get("duration"))
    badge_html = ('<span class="fx-badge">%s</span>' % esc(overlay)) if overlay else ""
    cover = ""
    if fx.get("thumb"):
        cover = ('<div class="fx-cover"><img src="%s" alt="视频号封面" loading="lazy">%s</div>'
                 % (esc(fx["thumb"]), badge_html))
    elif kind in ("feed", "live"):
        cover = ('<div class="fx-cover ph"><span class="fx-ph">%s</span>%s</div>'
                 % (FINDER_GLYPH_SVG, badge_html))
    if not desc:
        if kind == "card":
            desc = "视频号名片"
        elif kind == "live":
            desc = (author + " 的视频号直播") if author else "视频号直播"
        else:
            desc = (author + " 的视频号") if author else "视频号"
    who = esc(author) if author else "视频号"
    link = finder_usable_url(fx.get("url"))
    if link:
        act = "播放 ↗" if (kind == "feed" and (fx.get("feed_type") or "4") != "2") else "打开 ↗"
        open_html = '<span class="fx-open">%s</span>' % act
        base_tip = "点击在浏览器打开（视频号 CDN 直链约 2 天内有效，过期后请回微信查看原消息）"
    else:
        open_html = '<span class="fx-open muted">需在微信查看</span>'
        base_tip = "视频号内容不随微信保存到本地，无法离线打开；请在微信中查看原消息"
    if biz and biz != author:
        tip = "视频号认证主体：%s · %s" % (biz, base_tip)
    else:
        tip = base_tip
    foot = ('<div class="fx-foot"><span class="fx-ico">%s</span>'
            '<span class="fx-author">%s</span><span class="fx-kind">%s</span>%s</div>'
            % (FINDER_GLYPH_SVG, who, badge, open_html))
    body = '<div class="fx-txt"><div class="fx-desc">%s</div>%s</div>' % (rich(desc), foot)
    if link:
        return ('<a class="bubble fx fx-link" href="%s" target="_blank" '
                'rel="noopener noreferrer" title="%s">%s%s</a>'
                % (esc(link), esc(tip), cover, body))
    return ('<div class="bubble fx" data-fx-tip="%s" title="%s">%s%s</div>'
            % (esc(tip), esc(tip), cover, body))


LOC_FIELDS = (
    ("poiname", "poiname"), ("label", "label"), ("x", "lat"), ("y", "lng"),
    ("scale", "scale"), ("poiid", "poiid"),
    ("poiCategoryTips", "category"), ("poiBusinessHour", "hours"),
    ("poiPhone", "phone"), ("poiPriceTips", "price"),
    ("buildingId", "building"), ("floorName", "floor"),
    ("cityname", "city"), ("adcode", "adcode"),
)


def parse_location(src):
    """解析 type=48 位置消息的 <location .../>。

    微信 XML 属性：x=纬度、y=经度、poiname 地点名、label 地址摘要、
    poiCategoryTips 分类（"a:b:c"）、poiBusinessHour 营业时间、poiPhone 电话、
    poiPriceTips 人均、poiid、scale、buildingId、floorName、cityname、adcode。
    返回 dict（仅保留非空字段；x/y 归一化为 lat/lng，分类的 ":" 转 " · "）或 None。
    """
    m = re.search(r"<location\b([^>]*?)/?>", src or "", re.S)
    if not m:
        return None
    raw_attrs = {}
    for am in re.finditer(r"""([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
                          m.group(1)):
        val = am.group(2) if am.group(2) is not None else am.group(3)
        raw_attrs[am.group(1)] = _html.unescape(val or "").strip()
    loc = {}
    for src_key, key in LOC_FIELDS:
        v = raw_attrs.get(src_key, "")
        if v:
            loc[key] = v
    if "category" in loc:
        loc["category"] = " · ".join(p for p in loc["category"].split(":") if p)
    if not loc.get("poiname") and not loc.get("label") and not (loc.get("lat") and loc.get("lng")):
        return None
    return loc


LOC_MAP_SVG = (
    '<svg class="loc-mapimg" viewBox="0 0 72 72" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<rect width="72" height="72" fill="#e8efe6"/>'
    '<path d="M0 49 L72 37" stroke="#fff" stroke-width="7" fill="none"/>'
    '<path d="M23 0 L35 72" stroke="#fff" stroke-width="5" fill="none"/>'
    '<path d="M0 21 L72 13" stroke="#fff" stroke-width="3" fill="none"/>'
    '<rect x="42" y="43" width="20" height="12" rx="2" fill="#d3e2cd"/>'
    '<rect x="7" y="3" width="11" height="11" rx="2" fill="#d3e2cd"/>'
    '<path d="M36 18c-5.7 0-10.3 4.6-10.3 10.2 0 7.6 10.3 17.8 10.3 17.8s10.3-10.2 10.3-17.8'
    'C46.3 22.6 41.7 18 36 18z" fill="#ea4c3c"/>'
    '<circle cx="36" cy="28.2" r="3.7" fill="#fff"/>'
    '</svg>'
)


def render_location_bubble(loc):
    """位置消息渲染为微信风格卡片：地点名 / 地址 / 分类、营业、电话等标签 / 示意图 / 坐标。"""
    title = loc.get("poiname") or loc.get("label") or "位置"
    addr = loc.get("label") or ""
    if addr == title:
        addr = ""
    metas = []
    if loc.get("category"):
        metas.append(esc(loc["category"]))
    if loc.get("hours"):
        metas.append("营业 " + esc(loc["hours"]))
    if loc.get("phone"):
        metas.append("电话 " + esc(loc["phone"]))
    price = loc.get("price") or ""
    if price:
        try:
            pf = float(price)
            if pf > 0:
                metas.append("人均 ¥%g" % pf)
        except Exception:
            pass
    if loc.get("floor") or loc.get("building"):
        bf = " ".join(x for x in (loc.get("building"), loc.get("floor")) if x)
        metas.append("位置 " + esc(bf))
    meta_html = ""
    if metas:
        meta_html = '<div class="loc-meta">%s</div>' % "".join(
            '<span class="loc-tag">%s</span>' % t for t in metas)
    lat, lng = loc.get("lat") or "", loc.get("lng") or ""
    has_coord = False
    if lat and lng:
        try:
            float(lat)
            float(lng)
            has_coord = True
        except Exception:
            has_coord = False
    map_html = LOC_MAP_SVG if has_coord else ""
    foot = ""
    if lat and lng:
        coord = "%s, %s" % (lat, lng)
        if has_coord:
            link = ('<a class="loc-open" href="https://uri.amap.com/marker?position=%s,%s'
                    '&amp;name=%s&amp;coordinate=gaode&amp;callnative=0" target="_blank" '
                    'rel="noopener noreferrer" title="在网页地图中按该坐标查看（需联网）">地图 ↗</a>'
                    % (esc(lng), esc(lat), esc(title)))
        else:
            link = ""
        foot = '<div class="loc-foot"><span>坐标 %s</span>%s</div>' % (esc(coord), link)
    return ('<div class="bubble loc"><div class="loc-main"><div class="loc-txt">'
            '<div class="loc-title">%s</div>%s%s</div>%s</div>%s</div>'
            % (esc(title), ('<div class="loc-addr">%s</div>' % esc(addr)) if addr else "",
               meta_html, map_html, foot))


def find_link_thumb(conv_hash, ct):
    """链接/分享卡片的本地缩略图：
    cache/<YYYY-MM>/Message/<md5(cid)>/Thumb/<local_id>_<create_time>_thumb.jpg（明文 JPEG）。"""
    try:
        ct = int(ct or 0)
    except Exception:
        return None
    if not ct or not conv_hash:
        return None
    month = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m")
    d = ACC_DIR / "cache" / month / "Message" / conv_hash / "Thumb"
    if d.is_dir():
        hits = sorted(d.glob("*_%d_thumb.jpg" % ct))
        if hits:
            return hits[0]
    hits = sorted((ACC_DIR / "cache").glob("*/Message/%s/Thumb/*_%d_thumb.jpg" % (conv_hash, ct)))
    return hits[0] if hits else None


def load_rec_dirs(attach_dir):
    """合并转发内层图片的本地缓存目录：
    msg/attach/<convhash>/<YYYY-MM>/Rec/<recid>/Img/<项序号>（原图）与 <项序号>_t（缩略图），
    均为 V2 加密 .dat；序号 = 合并转发 datalist 里的 dataitem 下标（0 起）。"""
    out = []
    attach_dir = Path(attach_dir)
    if not attach_dir.is_dir():
        return out
    for d in sorted(attach_dir.glob("*/Rec/*/Img")):
        if not d.is_dir():
            continue
        files = {}
        try:
            entries = list(d.iterdir())
        except Exception:
            continue
        for f in entries:
            if f.is_file() and re.fullmatch(r"\d+(_t)?", f.name):
                files[f.name] = f
        if files:
            # d = <attach>/<convhash>/<YYYY-MM>/Rec/<recid>/Img
            out.append({"month": d.parent.parent.parent.name, "name": d.parent.name,
                        "dir": d, "files": files})
    return out


def match_rec_dir(items, rec_dirs, ct_month=""):
    """为一条合并转发匹配它的 Rec 缓存目录。

    匹配依据：目录里文件序号 ⊆ 该转发的图片项下标；原图/缩略图解密前大小 = 声明值 + 31
    （V2 加密固定头开销）精确命中；同月且序号完全覆盖时也可以仅凭缩略图兜底命中。
    """
    img_idxs = [i for i, it in enumerate(items or []) if it.get("kind") == "image"]
    if not img_idxs or not rec_dirs:
        return None
    img_set = set(img_idxs)
    best = None
    for rd in rec_dirs:
        files = rd["files"]
        idxs = set()
        for k in files:
            try:
                idxs.add(int(k.split("_")[0]))
            except Exception:
                pass
        if not idxs or not idxs.issubset(img_set):
            continue
        fullhit = thumbhit = 0
        for i in idxs:
            it = items[i]
            f = files.get(str(i))
            if f is not None and it.get("size"):
                try:
                    if abs((f.stat().st_size - 31) - int(it["size"])) <= 2:
                        fullhit += 1
                except Exception:
                    pass
            t = files.get("%d_t" % i)
            if t is not None and it.get("tsize"):
                try:
                    if abs((t.stat().st_size - 31) - int(it["tsize"])) <= 2:
                        thumbhit += 1
                except Exception:
                    pass
        same_month = bool(ct_month and rd["month"] == ct_month)
        full_cover = (idxs == img_set)
        if fullhit == 0 and not (same_month and full_cover):
            continue
        score = fullhit * 10 + thumbhit * 5 + (100 if same_month else 0) + (20 if full_cover else 0)
        if best is None or score > best[0]:
            best = (score, rd)
    return best[1] if best else None


def html_page(title, subtitle, body_html, extra_style=""):
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title>
<style>
:root{color-scheme:light}
*{box-sizing:border-box}
body{margin:0;background:#ededed;font:14px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",Arial,sans-serif;color:#191919}
header{position:sticky;top:0;z-index:9;background:rgba(255,255,255,.96);backdrop-filter:blur(8px);border-bottom:1px solid #dcdcdc;padding:12px 18px}
header h1{margin:0 0 4px;font-size:17px;font-weight:600}
header .sub{color:#777;font-size:12px;margin-bottom:8px}
header .tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
header input[type=search]{flex:1;min-width:180px;max-width:420px;padding:6px 10px;border:1px solid #cfcfcf;border-radius:6px;font-size:13px;outline:none;background:#fff}
header input[type=search]:focus{border-color:#07c160}
header .cnt{color:#888;font-size:12px;white-space:nowrap}
main{max-width:920px;margin:0 auto;padding:16px 14px 60px}
.dayline{text-align:center;color:#999;font-size:12px;margin:16px 0 8px}
.m{display:flex;flex-direction:column;margin:8px 0;max-width:78%%}
.m.self{align-items:flex-end;margin-left:auto}
.m .hd{font-size:11px;color:#8a8a8a;margin:0 4px 2px}
.m .hd .who{font-weight:600;color:#555}
.m .bubble{background:#fff;border-radius:8px;padding:8px 11px;white-space:normal;word-break:break-word;box-shadow:0 1px 1px rgba(0,0,0,.04)}
.m.self .bubble{background:#95ec69}
.m .bubble.media{padding:4px}
.m .bubble.media img{display:block;max-width:260px;max-height:320px;border-radius:6px;cursor:zoom-in}
.m .bubble.video video{display:block;max-width:300px;max-height:360px;width:auto;height:auto;border-radius:6px;background:#000}
.m .bubble.video .mcap{padding:4px 4px 2px;white-space:normal}
.m .bubble.video .mcap .vdl{color:#576b95;text-decoration:none}
.m .bubble.video .mcap .vdl:hover{text-decoration:underline}
.m .bubble.video .mcap .vwarn{color:#a33}
.m .bubble.video-miss img{cursor:zoom-in;opacity:.9}
.m .bubble.emoji,.m.self .bubble.emoji{background:transparent;box-shadow:none;padding:2px}
.m .bubble.emoji img{display:block;max-width:140px;max-height:140px;border-radius:6px;cursor:zoom-in}
.m .bubble .wxe{display:inline-block;width:1.55em;height:1.55em;vertical-align:-0.4em;margin:0 1px}
.m .bubble.fwd{padding:0;overflow:hidden;width:300px;max-width:100%%;align-self:flex-start}
.m.self .bubble.fwd{align-self:flex-end;background:#fff}
.m .bubble.fwd summary{list-style:none;cursor:pointer;padding:8px 11px;display:flex;align-items:center;gap:8px;background:rgba(0,0,0,.035)}
.m .bubble.fwd summary::-webkit-details-marker{display:none}
.m .bubble.fwd details[open] summary{border-bottom:1px solid rgba(0,0,0,.07)}
.m .bubble.fwd .fwdt{font-weight:600;flex:1;white-space:normal;word-break:break-word}
.m .bubble.fwd .fwdc{color:#888;font-size:11.5px;white-space:nowrap}
.m .bubble.fwd .fwdlist{padding:2px 11px 8px;max-height:460px;overflow:auto}
.m .bubble.fwd .fwditem{padding:5px 0;border-bottom:1px dashed rgba(0,0,0,.09);font-size:12.5px;line-height:1.55}
.m .bubble.fwd .fwditem:last-child{border-bottom:0}
.m .bubble.fwd .fwdhd{display:flex;gap:8px;align-items:baseline;color:#888;font-size:11px;margin-bottom:1px}
.m .bubble.fwd .fwdwho{color:#576b95;font-weight:600}
.m .bubble.fwd .fwdct{color:#222;white-space:normal;word-break:break-word}
.m .bubble.q .quote .wxe{width:1.45em;height:1.45em;vertical-align:-0.35em}
.m .bubble.fwd .fwdct .wxe{width:1.5em;height:1.5em;vertical-align:-0.35em}
.m .bubble.fwd .fwdimg{display:block;max-width:150px;max-height:220px;width:auto;height:auto;border-radius:5px;margin-top:4px;cursor:zoom-in;border:1px solid rgba(0,0,0,.05)}
.m .bubble.fwd .fwdimgcap{font-size:11px;color:#999;margin-top:2px}
.m .bubble.link,.m.self .bubble.link{padding:0;background:#fff;max-width:340px;min-width:210px}
.m .bubble.link .lk{display:block;padding:10px 12px 8px;text-decoration:none;color:inherit;border-radius:8px}
.m .bubble.link .lk:hover{background:rgba(0,0,0,.02)}
.m .bubble.link .lk-title{font-weight:600;font-size:14px;line-height:1.45;color:#191919;word-break:break-word;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.m .bubble.link .lk-desc{color:#7a7a7a;font-size:12.5px;line-height:1.5;margin-top:3px;word-break:break-word;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.m .bubble.link .lk-foot{display:flex;align-items:flex-end;justify-content:space-between;gap:10px;margin-top:6px}
.m .bubble.link .lk-src{color:#9a9a9a;font-size:11.5px;line-height:1.4;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.m .bubble.link .lk-thumb{width:44px;height:44px;border-radius:4px;object-fit:cover;flex:none;background:#f2f2f2;display:block}
.m .bubble.loc,.m.self .bubble.loc{padding:0;background:#fff;width:300px;max-width:100%%;overflow:hidden}
.m .bubble.loc .loc-main{display:flex;gap:10px;align-items:flex-start;padding:10px 11px 9px}
.m .bubble.loc .loc-txt{flex:1;min-width:0}
.m .bubble.loc .loc-title{font-weight:600;font-size:14px;line-height:1.42;color:#191919;word-break:break-word}
.m .bubble.loc .loc-addr{font-size:12px;line-height:1.45;color:#8a8a8a;margin-top:2px;word-break:break-word}
.m .bubble.loc .loc-meta{display:flex;flex-wrap:wrap;gap:4px;margin-top:6px}
.m .bubble.loc .loc-tag{font-size:11px;line-height:1.5;color:#6f6f6f;background:#f3f3f3;border-radius:4px;padding:0 5px;white-space:normal;word-break:break-word}
.m .bubble.loc .loc-mapimg{width:64px;height:64px;flex:none;border-radius:6px;display:block;border:1px solid rgba(0,0,0,.05)}
.m .bubble.loc .loc-foot{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 11px 7px;border-top:1px solid rgba(0,0,0,.06);font-size:11px;color:#9a9a9a}
.m .bubble.loc .loc-open{color:#576b95;text-decoration:none;white-space:nowrap}
.m .bubble.loc .loc-open:hover{text-decoration:underline}
.m .bubble.mp,.m.self .bubble.mp{padding:0;background:#fff;width:282px;max-width:100%%;overflow:hidden;display:block;text-decoration:none;color:inherit}
a.bubble.mp{cursor:pointer;transition:box-shadow .15s,transform .15s}
a.bubble.mp:hover{box-shadow:0 3px 10px rgba(0,0,0,.13);transform:translateY(-1px)}
a.bubble.mp:hover .mp-open{text-decoration:underline}
.m .bubble.mp .mp-title{padding:10px 12px 8px;font-weight:600;font-size:14px;line-height:1.45;color:#191919;word-break:break-word}
.m .bubble.mp .mp-cover{height:112px;display:flex;align-items:center;justify-content:center;background:linear-gradient(135deg,#e9f8ef 0%%,#eef5fb 52%%,#e8f3f7 100%%);position:relative;overflow:hidden}
.m .bubble.mp .mp-cover::before{content:"";position:absolute;inset:0;background-image:linear-gradient(rgba(7,193,96,.055) 1px,transparent 1px),linear-gradient(90deg,rgba(7,193,96,.055) 1px,transparent 1px);background-size:16px 16px}
.m .bubble.mp .mp-tile{position:relative;width:44px;height:44px;border-radius:12px;background:rgba(255,255,255,.94);box-shadow:0 2px 8px rgba(7,120,70,.12);display:flex;align-items:center;justify-content:center}
.m .bubble.mp .mp-tile .mp-glyph{width:26px;height:26px;display:block}
.m .bubble.mp .mp-foot{display:flex;align-items:center;gap:6px;padding:7px 12px 8px;border-top:1px solid rgba(0,0,0,.06)}
.m .bubble.mp .mp-ico{width:15px;height:15px;flex:none;display:inline-flex;align-items:center;justify-content:center;background:#eef9f2;border-radius:4px}
.m .bubble.mp .mp-ico .mp-glyph{width:12px;height:12px;display:block}
.m .bubble.mp .mp-src{flex:0 1 auto;min-width:0;font-size:11.5px;color:#7d7d7d;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.m .bubble.mp .mp-kind{flex:none;font-size:10.5px;color:#9a9a9a;border:1px solid #e6e6e6;border-radius:3px;padding:0 4px;line-height:1.5}
.m .bubble.mp .mp-open{margin-left:auto;flex:none;font-size:11px;color:#576b95;white-space:nowrap}
.m .bubble.fx,.m.self .bubble.fx{padding:0;background:#fff;width:282px;max-width:100%%;overflow:hidden;display:block;text-decoration:none;color:inherit}
a.bubble.fx{cursor:pointer;transition:box-shadow .15s,transform .15s}
a.bubble.fx:hover{box-shadow:0 3px 10px rgba(0,0,0,.13);transform:translateY(-1px)}
a.bubble.fx:hover .fx-open{text-decoration:underline}
.m .bubble.fx .fx-open{margin-left:auto;flex:none;font-size:11px;color:#576b95;white-space:nowrap}
.m .bubble.fx .fx-open.muted{color:#b8b8b8}
.fxtoast{position:fixed;left:50%%;bottom:36px;transform:translateX(-50%%);background:rgba(28,28,28,.92);color:#fff;font-size:13px;line-height:1.6;padding:9px 16px;border-radius:8px;box-shadow:0 6px 20px rgba(0,0,0,.22);z-index:99;max-width:86vw;text-align:center;opacity:0;transition:opacity .18s;pointer-events:none}
.fxtoast.show{opacity:1}
.m .bubble.fx .fx-cover{position:relative;height:150px;background:linear-gradient(135deg,#fff4e6 0%%,#eef5fb 55%%,#e8f7ef 100%%);display:flex;align-items:center;justify-content:center;overflow:hidden}
.m .bubble.fx .fx-cover img{display:block;width:100%%;height:100%%;object-fit:cover}
.m .bubble.fx .fx-cover.ph::before{content:"";position:absolute;inset:0;background-image:linear-gradient(rgba(250,157,59,.07) 1px,transparent 1px),linear-gradient(90deg,rgba(250,157,59,.07) 1px,transparent 1px);background-size:16px 16px}
.m .bubble.fx .fx-ph{position:relative;width:48px;height:48px;border-radius:14px;background:rgba(255,255,255,.95);box-shadow:0 2px 8px rgba(190,120,20,.14);display:flex;align-items:center;justify-content:center}
.m .bubble.fx .fx-ph .fx-glyph{width:28px;height:28px;display:block}
.m .bubble.fx .fx-badge{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.55);color:#fff;font-size:11px;line-height:1.55;border-radius:3px;padding:0 6px}
.m .bubble.fx .fx-txt{padding:9px 12px 8px}
.m .bubble.fx .fx-desc{font-weight:600;font-size:14px;line-height:1.45;color:#191919;white-space:normal;word-break:break-word}
.m .bubble.fx .fx-foot{display:flex;align-items:center;gap:6px;margin-top:7px;padding-top:6px;border-top:1px solid rgba(0,0,0,.06)}
.m .bubble.fx .fx-ico{width:15px;height:15px;flex:none;display:inline-flex;align-items:center;justify-content:center;background:#fff6ea;border-radius:4px}
.m .bubble.fx .fx-ico .fx-glyph{width:13px;height:13px;display:block}
.m .bubble.fx .fx-author{flex:1;min-width:0;font-size:11.5px;color:#7d7d7d;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.m .bubble.fx .fx-kind{flex:none;font-size:10.5px;color:#9a9a9a;border:1px solid #e6e6e6;border-radius:3px;padding:0 4px;line-height:1.5}
.mcap{font-size:11px;color:#999;padding:2px 4px 0}
.m .bubble.voice{display:flex;align-items:center;gap:8px;padding:6px 10px;flex-wrap:wrap}
.m .bubble.voice audio{height:34px;max-width:250px;display:block}
.m .bubble.voice .vdur{color:#888;font-size:12px;white-space:nowrap}
.m .bubble.voice .vdl{font-size:11px;color:#576b95;text-decoration:none}
.m .bubble.voice .vdl:hover{text-decoration:underline}
.m .bubble.file{padding:8px 11px}
.m .bubble .flink{color:#576b95;text-decoration:none;font-weight:500}
.m .bubble .flink:hover{text-decoration:underline}
.m .bubble .fsize{color:#999;font-size:12px;margin-left:6px}
.m .bubble.q .quote{background:rgba(0,0,0,.055);border-left:3px solid #bdbdbd;border-radius:4px;padding:5px 8px;margin-bottom:6px;font-size:12.5px;line-height:1.45;color:#5c5c5c;max-width:100%%}
.m .bubble.q .quote .qwho{font-weight:600;color:#4a4a4a;margin-bottom:2px}
.m .bubble.q .quote.qlink{cursor:pointer;transition:background .15s,border-color .15s}
.m .bubble.q .quote.qlink:hover{background:rgba(0,0,0,.09);border-left-color:#07c160}
.m .bubble.q .quote .qjump{float:right;font-weight:400;font-size:11px;color:#576b95;margin-left:8px}
.m .bubble.q .quote .qmiss{float:right;font-weight:400;font-size:11px;color:#aaa;margin-left:8px}
.m.flash{box-shadow:0 0 0 3px #07c160,0 0 18px rgba(7,193,96,.4);border-radius:8px;transition:box-shadow .3s}
.m.hit .bubble{outline:2px solid #f2b632;outline-offset:1px;border-radius:8px}
.m.hitcur .bubble{outline-color:#07c160;box-shadow:0 0 0 4px rgba(7,193,96,.18)}
.m .bubble.q .quote .qsum{white-space:normal;word-break:break-word}
.m .bubble.q .quote img.qthumb{display:block;max-width:110px;max-height:110px;border-radius:4px;margin-top:4px;cursor:zoom-in}
.m .bubble.q .qtext{white-space:normal;word-break:break-word}
.m .miss{color:#a33;font-size:12.5px}
.m .miss a{color:#576b95;margin-left:6px}
.sys{text-align:center;color:#999;font-size:12px;margin:10px 0;padding:0 12px}
.rawbtn{font-size:11px;color:#9a9a9a;cursor:pointer;margin-left:6px;user-select:none}
.rawbox{display:none;margin-top:6px;max-width:100%%;background:#f6f6f6;border:1px solid #e2e2e2;border-radius:6px;padding:6px 8px;font:11px/1.4 ui-monospace,Menlo,monospace;white-space:pre-wrap;word-break:break-all;color:#555;max-height:220px;overflow:auto}
.m.showraw .rawbox{display:block}
footer{max-width:920px;margin:0 auto;padding:0 14px 40px;color:#8a8a8a;font-size:12px}
%sc
</style>
</head>
<body>
<header>
  <h1>%s</h1>
  <div class="sub">%s</div>
  <div class="tools"><input id="q" type="search" placeholder="搜索消息文字 / 文件名 / 发送人…"><span class="cnt" id="cnt">%d 条</span></div>
</header>
<main id="msgs">
%s
</main>
<footer>
每条消息的 <code>seq</code> 对应 <code>messages.json</code> 的消息序号（含 <code>local_id</code> / <code>server_id</code> / <code>ts</code> 用于回查原库）；媒体文件哈希见 <code>manifest.json</code> / <code>manifest.sha256</code>。点气泡右下「源」可看原始消息体（解密后的原文）。
</footer>
<script>
(function(){
  var IS_FILE = location.protocol === 'file:';
  // file:// 直接双击打开时，浏览器禁止脚本 fetch 本地文件、且忽略 download 属性：
  // 下载链接改为直接指向真实原文件（PDF/图片/音视频在新标签页查看，Office/压缩包/.dat 等自动下载）。
  if(IS_FILE){
    var VIEWABLE=/(\.pdf|\.png|\.jpe?g|\.gif|\.webp|\.bmp|\.svg|\.txt|\.mp3|\.wav|\.m4a|\.mp4|\.webm|\.mov)$/i;
    [].forEach.call(document.querySelectorAll('a[download][data-file]'), function(a){
      var real=a.getAttribute('data-file');
      a.setAttribute('href', real);
      a.removeAttribute('download');
      if(VIEWABLE.test(real)) a.setAttribute('target','_blank');
    });
  }
  var q=document.getElementById('q'), cnt=document.getElementById('cnt');
  var items=[].slice.call(document.querySelectorAll('.m'));
  // 搜索只定位高亮、不过滤消息：全部消息保持可见，便于查看命中处上下文
  var hits=[], hitIdx=-1;
  function clearHits(){
    items.forEach(function(el){ el.classList.remove('hit','hitcur'); });
    hits=[]; hitIdx=-1;
  }
  function gotoHit(i){
    if(!hits.length) return;
    if(hitIdx>=0 && hits[hitIdx]) hits[hitIdx].classList.remove('hitcur');
    hitIdx=(i+hits.length)%%hits.length;
    var el=hits[hitIdx];
    el.classList.add('hitcur');
    el.scrollIntoView({behavior:'smooth',block:'center'});
  }
  q.addEventListener('input',function(){
    var v=q.value.trim().toLowerCase();
    clearHits();
    if(!v){ cnt.textContent = items.length+' 条'; return; }
    items.forEach(function(el){
      if(el.textContent.toLowerCase().indexOf(v)>=0){
        el.classList.add('hit'); hits.push(el);
      }
    });
    if(!hits.length){ cnt.textContent='命中 0 条'; return; }
    gotoHit(0);
    cnt.textContent = '命中 '+hits.length+' 条'+(hits.length>1?' · 回车跳下一条':'');
  });
  q.addEventListener('keydown',function(e){
    if(e.key==='Enter'){
      if(hits.length>1){ e.preventDefault(); gotoHit(hitIdx+1); }
      else if(hits.length===1){ e.preventDefault(); gotoHit(0); }
    } else if(e.key==='Escape'){
      q.value=''; q.dispatchEvent(new Event('input'));
    }
  });
  document.addEventListener('click',function(e){
    var b=e.target.closest ? e.target.closest('.rawbtn') : null;
    if(!b) return;
    var m=b.closest('.m'); if(m) m.classList.toggle('showraw');
  });
  // 引用块点击 → 跳转到被引用的原消息并高亮
  document.addEventListener('click',function(e){
    var q=e.target.closest ? e.target.closest('.quote.qlink[data-qtarget]') : null;
    if(!q || (e.target.closest && e.target.closest('a'))) return;
    var n=q.getAttribute('data-qtarget'), el=document.getElementById('m'+n);
    if(!el) return;
    if(el.style.display==='none'){ var qi=document.getElementById('q'); if(qi && qi.value){ qi.value=''; qi.dispatchEvent(new Event('input')); } }
    el.scrollIntoView({behavior:'smooth',block:'center'});
    el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
    if(history.replaceState) history.replaceState(null,'','#m'+n);
    setTimeout(function(){ el.classList.remove('flash'); }, 2400);
  });
  // HTTP(S) 下带 download 的链接（文件原件 / WAV / SILK / 原始 .dat）：fetch 成 Blob 再保存，
  // 用 download 名还原原始（中文）文件名；fetch 失败退回真实原文件链接（data-file）。
  document.addEventListener('click',function(e){
    var a=e.target.closest ? e.target.closest('a[download]') : null;
    if(!a || a.getAttribute('data-nodl') || IS_FILE) return;
    if(!window.fetch || !window.URL || !URL.createObjectURL) return;
    var name=a.getAttribute('data-name') || a.getAttribute('download') || 'file';
    var real=a.getAttribute('data-file') || a.href;
    e.preventDefault();
    fetch(a.href).then(function(r){
      if(!r.ok) throw new Error('HTTP '+r.status);
      return r.blob();
    }).then(function(blob){
      var u=URL.createObjectURL(blob), t=document.createElement('a');
      t.setAttribute('data-nodl','1');
      t.href=u; t.download=name; t.style.display='none';
      document.body.appendChild(t); t.click(); t.remove();
      setTimeout(function(){ URL.revokeObjectURL(u); }, 8000);
    }).catch(function(){
      var t=document.createElement('a');
      t.setAttribute('data-nodl','1');
      t.href=real; t.download=name; t.style.display='none';
      document.body.appendChild(t); t.click(); t.remove();
    });
  });
  // 视频号卡片：微信不把视频号内容保存到本地，只有消息 XML 下发的 CDN 直链可用（约 2 天内有效）。
  // 点击带直链的卡片时先同步开一个空白标签页（避免 fetch 异步后被弹窗拦截），再 HEAD 探测直链：
  // CDN 返回 Access-Control-Allow-Origin: *，200/206 → 跳到视频播放；400/403/404/410（token 过期）
  // → 关掉空白页并提示回微信查看原消息；探测失败/超时 → 照常跳转，由浏览器自行处理。
  var fxT=null;
  function fxToast(msg){
    var el=document.getElementById('fxtoast');
    if(!el){ el=document.createElement('div'); el.id='fxtoast'; el.className='fxtoast'; document.body.appendChild(el); }
    el.textContent=msg; el.classList.add('show');
    clearTimeout(fxT);
    fxT=setTimeout(function(){ el.classList.remove('show'); }, 3600);
  }
  document.addEventListener('click',function(e){
    if(!e.target.closest) return;
    var unplay=e.target.closest ? e.target.closest('.bubble.fx[data-fx-tip]') : null;
    if(unplay){ fxToast(unplay.getAttribute('data-fx-tip')||'请在微信中查看原消息'); return; }
    var a=e.target.closest('a.bubble.fx');
    if(!a) return;
    if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0) return;
    var url=a.getAttribute('href');
    if(!url) return;
    e.preventDefault();
    if(a.getAttribute('data-busy')) return;
    if(!window.fetch){ window.open(url,'_blank'); return; }
    a.setAttribute('data-busy','1');
    var w=window.open('about:blank','_blank');
    var done=false;
    function finish(ok){
      if(done) return; done=true; a.removeAttribute('data-busy');
      if(ok){ if(w){ try{ w.opener=null; }catch(_){} try{ w.location.href=url; }catch(_){} } else { window.open(url,'_blank'); } }
      else { if(w){ try{ w.close(); }catch(_){} } fxToast('视频号直链已过期（微信仅保留约 2 天），请在微信中查看原消息'); }
    }
    var ctl=window.AbortController?new AbortController():null;
    var tm=setTimeout(function(){ if(ctl){ try{ ctl.abort(); }catch(_){} } }, 6000);
    fetch(url,{method:'HEAD',mode:'cors',cache:'no-store',signal:ctl?ctl.signal:undefined}).then(function(r){
      clearTimeout(tm);
      finish(!(r.status===400||r.status===403||r.status===404||r.status===410));
    }).catch(function(){ clearTimeout(tm); finish(true); });
  });
})();
</script>
</body>
</html>
""" % (esc(title), extra_style or "", esc(title), esc(subtitle), body_html.count('<div class="m'), body_html)


# ---------------------------------------------------------------- 单会话导出

def new_stat():
    return {"text": 0, "image": 0, "voice": 0, "video": 0, "file": 0, "emoji": 0,
            "system": 0, "appmsg": 0, "other": 0,
            "images_decoded": 0, "images_thumb_only": 0, "images_raw_only": 0, "images_missing": 0,
            "files_copied": 0, "files_missing": 0,
            "voices_exported": 0, "voices_missing": 0, "voices_decode_failed": 0,
            "videos_exported": 0, "videos_incomplete": 0, "videos_thumb_only": 0,
            "videos_missing": 0, "emojis_exported": 0, "emojis_missing": 0,
            "forwards": 0, "text_emojis": 0,
            "links": 0, "link_thumbs": 0, "forward_images": 0, "location": 0,
            "miniprogram": 0, "finders": 0, "finder_thumbs": 0}


# ---------------------------------------------------------------- 备份年月筛选

MONTH_KEY_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


class _NoMessagesInRange:
    """标记：会话存在消息表，但所选年月范围内没有任何消息。"""

    def __repr__(self):
        return "NO_MESSAGES_IN_RANGE"


NO_MESSAGES_IN_RANGE = _NoMessagesInRange()


def parse_months_spec(spec):
    """解析 --months 参数：'2026-08' / '2026-08,2026-09' / '2026-08~2026-10' / '2026'（整年）。

    返回按时间升序的 'YYYY-MM' 列表；spec 为空返回 None（不限制）；格式错误抛 ValueError。
    """
    if spec is None:
        return None
    parts = [p.strip() for p in re.split(r"[,，;；\s]+", str(spec).strip()) if p.strip()]
    if not parts:
        return None
    out = set()
    for part in parts:
        if "~" in part or "～" in part:
            a, b = re.split(r"[~～]", part, 1)
            a, b = a.strip(), b.strip()
            if not MONTH_KEY_RE.match(a) or not MONTH_KEY_RE.match(b):
                raise ValueError("无效年月范围: %s（示例 2026-08~2026-10）" % part)
            if a > b:
                a, b = b, a
            y, m = int(a[:4]), int(a[5:7])
            ey, em = int(b[:4]), int(b[5:7])
            while (y, m) <= (ey, em):
                out.add("%04d-%02d" % (y, m))
                m += 1
                if m > 12:
                    y, m = y + 1, 1
        elif re.match(r"^\d{4}$", part):
            for m in range(1, 13):
                out.add("%04d-%02d" % (int(part), m))
        elif MONTH_KEY_RE.match(part):
            out.add(part)
        else:
            raise ValueError("无效年月: %s（示例 2026-08 或 2026-08~2026-10）" % part)
    return sorted(out) or None


def normalize_months(months):
    """规整月份列表 → 升序去重列表；空返回 None；格式错误抛 ValueError。"""
    if not months:
        return None
    out = set()
    for m in months:
        s = str(m).strip()
        if not MONTH_KEY_RE.match(s):
            raise ValueError("无效年月: %s（示例 2026-08）" % m)
        out.add(s)
    return sorted(out) or None


def month_bounds(months):
    """['YYYY-MM', ...] → [(start_ts, end_ts), ...]（本机时区，左闭右开）。"""
    pairs = []
    for m in normalize_months(months) or []:
        y, mo = int(m[:4]), int(m[5:7])
        s = datetime.datetime(y, mo, 1)
        e = datetime.datetime(y + (1 if mo == 12 else 0), 1 if mo == 12 else mo + 1, 1)
        pairs.append((int(s.timestamp()), int(e.timestamp())))
    return pairs


def month_filter_label(months):
    """月列表 → 展示文案：单个 '2026-08'；连续 '2026-08 ~ 2026-10'；不连续 '2026-08 ~ 2026-10（共 N 个月）'。"""
    ms = normalize_months(months)
    if not ms:
        return ""
    if len(ms) == 1:
        return ms[0]
    cont = True
    for prev, cur in zip(ms, ms[1:]):
        py, pm = int(prev[:4]), int(prev[5:7])
        ny, nm = int(cur[:4]), int(cur[5:7])
        if (ny, nm) != ((py + 1, 1) if pm == 12 else (py, pm + 1)):
            cont = False
            break
    if cont:
        return "%s ~ %s" % (ms[0], ms[-1])
    return "%s ~ %s（共 %d 个月）" % (ms[0], ms[-1], len(ms))


def export_one(conv, out_dir, ctx, export_date, months=None):
    """导出一个会话（idx, name, cid）到 out_dir/<idx>_<name>/。

    months：只导出给定 'YYYY-MM' 列表内的消息（None/空 = 全部）。
    返回 (record, media_entries, written_bytes)；若该会话在所有分片都没有消息表则返回 None；
    若指定了 months 但该会话在所选年月内没有消息则返回 NO_MESSAGES_IN_RANGE。
    """
    idx, conv_name, cid = conv
    out_dir = Path(out_dir)
    h = hashlib.md5(cid.encode()).hexdigest()
    table = "Msg_" + h
    if not any(table in tabs for _, _, tabs in ctx.shard_info):
        return None
    attach_dir = MSG_DIR / "attach" / h
    sdir = out_dir / conv_dir_name(idx, conv_name)

    # image index for this conversation: base md5 -> {kind: path}
    img_index = {}
    if attach_dir.is_dir():
        for p in attach_dir.rglob("*.dat"):
            stem = p.stem
            kind = "main"
            if stem.endswith("_t"):
                kind, stem = "thumb", stem[:-2]
            elif stem.endswith("_h"):
                kind, stem = "hd", stem[:-2]
            img_index.setdefault(stem.lower(), {})[kind] = p
    # 合并转发内层图片缓存（msg/attach/<convhash>/<YYYY-MM>/Rec/<recid>/Img/<项序号>[_t]）
    rec_dirs = load_rec_dirs(attach_dir)

    rows = []
    seen_sid = set()
    for cur, name2id, tabs in ctx.shard_info:
        if table not in tabs:
            continue
        for r in cur.execute(
                'select local_id, server_id, local_type, create_time, real_sender_id, '
                'message_content, packed_info_data from "%s"' % table):
            sid = r[1]
            if sid:
                if sid in seen_sid:
                    continue
                seen_sid.add(sid)
            rows.append(tuple(r) + (name2id,))
    source_rows_n = len(rows)
    months = normalize_months(months)
    if months:
        bounds = month_bounds(months)
        rows = [r for r in rows
                if any(a <= int(r[3] or 0) < b for a, b in bounds)]
        if not rows:
            return NO_MESSAGES_IN_RANGE
    (sdir / "media" / "images").mkdir(parents=True, exist_ok=True)
    (sdir / "media" / "images_raw").mkdir(parents=True, exist_ok=True)
    (sdir / "media" / "files").mkdir(parents=True, exist_ok=True)
    (sdir / "media" / "files_web").mkdir(parents=True, exist_ok=True)
    (sdir / "media" / "videos").mkdir(parents=True, exist_ok=True)
    (sdir / "media" / "emoji").mkdir(parents=True, exist_ok=True)
    rows.sort(key=lambda r: (int(r[3] or 0), int(r[0] or 0), str(r[1] or "")))
    # server_id -> seq：供引用块（refermsg.svrid）点击跳转到被引用的原消息
    svr2seq = {}
    for _i, _r in enumerate(rows):
        if _r[1]:
            svr2seq[str(_r[1])] = _i + 1

    media_entries = []
    total_written = 0
    messages = []
    files_index_rows = ["web_path\toriginal_path\tseq\tlocal_id\tserver_id\toriginal_name\tbytes\tsha256"]
    stat = new_stat()
    gaps = {"thumb_only_images": [], "missing_files": [], "missing_voices": [],
            "missing_videos": [], "incomplete_videos": [], "videos_metadata_only": 0,
            "missing_emojis": []}
    html_parts = []
    seq = 0
    last_shown_day = None
    first_ts = rows[0][3] if rows else 0
    last_ts = rows[-1][3] if rows else 0
    tmpdir = ctx.tmpdir
    contacts = ctx.contacts
    voice_idx = ctx.voice_idx
    file_idx = ctx.file_idx
    file_norm_idx = ctx.file_norm_idx
    video_idx = getattr(ctx, "video_idx", None) or {}
    emoji_idx = getattr(ctx, "emoji_idx", None) or {}
    wx_emoji_exact, wx_emoji_lower = load_wx_emoji_index()
    wx_emoji_used = {}

    def wx_emoji_rel(name):
        """文本表情名 -> 会话内相对路径；首次用到时复制 128x128 PNG 到 media/wxemoji/。"""
        nonlocal total_written
        src = wx_emoji_exact.get(name) or wx_emoji_lower.get(name.lower())
        if src is None:
            return None
        canon = src.stem
        if canon in wx_emoji_used:
            return wx_emoji_used[canon]
        edir = sdir / "media" / "wxemoji"
        edir.mkdir(parents=True, exist_ok=True)
        dst = edir / ("e_%s.png" % hashlib.md5(canon.encode("utf-8")).hexdigest()[:8])
        if not dst.exists():
            shutil.copy2(str(src), str(dst))
            media_entries.append({
                "export_path": str(dst.relative_to(out_dir)),
                "sha256": sha256_file(dst), "size": dst.stat().st_size,
                "source": "wxarchive/assets/wxemoji/%s.png" % canon,
                "derived": "wechat_builtin_text_emoji",
                "conversation": conv_name,
            })
            total_written += dst.stat().st_size
        rel = "media/wxemoji/" + dst.name
        wx_emoji_used[canon] = rel
        return rel

    def render_rich_text(text):
        """HTML 转义 + 把文本里的 [微笑]/[抱拳]/[OK] 等内置表情标记换成图片 + 换行转 <br>。"""
        s = text or ""
        out = []
        pos = 0
        for m in WX_EMOJI_TOKEN_RE.finditer(s):
            out.append(esc(s[pos:m.start()]).replace("\n", "<br>"))
            rel = wx_emoji_rel(m.group(1))
            if rel:
                stat["text_emojis"] += 1
                out.append('<img class="wxe" src="%s" alt="%s" title="%s">' % (
                    esc(rel), esc(m.group(0)), esc(m.group(0))))
            else:
                out.append(esc(m.group(0)))
            pos = m.end()
        out.append(esc(s[pos:]).replace("\n", "<br>"))
        return "".join(out)

    def export_forward_images(seq, forward, ct):
        """合并转发内层图片：匹配 Rec 缓存目录 → 解密原图/缩略图到 media/forward/。"""
        nonlocal total_written
        items = forward.get("items") or []
        if not any(it.get("kind") == "image" for it in items):
            return
        ct_month = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m") if ct else ""
        rd = match_rec_dir(items, rec_dirs, ct_month)
        if rd is None:
            return
        fdir = sdir / "media" / "forward"
        fdir.mkdir(parents=True, exist_ok=True)

        def _dump(src_path, stem):
            nonlocal total_written
            ext, data, variant, label = decrypt_dat_bytes(src_path, tmpdir)
            if not ext or not data:
                return None, None
            dst = fdir / ("%s.%s" % (stem, ext))
            dst.write_bytes(data)
            media_entries.append({
                "export_path": str(dst.relative_to(out_dir)),
                "sha256": sha256_file(dst), "size": dst.stat().st_size,
                "source": str(src_path),
                "derived": "wechat_forward_image(%s)" % (label or variant or "decrypt"),
                "conversation": conv_name,
            })
            total_written += len(data)
            return str(dst.relative_to(sdir)), ext

        for i, it in enumerate(items):
            if it.get("kind") != "image":
                continue
            rec = {}
            f_full = rd["files"].get(str(i))
            f_thumb = rd["files"].get("%d_t" % i)
            if f_full is not None:
                rel, ext = _dump(f_full, "fwd_%d_%d" % (seq, i))
                if rel:
                    rec["full"] = rel
            if f_thumb is not None:
                rel, ext = _dump(f_thumb, "fwd_%d_%d_t" % (seq, i))
                if rel:
                    rec["thumb"] = rel
            if rec:
                if not rec.get("thumb") and rec.get("full"):
                    rec["thumb"] = rec["full"]
                if not rec.get("full"):
                    rec["thumb_only"] = True
                it["image"] = rec
                it["text"] = "[图片]"
                stat["forward_images"] += 1

    def export_link_thumb(seq, ct, link):
        """链接卡片缩略图：cache/.../Message/<convhash>/Thumb/<local_id>_<ct>_thumb.jpg → media/links/。"""
        nonlocal total_written
        tp = find_link_thumb(h, ct)
        if tp is None:
            return
        ldir = sdir / "media" / "links"
        ldir.mkdir(parents=True, exist_ok=True)
        tmd5 = link.get("thumb_md5") or hashlib.md5(tp.read_bytes()).hexdigest()
        dst = ldir / ("link_%d_%s.jpg" % (seq, tmd5[:8]))
        shutil.copy2(str(tp), str(dst))
        media_entries.append({
            "export_path": str(dst.relative_to(out_dir)),
            "sha256": sha256_file(dst), "size": dst.stat().st_size,
            "source": str(tp), "derived": "wechat_link_thumb",
            "conversation": conv_name,
        })
        total_written += dst.stat().st_size
        stat["link_thumbs"] += 1
        link["thumb"] = str(dst.relative_to(sdir))

    def export_finder_cover(seq, ct, fx):
        """视频号封面：与链接卡片同一处缩略图缓存
        cache/.../Message/<convhash>/Thumb/<local_id>_<ct>_thumb.jpg → media/finders/。"""
        nonlocal total_written
        tp = find_link_thumb(h, ct)
        if tp is None:
            return
        fdir = sdir / "media" / "finders"
        fdir.mkdir(parents=True, exist_ok=True)
        tmd5 = hashlib.md5(tp.read_bytes()).hexdigest()
        dst = fdir / ("finder_%d_%s.jpg" % (seq, tmd5[:8]))
        shutil.copy2(str(tp), str(dst))
        media_entries.append({
            "export_path": str(dst.relative_to(out_dir)),
            "sha256": sha256_file(dst), "size": dst.stat().st_size,
            "source": str(tp), "derived": "wechat_finder_thumb",
            "conversation": conv_name,
        })
        total_written += dst.stat().st_size
        stat["finder_thumbs"] += 1
        fx["thumb"] = str(dst.relative_to(sdir))

    for (local_id, server_id, ltype, create_time, real_sender_id,
         message_content, packed, name2id) in rows:
        seq += 1
        typ = int(ltype) & 0xFFFF
        ct = int(create_time or 0)
        raw = w._decompress_message(message_content)
        prefix_wxid = None
        body = raw
        m = re.match(r"^([A-Za-z0-9_@\-\.]{3,64}):\n", raw or "")
        if m and cid.endswith("@chatroom"):
            prefix_wxid = m.group(1)
            body = raw[m.end():]
        sender = name2id.get(int(real_sender_id or 0), "") or prefix_wxid or ""
        if not sender and raw:
            # 部分视频等消息 real_sender_id 落在 Name2Id 空名条目上，发送人在 XML 的 fromusername 属性里
            fm = re.search(r'fromusername="([^"]+)"', raw) or re.search(r"<fromusername>([^<]+)</fromusername>", raw)
            if fm:
                sender = fm.group(1)
        is_self = sender == SELF_WXID
        sender_name = display_name(sender, contacts)
        quote = None
        forward = None
        link = None
        location = None
        miniprogram = None
        finder = None

        kind = KIND_BY_TYPE.get(typ, "other")
        subtype = ""
        media = None
        display = ""

        if kind == "text":
            stat["text"] += 1
            display = body
        elif kind == "image":
            stat["image"] += 1
            md5 = w._extract_file_md5_from_packed_info(packed) if packed else ""
            md5 = (md5 or "").lower()
            display = "[图片]"
            srcs = img_index.get(md5, {}) if md5 else {}
            raw_rel = None
            dec_rel = None
            dec_from = None
            if srcs:
                # copy raw dat variants
                for k in ("main", "hd", "thumb"):
                    if k in srcs and md5:
                        suffix = {"main": "", "hd": "_h", "thumb": "_t"}[k]
                        dst = sdir / "media" / "images_raw" / (md5 + suffix + ".dat")
                        shutil.copy2(srcs[k], dst)
                        media_entries.append({
                            "export_path": str(dst.relative_to(out_dir)),
                            "sha256": sha256_file(dst), "size": dst.stat().st_size,
                            "source": str(srcs[k]), "conversation": conv_name,
                        })
                        total_written += dst.stat().st_size
                        if raw_rel is None:
                            raw_rel = str(dst.relative_to(sdir))
                # decrypt best available variant: main → hd → thumb
                for k in ("main", "hd", "thumb"):
                    src_p = srcs.get(k)
                    if not src_p or not md5:
                        continue
                    prev = sorted((sdir / "media" / "images").glob(md5 + ".*"))
                    if prev:
                        dec_rel = str(prev[0].relative_to(sdir))
                        dec_from = k
                        break
                    ext, dec_bytes, variant, derived = decrypt_dat_bytes(Path(src_p), tmpdir)
                    if dec_bytes and ext in ("jpg", "png", "gif", "webp"):
                        dst = sdir / "media" / "images" / (md5 + "." + ext)
                        dst.write_bytes(dec_bytes)
                        media_entries.append({
                            "export_path": str(dst.relative_to(out_dir)),
                            "sha256": sha256_file(dst), "size": dst.stat().st_size,
                            "source": str(src_p), "derived": derived,
                            "conversation": conv_name,
                        })
                        total_written += dst.stat().st_size
                        dec_rel = str(dst.relative_to(sdir))
                        dec_from = k
                        break
            if dec_rel:
                stat["images_decoded"] += 1
                if dec_from == "thumb":
                    stat["images_thumb_only"] += 1
                    display = "[图片 · 仅缩略图可解]"
                    gaps["thumb_only_images"].append(
                        {"seq": seq, "time": ts_str(ct), "sender": sender_name, "md5": md5})
            elif raw_rel:
                stat["images_raw_only"] += 1
                display = "[图片 · 未解出]"
            else:
                stat["images_missing"] += 1
                display = "[图片 · 源文件缺失]"
            media = {"kind": "image", "md5": md5,
                     "raw": raw_rel, "decoded": dec_rel, "decoded_from": dec_from}
        elif kind == "voice":
            stat["voice"] += 1
            display = w._extract_wechat_xml(body, typ) or "[语音]"
            mm_len = re.search(r'voicelength="(\d+)"', body or "")
            vms = int(mm_len.group(1)) if mm_len else 0
            vblob = (voice_idx.get(("l", cid, int(local_id)))
                     or voice_idx.get(("s", cid, str(server_id or ""))))
            media = {"kind": "voice", "ms": vms}
            if vblob:
                vdir = sdir / "media" / "voice"
                vdir.mkdir(parents=True, exist_ok=True)
                silk_path = vdir / ("voice_%s.silk" % local_id)
                silk_path.write_bytes(vblob)
                media_entries.append({
                    "export_path": str(silk_path.relative_to(out_dir)),
                    "sha256": sha256_file(silk_path), "size": silk_path.stat().st_size,
                    "source": "db_storage/message/media_0.db#VoiceInfo(chat=%s,local_id=%s)" % (cid, local_id),
                    "conversation": conv_name,
                })
                total_written += silk_path.stat().st_size
                media["silk"] = str(silk_path.relative_to(sdir))
                media["silk_dl"] = web_alias(
                    sdir, silk_path, Path("media") / "voice",
                    "voice_%s.silk" % local_id)
                # decode SILK_V3 -> 24kHz 16-bit mono PCM -> WAV
                pcm = None
                if SILK_DEC.exists():
                    silk_tmp = Path(tmpdir) / "v_in.silk"
                    pcm_tmp = Path(tmpdir) / "v_out.pcm"
                    silk_tmp.write_bytes(vblob)
                    if pcm_tmp.exists():
                        pcm_tmp.unlink()
                    try:
                        rr = subprocess.run([str(SILK_DEC), str(silk_tmp), str(pcm_tmp), "-quiet"],
                                            capture_output=True, timeout=60)
                    except Exception:
                        rr = None
                    if (rr is not None and rr.returncode == 0 and pcm_tmp.exists()
                            and pcm_tmp.stat().st_size > 0):
                        pcm = pcm_tmp.read_bytes()
                if pcm is None:
                    pcm = mediatools.silk_to_pcm(vblob)
                if pcm:
                    wav_path = vdir / ("voice_%s.wav" % local_id)
                    with wave.open(str(wav_path), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(24000)
                        wf.writeframes(pcm)
                    media_entries.append({
                        "export_path": str(wav_path.relative_to(out_dir)),
                        "sha256": sha256_file(wav_path), "size": wav_path.stat().st_size,
                        "source": media["silk"], "derived": "silk_v3_decoder(24kHz/16bit/mono)",
                        "conversation": conv_name,
                    })
                    total_written += wav_path.stat().st_size
                    media["wav"] = str(wav_path.relative_to(sdir))
                    if not vms:
                        vms = int(len(pcm) / 2 / 24)
                        media["ms"] = vms
                    stat["voices_exported"] += 1
                else:
                    stat["voices_decode_failed"] += 1
                    gaps["missing_voices"].append(
                        {"seq": seq, "time": ts_str(ct), "sender": sender_name, "ms": vms, "reason": "解码失败"})
            else:
                stat["voices_missing"] += 1
                display = display + "（语音文件不在本机）"
                gaps["missing_voices"].append(
                    {"seq": seq, "time": ts_str(ct), "sender": sender_name, "ms": vms, "reason": "语音数据不在本机"})
        elif kind == "video":
            stat["video"] += 1
            vmeta = parse_video_meta(raw or body)
            vplay = vmeta.get("play") or 0
            vdecl = vmeta.get("length") or 0
            vhash = video_hash_from_packed(packed, video_idx)
            if not vhash:
                for cand in vmeta.get("md5s") or []:
                    if cand in video_idx:
                        vhash = cand
                        break
                if not vhash and vmeta.get("md5s"):
                    vhash = vmeta["md5s"][0]
            vsrcs = video_idx.get(vhash, {}) if vhash else {}
            mp4_src = vsrcs.get("mp4")
            poster_src = vsrcs.get("preview") or vsrcs.get("thumb")
            display = "[视频%s]" % (("%ds" % vplay) if vplay else "")
            media = {"kind": "video", "hash": vhash, "ms": vplay * 1000,
                     "declared_bytes": vdecl}
            vdir = sdir / "media" / "videos"
            vbase = "video_%d_%s" % (seq, (vhash or "x")[:12])
            if mp4_src is not None:
                vdir.mkdir(parents=True, exist_ok=True)
                dst = vdir / (vbase + ".mp4")
                shutil.copy2(str(mp4_src), str(dst))
                vsize = dst.stat().st_size
                media_entries.append({
                    "export_path": str(dst.relative_to(out_dir)),
                    "sha256": sha256_file(dst), "size": vsize,
                    "source": str(mp4_src), "conversation": conv_name,
                })
                total_written += vsize
                media["mp4"] = str(dst.relative_to(sdir)).replace(os.sep, "/")
                media["bytes"] = vsize
                incomplete = bool(vdecl and vsize < vdecl)
                media["incomplete"] = incomplete
                if poster_src is not None:
                    pext = (poster_src.suffix.lower() or ".jpg")
                    pdst = vdir / (vbase + "_poster" + pext)
                    shutil.copy2(str(poster_src), str(pdst))
                    media_entries.append({
                        "export_path": str(pdst.relative_to(out_dir)),
                        "sha256": sha256_file(pdst), "size": pdst.stat().st_size,
                        "source": str(poster_src), "derived": "video_poster",
                        "conversation": conv_name,
                    })
                    total_written += pdst.stat().st_size
                    media["poster"] = str(pdst.relative_to(sdir)).replace(os.sep, "/")
                stat["videos_exported"] += 1
                if incomplete:
                    stat["videos_incomplete"] += 1
                    media["state"] = "incomplete"
                    display += "（文件不完整：本地 %s / 消息声明 %s）" % (
                        human_size(vsize), human_size(vdecl))
                    gaps["incomplete_videos"].append(
                        {"seq": seq, "time": ts_str(ct), "sender": sender_name,
                         "size": vsize, "declared": vdecl, "hash": vhash})
                else:
                    media["state"] = "ok"
            elif poster_src is not None:
                vdir.mkdir(parents=True, exist_ok=True)
                pext = (poster_src.suffix.lower() or ".jpg")
                pdst = vdir / (vbase + "_poster" + pext)
                shutil.copy2(str(poster_src), str(pdst))
                media_entries.append({
                    "export_path": str(pdst.relative_to(out_dir)),
                    "sha256": sha256_file(pdst), "size": pdst.stat().st_size,
                    "source": str(poster_src), "derived": "video_poster",
                    "conversation": conv_name,
                })
                total_written += pdst.stat().st_size
                media["poster"] = str(pdst.relative_to(sdir)).replace(os.sep, "/")
                media["state"] = "thumb_only"
                stat["videos_thumb_only"] += 1
                display += "（视频原件不在本机，仅预览图）"
                gaps["missing_videos"].append(
                    {"seq": seq, "time": ts_str(ct), "sender": sender_name,
                     "hash": vhash, "reason": "仅预览图，视频原件不在本机"})
            else:
                stat["videos_missing"] += 1
                media["state"] = "missing"
                display += "（视频文件不在本机）"
                gaps["missing_videos"].append(
                    {"seq": seq, "time": ts_str(ct), "sender": sender_name,
                     "hash": vhash, "reason": "视频文件不在本机"})
            gaps["videos_metadata_only"] = len(gaps["missing_videos"])
        elif kind == "emoji":
            stat["emoji"] += 1
            display = w._extract_wechat_xml(body, typ) or "[表情]"
            emd5 = ""
            em = re.search(r'\bmd5\s*=\s*["\']([0-9a-fA-F]{32})["\']', raw or body or "")
            if em:
                emd5 = em.group(1).lower()
            media = {"kind": "emoji", "md5": emd5}
            esrc = emoji_idx.get(emd5) if emd5 else None
            if esrc is not None:
                edec = decrypt_emoji(esrc)
                eext, ebytes, enote = convert_emoji(edec, tmpdir)
                if ebytes:
                    edir = sdir / "media" / "emoji"
                    edir.mkdir(parents=True, exist_ok=True)
                    edst = edir / ("emoji_%d_%s.%s" % (seq, emd5[:12], eext))
                    edst.write_bytes(ebytes)
                    derived = "aes128cbc_emoticon"
                    if edec and edec[:4] == b"wxgf":
                        derived += "+wxgf2img(" + eext + ")"
                    media_entries.append({
                        "export_path": str(edst.relative_to(out_dir)),
                        "sha256": sha256_file(edst), "size": edst.stat().st_size,
                        "source": str(esrc), "derived": derived,
                        "conversation": conv_name,
                    })
                    total_written += edst.stat().st_size
                    media["export"] = str(edst.relative_to(sdir)).replace(os.sep, "/")
                    media["bytes"] = edst.stat().st_size
                    media["format"] = eext
                    media["state"] = "ok"
                    stat["emojis_exported"] += 1
                else:
                    stat["emojis_missing"] += 1
                    media["state"] = "failed"
                    display += "（表情转换失败：%s）" % (enote or "未知格式")
                    gaps["missing_emojis"].append(
                        {"seq": seq, "time": ts_str(ct), "sender": sender_name,
                         "md5": emd5, "reason": enote or "转换失败"})
            else:
                stat["emojis_missing"] += 1
                media["state"] = "missing"
                display += "（表情文件不在本机）"
                gaps["missing_emojis"].append(
                    {"seq": seq, "time": ts_str(ct), "sender": sender_name,
                     "md5": emd5, "reason": "表情缓存不在本机"})
        elif kind == "location":
            stat["location"] += 1
            location = parse_location(body) or parse_location(raw)
            if location:
                display = "[位置: %s]" % (location.get("poiname") or location.get("label") or "")
            else:
                display = w._extract_wechat_xml(body, typ) or "[位置]"
        elif kind == "system":
            stat["system"] += 1
            display = w._extract_wechat_xml(raw, typ) or "[系统消息]"
        elif kind == "appmsg":
            mm = re.search(r"<appmsg.*?<type>(\d+)</type>", body, re.S)
            sub = int(mm.group(1)) if mm else 0
            subtype = APPMSG_SUB.get(sub, str(sub))
            display = w._extract_wechat_xml(body, typ) or ("[卡片 %s]" % subtype)
            quote = None
            forward = None
            link = None
            if sub == 19:
                forward = parse_forward(raw, body)
                if forward:
                    stat["forwards"] += 1
                    parts = []
                    for it in forward.get("items") or []:
                        itxt = it.get("text") or ""
                        if it.get("sender"):
                            parts.append("%s: %s" % (it["sender"], itxt))
                        else:
                            parts.append(itxt)
                    display = "[合并转发: %s | %d条] %s" % (
                        forward.get("title") or "聊天记录",
                        len(forward.get("items") or []), " | ".join(parts))
                    export_forward_images(seq, forward, ct)
            if sub not in (6, 19):
                quote = parse_quote(raw, body)
                if quote:
                    qw = quote.get("wxid") or ""
                    if qw.startswith("wxid_") or qw.endswith("@chatroom"):
                        dn = display_name(qw, contacts)
                        if dn and dn != qw:
                            quote["sender"] = dn
                    subtype = "quote"
                    stat["appmsg"] += 1
                    display = "[引用 %s: %s] %s" % (
                        quote.get("sender") or "某人",
                        quote.get("summary") or "", quote.get("text") or "")
            if sub == 5 and not quote:
                link = parse_link(body)
                if link:
                    stat["links"] += 1
                    export_link_thumb(seq, ct, link)
                    display = "[链接] %s%s" % (
                        link.get("title") or "",
                        (" · " + link["source"]) if link.get("source") else "")
            if sub == 33 and not quote:
                miniprogram = parse_miniprogram(body)
                if miniprogram:
                    stat["miniprogram"] += 1
                    display = "[小程序 %s: %s]" % (
                        miniprogram.get("source") or "小程序",
                        miniprogram.get("title") or "小程序")
            if sub in (51, 63, 50, 35) and not quote:
                finder = parse_finder(body)
                if finder:
                    stat["finders"] += 1
                    export_finder_cover(seq, ct, finder)
                    display = finder_display(finder)
            if sub == 6:
                stat["file"] += 1
                kind = "file"
                meta = w._extract_attachment_meta(raw, typ) or {}
                fname = meta.get("filename") or parse_appmsg_title(body) or "未命名文件"
                tbytes = meta.get("total_bytes") or 0
                cands = file_idx.get(fname, [])
                norm_cands = file_norm_idx.get(norm_fname(fname), [])
                pick = None
                # 1) exact name + size  2) same name ignoring " (1)/(2)" suffix + size
                # 3) exact name  4) normalized name
                for pool in (cands, norm_cands):
                    if pick is None:
                        for p, s in pool:
                            if tbytes and s == tbytes:
                                pick = p
                                break
                if pick is None and cands:
                    pick = cands[0][0]
                if pick is None and norm_cands:
                    pick = norm_cands[0][0]
                rel = None
                web_rel = None
                if pick is not None:
                    dest_name = safe_name(fname, 120)
                    dest = sdir / "media" / "files" / dest_name
                    n_i = 1
                    while dest.exists():
                        dest = sdir / "media" / "files" / ("%s_%d%s" % (
                            Path(dest_name).stem, n_i, Path(dest_name).suffix))
                        n_i += 1
                    shutil.copy2(pick, dest)
                    fsha = sha256_file(dest)
                    media_entries.append({
                        "export_path": str(dest.relative_to(out_dir)),
                        "sha256": fsha, "size": dest.stat().st_size,
                        "source": str(pick), "conversation": conv_name,
                    })
                    total_written += dest.stat().st_size
                    rel = str(dest.relative_to(sdir))
                    # ASCII + whitelisted-ext hardlink alias for the web page
                    web_stem = "f%03d_%s" % (
                        seq, hashlib.md5(dest_name.encode("utf-8")).hexdigest()[:6])
                    web_rel = web_alias(sdir, dest, Path("media") / "files_web", web_stem)
                    files_index_rows.append(
                        "\t".join([web_rel, rel, str(seq),
                                   str(local_id if local_id is not None else ""),
                                   str(server_id or ""), dest_name,
                                   str(dest.stat().st_size), fsha]))
                    stat["files_copied"] += 1
                else:
                    stat["files_missing"] += 1
                    gaps["missing_files"].append(
                        {"seq": seq, "time": ts_str(ct), "sender": sender_name,
                         "name": fname, "bytes": tbytes})
                media = {"kind": "file", "name": fname, "bytes": tbytes,
                         "export": web_rel, "export_path": rel}
                display = "[文件: %s]" % fname
            elif sub == 19:
                stat["appmsg"] += 1
            elif not quote:
                stat["appmsg"] += 1
        else:
            stat["other"] += 1
            display = w._extract_wechat_xml(body, typ) or ("[消息类型 %d]" % typ)

        msg = {
            "seq": seq, "local_id": int(local_id) if local_id is not None else None,
            "server_id": str(server_id) if server_id else None,
            "ts": ct, "time": ts_str(ct),
            "kind": kind, "subtype": subtype,
            "sender_wxid": sender, "sender_name": sender_name, "is_self": is_self,
            "text": display,
        }
        if media:
            msg["media"] = media
        if quote:
            msg["quote"] = quote
        if forward:
            msg["forward"] = forward
        if link:
            msg["link"] = link
        if location:
            msg["location"] = location
        if miniprogram:
            msg["miniprogram"] = miniprogram
        if finder:
            msg["finder"] = finder
        if raw and raw != display:
            msg["raw"] = raw
        messages.append(msg)

        # --- html node ---
        day = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m-%d")
        if day != last_shown_day:
            html_parts.append('<div class="dayline">%s</div>' % day)
            last_shown_day = day
        if kind == "system":
            html_parts.append('<div class="sys">%s</div>' % esc(display).replace("\n", "<br>"))
            continue
        cls = "m self" if is_self else "m"
        attr = (' id="m%d" data-seq="%d" data-local="%s" data-server="%s" data-ts="%d"'
                % (seq, seq, local_id, server_id or "", ct))
        head = '<div class="hd"><span class="who">%s</span> · %s · #%d</div>' % (
            esc(sender_name), esc(ts_str(ct)), seq)
        bubble = ""
        if kind == "image" and media and media.get("decoded"):
            cap = ('<div class="mcap">缩略图（原图缺失，已解密缩略图）</div>'
                   if media.get("decoded_from") == "thumb" else "")
            bubble = ('<div class="bubble media"><a href="%s" target="_blank">'
                      '<img src="%s" alt="图片" loading="lazy"></a>%s</div>'
                      % (esc(media["decoded"]), esc(media["decoded"]), cap))
        elif kind == "image" and media and media.get("raw"):
            raw_dl = web_alias(sdir, sdir / media["raw"], Path("media") / "images_raw",
                               Path(media["raw"]).stem + "_dl")
            raw_name = Path(media["raw"]).name
            bubble = ('<div class="bubble media miss">🖼 图片（未解出，原图 .dat 可下载）'
                      '<a href="%s" data-file="%s" download="%s" data-name="%s">下载原始 .dat</a></div>'
                      % (esc(raw_dl), esc(media["raw"]), esc(raw_name), esc(raw_name)))
        elif kind == "voice" and media and media.get("wav"):
            dur = (media.get("ms") or 0) / 1000.0
            durtxt = ("%.1fs" % dur) if dur < 10 else ("%ds" % round(dur))
            links = ('<a class="vdl" href="%s" data-file="%s" download="%s" data-name="%s">WAV</a>'
                     % (esc(media["wav"]), esc(media["wav"]), esc(Path(media["wav"]).name),
                        esc(Path(media["wav"]).name)))
            if media.get("silk"):
                silk_dl = media.get("silk_dl") or media["silk"]
                silk_name = Path(media["silk"]).name
                links += ('<a class="vdl" href="%s" data-file="%s" download="%s" data-name="%s">SILK</a>'
                          % (esc(silk_dl), esc(media["silk"]), esc(silk_name), esc(silk_name)))
            bubble = ('<div class="bubble voice"><audio controls preload="metadata" src="%s"></audio>'
                      '<span class="vdur">%s</span>%s</div>'
                      % (esc(media["wav"]), esc(durtxt), links))
        elif kind == "file" and media:
            if media.get("export"):
                bubble = ('<div class="bubble file"><a class="flink" href="%s" data-file="%s" '
                          'download="%s" data-name="%s" title="点击下载原件">📄 %s</a>'
                          '<span class="fsize">%s</span></div>'
                          % (esc(media["export"]), esc(media.get("export_path") or media["export"]),
                             esc(media["name"]), esc(media["name"]),
                             esc(media["name"]), esc(human_size(media.get("bytes") or 0))))
            else:
                bubble = ('<div class="bubble file miss">📄 %s（源文件不在本机）</div>'
                          % esc(media.get("name") or "文件"))
        elif kind == "video" and media and media.get("mp4"):
            dur = (media.get("ms") or 0) / 1000.0
            durtxt = ("%.1fs" % dur) if dur < 10 else ("%ds" % round(dur))
            poster = (' poster="%s"' % esc(media["poster"])) if media.get("poster") else ""
            cap = "视频 %s · %s" % (durtxt, human_size(media.get("bytes") or 0))
            if media.get("incomplete"):
                cap += ' · <span class="vwarn" title="本地文件字节数小于消息声明的 length，疑似微信未下载完">文件不完整</span>'
            mp4_name = "video_%d.mp4" % seq
            bubble = ('<div class="bubble media video">'
                      '<video controls preload="metadata" playsinline%s src="%s"></video>'
                      '<div class="mcap">%s · <a class="vdl" href="%s" data-file="%s" download="%s" data-name="%s">下载 MP4</a></div>'
                      '</div>'
                      % (poster, esc(media["mp4"]), cap,
                         esc(media["mp4"]), esc(media["mp4"]),
                         esc(mp4_name), esc(mp4_name)))
        elif kind == "emoji" and media and media.get("export"):
            bubble = ('<div class="bubble emoji"><a href="%s" target="_blank">'
                      '<img src="%s" alt="表情" loading="lazy"></a></div>'
                      % (esc(media["export"]), esc(media["export"])))
        elif kind == "video" and media and media.get("poster"):
            bubble = ('<div class="bubble media video-miss"><a href="%s" target="_blank">'
                      '<img src="%s" alt="视频预览" loading="lazy"></a>'
                      '<div class="mcap">视频 · 原件不在本机（仅预览图）</div></div>'
                      % (esc(media["poster"]), esc(media["poster"])))
        elif location and kind == "location":
            bubble = render_location_bubble(location)
        elif miniprogram:
            bubble = render_miniprogram_bubble(miniprogram)
        elif finder:
            bubble = render_finder_bubble(finder, render_rich_text)
        elif link:
            lurl = link.get("url") or ""
            safe_url = lurl if LINK_URL_RE.match(lurl) else ""
            lk_title = render_rich_text(link.get("title") or "")
            lk_desc = render_rich_text(link.get("desc") or "") if link.get("desc") else ""
            lk_thumb = ""
            if link.get("thumb"):
                lk_thumb = ('<img class="lk-thumb" src="%s" alt="链接缩略图" loading="lazy">'
                            % esc(link["thumb"]))
            foot_src = link.get("source") or ""
            if not foot_src and lurl:
                mhost = re.match(r"^https?://([^/]+)", lurl, re.I)
                foot_src = mhost.group(1) if mhost else lurl
            lk_foot = ""
            if foot_src or lk_thumb:
                lk_foot = '<div class="lk-foot"><span class="lk-src">%s</span>%s</div>' % (
                    esc(foot_src), lk_thumb)
            lk_body = '<div class="lk-title">%s</div>%s%s' % (
                lk_title, ('<div class="lk-desc">%s</div>' % lk_desc) if lk_desc else "", lk_foot)
            if safe_url:
                bubble = ('<div class="bubble link"><a class="lk" href="%s" target="_blank" '
                          'rel="noopener noreferrer" title="%s">%s</a></div>'
                          % (esc(safe_url), esc(lurl), lk_body))
            else:
                bubble = '<div class="bubble link"><div class="lk">%s</div></div>' % lk_body
        elif forward:
            frows = []
            for it in forward.get("items") or []:
                who = it.get("sender") or ""
                tm = it.get("time") or ""
                hd = ""
                if who or tm:
                    hd = ('<div class="fwdhd"><span class="fwdwho">%s</span>'
                          '<span class="fwdtm">%s</span></div>' % (esc(who), esc(tm)))
                img_html = ""
                fim = it.get("image") or {}
                if fim.get("thumb"):
                    fsrc = fim["thumb"]
                    fhref = fim.get("full") or fsrc
                    img_html = ('<a href="%s" target="_blank"><img class="fwdimg" src="%s" '
                                'alt="图片" loading="lazy"></a>' % (esc(fhref), esc(fsrc)))
                    if fim.get("thumb_only"):
                        img_html += '<div class="fwdimgcap">本机仅缓存了缩略图/预览图</div>'
                fct = img_html if img_html else render_rich_text(it.get("text") or "")
                frows.append('<div class="fwditem">%s<div class="fwdct">%s</div></div>'
                             % (hd, fct))
            bubble = ('<div class="bubble fwd"><details open>'
                      '<summary><span class="fwdt">%s</span>'
                      '<span class="fwdc">%d 条聊天记录 · 点击展开/收起</span></summary>'
                      '<div class="fwdlist">%s</div></details></div>'
                      % (esc(forward.get("title") or "聊天记录"),
                         len(forward.get("items") or []), "".join(frows)))
        elif quote:
            qthumb = ""
            if quote.get("img_md5"):
                qc = sorted((sdir / "media" / "images").glob(quote["img_md5"] + ".*"))
                if qc:
                    qrel = esc(str(qc[0].relative_to(sdir)))
                    qthumb = ('<a href="%s" target="_blank"><img class="qthumb" src="%s"'
                              ' alt="引用图片" loading="lazy"></a>' % (qrel, qrel))
            qsvr = str(quote.get("svrid") or "")
            qtarget = svr2seq.get(qsvr) if qsvr else None
            if qtarget:
                quote["target_seq"] = qtarget
                qwho = ('%s<span class="qjump" title="点击跳转到被引用的原消息 #%d">跳至 #%d</span>'
                        % (esc(quote.get("sender") or "某人"), qtarget, qtarget))
                qattr = ' data-qtarget="%d" title="点击跳转到被引用的原消息 #%d"' % (qtarget, qtarget)
                qcls = "quote qlink"
            else:
                qwho = '%s%s' % (esc(quote.get("sender") or "某人"),
                                 '<span class="qmiss">原消息不在归档</span>' if qsvr else '')
                qattr = ""
                qcls = "quote"
            bubble = ('<div class="bubble q"><div class="%s"%s><div class="qwho">%s</div>'
                      '<div class="qsum">%s</div>%s</div><div class="qtext">%s</div></div>'
                      % (qcls, qattr, qwho,
                         render_rich_text(quote.get("summary") or ""), qthumb,
                         render_rich_text(quote.get("text") or "")))
        else:
            bubble = '<div class="bubble">%s</div>' % render_rich_text(display)
        rawbtn = ""
        rawbox = ""
        if raw and raw != display:
            rawbtn = '<span class="rawbtn" title="查看解密后的原始消息体">源</span>'
            rawbox = '<div class="rawbox">%s</div>' % esc(raw[:4000])
        html_parts.append('<div class="%s"%s>%s%s%s</div>' % (cls, attr, head, bubble, rawbox))
        if rawbtn:
            html_parts[-1] = html_parts[-1].replace("</div><div class=\"bubble", rawbtn + "</div><div class=\"bubble", 1)

    kind_label = "群聊" if cid.endswith("@chatroom") else "单聊"
    subtitle = ("%s · %d 条消息 · %s ~ %s · 图片 %d（可看 %d）· 语音 %d（可听 %d）· 视频 %d（可看 %d）· 表情 %d（可看 %d）· 文本表情 %d 处 · 合并转发 %d（内层图片 %d）· 链接 %d（缩略图 %d）· 位置 %d · 小程序 %d · 视频号 %d（封面 %d）· 文件 %d · 导出 %s"
                % (kind_label, len(messages), ts_str(first_ts), ts_str(last_ts),
                   stat["image"], stat["images_decoded"], stat["voice"],
                   stat["voices_exported"], stat["video"], stat["videos_exported"],
                   stat["emoji"], stat["emojis_exported"], stat.get("text_emojis", 0),
                   stat.get("forwards", 0), stat.get("forward_images", 0),
                   stat.get("links", 0), stat.get("link_thumbs", 0),
                   stat.get("location", 0), stat.get("miniprogram", 0),
                   stat.get("finders", 0), stat.get("finder_thumbs", 0),
                   stat["file"], export_date))
    if months:
        subtitle += " · 备份年月 %s（原会话 %d 条，筛出 %d 条）" % (
            month_filter_label(months), source_rows_n, len(messages))
    page = html_page(conv_name, subtitle, "\n".join(html_parts))
    (sdir / "chat.html").write_text(page, encoding="utf-8")
    (sdir / "media" / "files_web" / "_files_index.tsv").write_text(
        "\n".join(files_index_rows) + "\n", encoding="utf-8")

    payload = {
        "schema": "wechat-archive.conversation.v1",
        "account": ACCOUNT,
        "conversation_id": cid,
        "conversation_name": conv_name,
        "conversation_type": kind_label,
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "message_count": len(messages),
        "time_range": {"first": ts_str(first_ts), "last": ts_str(last_ts)},
        "stats": stat,
        "messages": messages,
    }
    if months:
        payload["month_filter"] = {
            "months": months,
            "label": month_filter_label(months),
            "source_messages": source_rows_n,
        }
    (sdir / "messages.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    # sidecar：本会话的媒体来源条目（续跑时不必重导也能重建 manifest）
    (sdir / "media_manifest.json").write_text(
        json.dumps(media_entries, ensure_ascii=False), encoding="utf-8")

    record = {
        "idx": idx, "name": conv_name, "cid": cid, "dir": sdir.name,
        "kind": kind_label, "messages": len(messages),
        "first": ts_str(first_ts), "last": ts_str(last_ts),
        "stat": stat, "gaps": gaps,
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    if months:
        record["month_filter"] = months
        record["source_messages"] = source_rows_n
    return record, media_entries, total_written


# ---------------------------------------------------------------- 归档收尾

def build_gaps_md(sessions, export_date):
    lines = ["# 导出缺口报告（%s）" % export_date, "",
             "以下内容在微信里存在，但本机没有原件/只拿到缩略图/只有元数据。",
             "需要补全时：在电脑微信里点开对应消息触发下载，然后重新导出（已导出的会话会跳过，需用 `--force` 或删除对应会话目录后重导）。", ""]
    total = {"thumb": 0, "files": 0, "voices": 0, "videos": 0, "vincomplete": 0, "emojis": 0}
    for s in sessions:
        g = s.get("gaps") or {}
        th = g.get("thumb_only_images") or []
        mf = g.get("missing_files") or []
        mv = g.get("missing_voices") or []
        mvid = g.get("missing_videos") or []
        vin = g.get("incomplete_videos") or []
        mem = g.get("missing_emojis") or []
        legacy_v = g.get("videos_metadata_only") or 0
        miss_n = max(len(mvid), legacy_v if not mvid else 0)
        total["thumb"] += len(th)
        total["files"] += len(mf)
        total["voices"] += len(mv)
        total["videos"] += miss_n
        total["vincomplete"] += len(vin)
        total["emojis"] += len(mem)
        if not (th or mf or mv or miss_n or vin or mem):
            continue
        lines.append("## %s %s（%s 条消息）" % (s["dir"], s["name"], s["messages"]))
        if mf:
            lines.append("- 缺原件文件 %d 个：" % len(mf))
            for x in mf:
                lines.append("  - #%s %s %s `%s`（%s）" % (
                    x.get("seq"), x.get("time"), x.get("sender"), x.get("name"), human_size(x.get("bytes") or 0)))
        if th:
            lines.append("- 仅缩略图图片 %d 张：" % len(th))
            for x in th:
                lines.append("  - #%s %s %s md5:%s" % (x.get("seq"), x.get("time"), x.get("sender"), x.get("md5")))
        if mv:
            lines.append("- 缺语音 %d 条：" % len(mv))
            for x in mv:
                lines.append("  - #%s %s %s（%s）" % (x.get("seq"), x.get("time"), x.get("sender"), x.get("reason")))
        if mvid:
            lines.append("- 缺视频原件 %d 条：" % len(mvid))
            for x in mvid:
                lines.append("  - #%s %s %s（%s）hash:%s" % (
                    x.get("seq"), x.get("time"), x.get("sender"), x.get("reason"), x.get("hash") or ""))
        elif legacy_v:
            lines.append("- 视频 %d 条：仅消息元数据（本机不保存视频文件）" % legacy_v)
        if vin:
            lines.append("- 视频文件不完整 %d 条（已导出，本地文件小于消息声明的字节数）：" % len(vin))
            for x in vin:
                lines.append("  - #%s %s %s（本地 %s / 声明 %s）hash:%s" % (
                    x.get("seq"), x.get("time"), x.get("sender"),
                    human_size(x.get("size") or 0), human_size(x.get("declared") or 0),
                    x.get("hash") or ""))
        if mem:
            lines.append("- 缺表情 %d 个：" % len(mem))
            for x in mem:
                lines.append("  - #%s %s %s（%s）md5:%s" % (
                    x.get("seq"), x.get("time"), x.get("sender"),
                    x.get("reason"), x.get("md5") or ""))
        lines.append("")
    head = ["# 导出缺口报告（%s）" % export_date, "",
            "合计：仅缩略图图片 %d 张、缺原件文件 %d 个、缺语音 %d 条、缺视频原件 %d 条、视频文件不完整 %d 条、缺表情 %d 个。" % (
                total["thumb"], total["files"], total["voices"], total["videos"], total["vincomplete"], total["emojis"]), ""]
    return "\n".join(head + lines[4:]) if len(lines) > 4 else "\n".join(head + ["（无缺口）", ""])


def write_archives(out_dir, sessions, media_entries, export_date, log=_noop):
    out_dir = Path(out_dir)
    mf_labels = sorted({month_filter_label(s.get("month_filter")) for s in sessions if s.get("month_filter")})
    # ---- index.html ----
    cards = []
    for s in sessions:
        st = s["stat"]
        thumb_txt = ("（仅缩略图 %d）" % st["images_thumb_only"]) if st.get("images_thumb_only") else ""
        mf = month_filter_label(s.get("month_filter"))
        mftxt = (" · 备份年月 %s（原会话 %s 条，筛出 %d 条）" % (
            mf, s.get("source_messages", "?"), s["messages"])) if mf else ""
        cards.append(
            '<a class="card" href="%s/chat.html"><div class="nm">%s</div>'
            '<div class="meta">%s · %d 条消息 · %s ~ %s%s</div>'
            '<div class="meta">图片 %d（可预览 %d%s）· 语音 %d（可播放 %d，缺原件 %d）· 视频 %d（可看 %d）· 表情 %d（可看 %d）· 文件 %d（原件 %d）</div>'
            '<div class="meta">messages.json · media/ · manifest.sha256</div></a>' % (
                esc(s["dir"]), esc(s["name"]), s["kind"], s["messages"],
                esc(s["first"]), esc(s["last"]), esc(mftxt),
                st["image"], st["images_decoded"], thumb_txt,
                st["voice"], st["voices_exported"], st["voices_missing"],
                st["video"], st.get("videos_exported", 0),
                st.get("emoji", 0), st.get("emojis_exported", 0),
                st["file"], st["files_copied"]))
    index_page = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信会话归档（%s）</title>
<style>
body{margin:0;background:#f3f3f3;font:14px/1.6 -apple-system,"PingFang SC",Arial,sans-serif;color:#222}
.wrap{max-width:820px;margin:0 auto;padding:28px 16px 60px}
h1{font-size:20px;margin:0 0 6px}
.sub{color:#777;font-size:12.5px;margin-bottom:18px}
.card{display:block;background:#fff;border-radius:12px;padding:14px 16px;margin:10px 0;text-decoration:none;color:inherit;box-shadow:0 1px 3px rgba(0,0,0,.06);transition:box-shadow .15s}
.card:hover{box-shadow:0 3px 10px rgba(0,0,0,.12)}
.card .nm{font-size:16px;font-weight:600;margin-bottom:4px;color:#0b7d4b}
.card .meta{font-size:12.5px;color:#777}
.note{margin-top:22px;font-size:12.5px;color:#777;line-height:1.8}
</style></head><body><div class="wrap">
<h1>微信会话归档 · %s</h1>
<div class="sub">账号 %s · 共 %d 个会话%s · 只读导出，原微信数据未改动</div>
%s
<div class="note">
每个会话目录：<b>chat.html</b>（可浏览、可搜索，图片可点开放大，语音可直接播放）· <b>messages.json</b>（全量结构化消息，含 local_id / server_id / 原始消息体 raw）· <b>media/</b>（images/ 解密图、images_raw/ 加密原图、voice/ 语音 wav+silk、files/ 文件原件（中文原名）、files_web/ 页面下载用的 ASCII 硬链接别名）· <b>manifest.json</b> + <b>manifest.sha256</b>（文件校验与来源）。<br>
校验：<code>cd %s && shasum -a 256 -c manifest.sha256</code>
</div></div></body></html>""" % (
        export_date, export_date, ACCOUNT, len(sessions),
        (" · 按备份年月筛选：" + "、".join(mf_labels)) if mf_labels else "",
        "\n".join(cards), esc(out_dir.name))
    (out_dir / "index.html").write_text(index_page, encoding="utf-8")

    # ---- README.md ----
    readme = ["# 微信会话归档（%s）" % export_date, "",
              "账号：%s；会话 %d 个；只读导出，未改动微信数据。" % (ACCOUNT, len(sessions)), "",
              "- `index.html` 总入口；每个会话目录下 `chat.html` 可浏览、搜索。",
              "- `gaps.md`：缺口报告（仅缩略图图片、缺原件文件、缺语音、缺视频原件、视频文件不完整、缺表情）。",
              "- `messages.json`：全量消息（seq/local_id/server_id/ts/kind/sender/text/raw/media）。",
              "- `media/images/`：已解密图片（V2: AES-128-ECB + XOR；wxgf 为 HEVC 静图，经 HEVC 解码工具转 JPEG：macOS 用 VideoToolbox，Windows 用 ffmpeg）。",
              "- `media/images_raw/`：微信原始加密图片 .dat（原样保留，可作溯源底账）。",
              "- `media/voice/`：语音，`.wav`（24kHz/16bit/单声道，可直接播放）与原始 `.silk`（SILK_V3，来自 media_0.db VoiceInfo）。",
              "- `media/videos/`：视频原件 `video_<seq>_<hash>.mp4`（来自 msg/video/<YYYY-MM>/<hash>.mp4，原样复制）与 `*_poster.jpg` 预览图；本地文件小于消息声明字节数时在页面标注“文件不完整”。",
              "- `media/emoji/`：表情 `emoji_<seq>_<md5>.gif|jpg|png`（来自 cache/<YYYY-MM>/Emoticon/<xx>/<md5>，AES-128-CBC 解密；wxgf 为 HEVC 动图容器，单帧转 JPEG、多帧转动画 GIF）。",
              "- `media/wxemoji/`：文本消息里的微信内置小黄脸表情（`[微笑]`/`[抱拳]`/`[OK]` 等标记）还原成的 128×128 PNG（`e_<hash8>.png`，来源 `wxarchive/assets/wxemoji/`，github.com/LinYanZhi/wechat-emoji）；`messages.json` 的 `text` 仍保留原始 `[名称]` 文本。",
              "- 合并转发（appmsg type=19）：解析 `recorditem` 内层记录为本页可展开卡片（发送人/时间/内容/图片），`messages.json` 的 `forward` 字段保存解析结果；内层图片从 `msg/attach/<convhash>/<YYYY-MM>/Rec/<recid>/Img/<项序号>[_t]`（V2 加密）解密到 `media/forward/fwd_<seq>_<项序号>.jpg`（原图）与 `*_t.jpg`（缩略图），页面直接显示缩略图、点击看原图；本机无缓存时仍显示 `[图片]` 摘要。内层语音/视频原件不在本机，仅展示摘要。",
              "- 链接/分享卡片（appmsg type=5）：解析 title/des/url/sourcedisplayname，页面渲染为卡片（标题、摘要、来源、缩略图，点击新标签打开链接）；缩略图取 `cache/<YYYY-MM>/Message/<convhash>/Thumb/<local_id>_<create_time>_thumb.jpg` 复制到 `media/links/link_<seq>_<md5前8>.jpg`；`messages.json` 的 `link` 字段保存解析结果。",
              "- 视频号（appmsg type=51 动态 / 63 直播 / 50 名片 / 35 旧卡片）：解析 finderFeed（nickname 作者、desc 文案、bizNickname 认证主体、mediaList 首项封面与时长、媒体直链 `<url>`）/ finderLive / findernamecard，页面渲染为视频号卡片（封面 + 文案 + 底部「视频号」标记、作者名与打开入口；无缓存封面时显示示意封面）；封面取 `cache/<YYYY-MM>/Message/<convhash>/Thumb/<local_id>_<create_time>_thumb.jpg` 复制到 `media/finders/finder_<seq>_<md5前8>.jpg`；`messages.json` 的 `finder` 字段保存解析结果（51 视频/35 旧卡片的 `url` 为 CDN 直链，占位升级链接不入库；另含 `feed_type`/`media_type`/`duration`/`object_id`/`username`，原文见 raw）。视频号视频/图集微信不保存到本地，只有这条直链可打开（token 约 1~2 天过期）：卡片有直链时整张可点击，页面脚本先 HEAD 探测——仍有效则在浏览器新标签播放，已过期（CDN 返回 400）则提示回微信查看原消息；图集有首图时可打开首图，直播/名片/无直链卡片标注「需在微信查看」，点击给出提示。",
              "- 位置消息（type=48）：解析 `<location x y label poiname poiCategoryTips poiBusinessHour poiPhone poiPriceTips .../>`，页面渲染为位置卡片（地点名、地址、分类/营业时间/电话/人均等标签、离线示意图、坐标及「地图 ↗」外链）；`messages.json` 的 `location` 字段保存解析结果（x=纬度 lat、y=经度 lng）。",
              "- 小程序卡片（appmsg type=33）：解析 title/sourcedisplayname/weappinfo（appid、version、pagepath、weappiconurl）/appattach（封面 md5、尺寸）/shareId，页面渲染为微信风格小程序卡片（标题、示意封面、「小程序」标记与来源名，离线可用；卡片封面缩略图仅存于微信客户端，不随归档导出）；整张卡片可点击打开：优先取 pagepath 参数中内嵌的 H5 链接（`web_url`，新标签页打开，如全景 `url=`、问卷星 `checkLink=`），否则用 `appid` + `pagepath` 拼出的微信明文 URL Scheme（`scheme`：`weixin://dl/business/?appid=...&path=...&query=...&env_version=release`）调用微信打开小程序；`messages.json` 的 `miniprogram` 字段保存解析结果（waerrpage 占位链接不入库，原文见 raw）。",
              "- `media/files/`：聊天中发送的原始文件（保留中文原名）。",
              "- `media/files_web/`：原件的 ASCII 硬链接别名（页面下载用）；`_files_index.tsv` 记录映射。",
              "- `manifest.json` / `manifest.sha256`：导出文件哈希及来源路径。",
              ]
    if mf_labels:
        readme.append("- 备份年月筛选：%s；仅导出所选年月内的消息，`messages.json` 的 `month_filter` 记录筛选条件与原会话总条数。" % "、".join(mf_labels))
    readme += ["", "## 会话清单", ""]
    for s in sessions:
        mf = month_filter_label(s.get("month_filter"))
        readme.append("- %s / %s：%d 条消息（%s ~ %s）%s" % (
            s["dir"], s["name"], s["messages"], s["first"], s["last"],
            ("（仅备份年月 %s）" % mf) if mf else ""))
    readme += ["", "## 校验", "", "```", "cd %s && shasum -a 256 -c manifest.sha256" % out_dir.name, "```", ""]
    (out_dir / "README.md").write_text("\n".join(readme), encoding="utf-8")

    # ---- gaps.md ----
    (out_dir / "gaps.md").write_text(build_gaps_md(sessions, export_date), encoding="utf-8")

    # ---- manifests ----
    skip_names = ("manifest.sha256", "manifest.json", "state.json")
    all_files = []
    for p in sorted(out_dir.rglob("*")):
        if p.is_file() and p.name not in skip_names:
            all_files.append(p)
    lines = []
    file_entries = []
    for p in all_files:
        rel = str(p.relative_to(out_dir))
        hsh = sha256_file(p)
        lines.append("%s  %s" % (hsh, rel))
        file_entries.append({"path": rel, "sha256": hsh, "size": p.stat().st_size})
    (out_dir / "manifest.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    uin_note = ""
    try:
        uin_s = runtime.find_uin(ACCOUNT)
        if uin_s.isdigit():
            uin_note = " (uin=%s, wxid=%s)，xor=uin&0xFF=0x%02x" % (uin_s, SELF_WXID, int(uin_s) & 0xFF)
    except Exception:
        uin_note = ""
    if not uin_note:
        uin_note = " (uin=?, wxid=%s)" % SELF_WXID
    mj = {
        "schema": "wechat-archive.manifest.v1",
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "account": ACCOUNT,
        "source_root": str(ACC_DIR),
        "sessions": sessions,
        "media_sources": media_entries,
        "files": file_entries,
        "notes": [
            "images: V2 key = md5(str(uin)+wxid)[:16]" + uin_note + "；wxgf 为 HEVC 静图，由 HEVC 解码工具（macOS VideoToolbox / Windows ffmpeg）转 JPEG；images_raw 保留加密 .dat 原件",
            "voice: 来自 db_storage/message/media_0.db VoiceInfo.voice_data（SILK_V3），解码为 24kHz/16bit/mono WAV，同时保留 .silk；VoiceInfo 缺行的语音标为“语音文件不在本机”",
            "video: 消息 packed_info_data 内的 32 位 hex 即 msg/video/<YYYY-MM>/<hash>.mp4 文件名；原件原样复制到 media/videos/，预览图取同 hash 的 .jpg（无则 _thumb.jpg）；本地字节数 < 消息 length 时标 incomplete 并在页面提示“文件不完整”",
            "emoji: 消息 XML 的 md5 对应 cache/<YYYY-MM>/Emoticon/<xx>/<md5>；文件用 AES-128-CBC（key=IV=md5(f\"{uin}{wxid}EMOTICON\")，PKCS7）解密；解密后 wxgf 为 HEVC 动图容器，由 HEVC 解码工具（macOS VideoToolbox / Windows ffmpeg）转 JPEG/动画 GIF",
            "text_emoji: 文本里的 [微笑]/[抱拳]/[OK] 等是微信内置小黄脸表情标记，导出时映射为 wxarchive/assets/wxemoji/<名称>.png（128x128，来自 github.com/LinYanZhi/wechat-emoji）并复制到 media/wxemoji/e_<hash8>.png；messages.json 的 text 保留原始 [名称] 文本",
            "forward: 合并转发（appmsg type=19）解析 recorditem 内层 XML：datalist/dataitem 的 datatype 1文本 2图片 3语音 4视频 5链接 6位置 8文件，页面渲染为可展开卡片；内层图片解密自 msg/attach/<convhash>/<YYYY-MM>/Rec/<recid>/Img/<项序号>（原图）与 <项序号>_t（缩略图）（V2 加密，解密后大小 = 声明 datasize/thumbsize），按文件序号⊆图片项下标且同月/尺寸匹配确定归属；内层语音/视频原件不在本机、仅展示摘要；messages.json 的 forward 字段保存解析结果（图片项含 image.thumb/image.full）",
            "link: 链接/分享卡片（appmsg type=5）解析 title/des/url/sourcedisplayname 渲染为卡片；缩略图取 cache/<YYYY-MM>/Message/<convhash>/Thumb/<local_id>_<create_time>_thumb.jpg（明文 JPEG）复制到 media/links/；messages.json 的 link 字段保存解析结果",
            "finder: 视频号（appmsg type=51 动态 / 63 直播 / 50 名片 / 35 旧卡片）解析 nickname/desc/bizNickname/封面/时长与 51 媒体直链 <url>（占位升级链接不入库），页面渲染为视频号卡片（封面 + 文案 + 作者栏 + 打开入口）；有直链时整张卡片可点击，点击先 HEAD 探测直链是否仍有效：有效则新标签播放，过期（约 2 天）提示回微信查看原消息，无直链卡片标注「需在微信查看」；封面取 cache/<YYYY-MM>/Message/<convhash>/Thumb/<local_id>_<create_time>_thumb.jpg 复制到 media/finders/；messages.json 的 finder 字段保存解析结果（含 url）",
            "location: 位置消息（type=48）解析 <location .../> 渲染为卡片（poiname/label/poiCategoryTips/poiBusinessHour/poiPhone/poiPriceTips 等），页面离线示意图 + 坐标 + 地图外链；messages.json 的 location 字段保存解析结果（x=纬度 lat、y=经度 lng）",
            "miniprogram: 小程序卡片（appmsg type=33）解析 title/sourcedisplayname/weappinfo（appid/version/pagepath/weappiconurl）/appattach 封面信息，页面渲染为可点击卡片（标题 + 离线示意封面 + 小程序标记 + 来源）；优先以 pagepath 内嵌 H5 链接（web_url）在浏览器打开，否则用微信明文 URL Scheme（scheme，weixin://dl/business/?appid=...&path=...&query=...）打开小程序；messages.json 的 miniprogram 字段保存解析结果",
        ],
    }
    if mf_labels:
        mj["notes"].append(
            "month_filter: 按备份年月筛选导出（%s）；仅保留 create_time 落在所选年月（本机时区）内的消息，seq 按筛选后重新编号，messages.json 的 month_filter 记录所选月份与原会话总条数" % "、".join(mf_labels))
    (out_dir / "manifest.json").write_text(
        json.dumps(mj, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(all_files)


# ---------------------------------------------------------------- 多会话导出（带续跑/进度）

def _atomic_json(path, obj):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(path))


def export_convs(convs, out_dir, resume=True, log=_noop, progress=_noop, cancelled=None, months=None):
    """导出若干会话 [(idx, name, cid)] 到 out_dir。

    months：只导出给定 'YYYY-MM' 列表内的消息（None/空 = 全部）；所选年月无消息的会话跳过。
    resume=True：已有 state.json 的会话若目录完整且年月条件一致则跳过，只补新会话/失败会话；
                 若年月条件与上次不同，则清掉该会话旧目录后按当前条件重导；
    resume=False：清空 out_dir 后全新导出。
    progress(evt)：事件回调（见各 progress({...}) 调用）。
    cancelled()：返回 True 时当前会话结束后停止。
    """
    out_dir = Path(out_dir)
    months = normalize_months(months)
    if out_dir.exists() and not resume:
        for sub in out_dir.iterdir():
            if sub.is_dir():
                shutil.rmtree(sub)
            else:
                sub.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)
    export_date = datetime.date.today().isoformat()
    state_path = out_dir / "state.json"
    state = {"schema": "wechat-archive.state.v1", "out_dir": str(out_dir),
             "sessions": {}, "failed": {}, "month_filter": months}
    if resume and state_path.exists():
        try:
            old = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(old.get("sessions"), dict):
                state["sessions"] = old["sessions"]
            state["started_at"] = old.get("started_at")
        except Exception:
            pass
    state["started_at"] = state.get("started_at") or datetime.datetime.now().isoformat(timespec="seconds")
    state["completed"] = False
    state["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")

    total = len(convs)
    progress({"type": "start", "total": total})
    order_dirs = []
    written_total = 0

    tmpdir = tempfile.mkdtemp(prefix="ck-exp-")
    shard_info = []
    try:
        msg_dbs, con_db, media_db = load_dbs(tmpdir, log=log)
        init_image_keys(log=log)
        voice_idx = load_voice_index(media_db)
        contacts = build_contacts(con_db)
        shard_info = open_shards(msg_dbs)

        # global file index (filename -> [(path,size)])
        file_idx = {}
        file_norm_idx = {}
        for p in (MSG_DIR / "file").rglob("*"):
            if p.is_file() and p.name != ".DS_Store":
                file_idx.setdefault(p.name, []).append((p, p.stat().st_size))
                file_norm_idx.setdefault(norm_fname(p.name), []).append((p, p.stat().st_size))

        ctx = type("Ctx", (), {})()
        ctx.tmpdir = tmpdir
        ctx.voice_idx = voice_idx
        ctx.contacts = contacts
        ctx.shard_info = shard_info
        ctx.file_idx = file_idx
        ctx.file_norm_idx = file_norm_idx
        ctx.video_idx = load_video_index()
        ctx.emoji_idx = load_emoji_index()

        skipped_no_msg = []
        done_now = 0
        for i, conv in enumerate(convs):
            idx, conv_name, cid = conv
            dname = conv_dir_name(idx, conv_name)
            order_dirs.append(dname)
            if cancelled and cancelled():
                log("已取消（第 %d / %d 个会话前停止）" % (i + 1, total))
                break
            rec = state["sessions"].get(dname)
            if (resume and rec and rec.get("cid") == cid
                    and rec.get("month_filter") == months
                    and (out_dir / dname / "messages.json").exists()
                    and (out_dir / dname / "chat.html").exists()):
                log("跳过（已导出）%s %s" % (idx, conv_name))
                progress({"type": "session", "event": "skip", "idx": idx, "name": conv_name,
                          "done": i + 1, "total": total})
                continue
            if (resume and rec is not None and rec.get("cid") == cid
                    and (out_dir / dname).exists()):
                # 同目录已有该会话的旧归档，但备份年月条件不同 → 清掉旧目录后按当前条件重导
                log("重导（备份年月已变更：%s → %s）%s %s" % (
                    month_filter_label(rec.get("month_filter")) or "全部",
                    month_filter_label(months) or "全部", idx, conv_name))
                shutil.rmtree(out_dir / dname, ignore_errors=True)
                state["sessions"].pop(dname, None)
            progress({"type": "session", "event": "start", "idx": idx, "name": conv_name,
                      "done": i, "total": total})
            try:
                res = export_one(conv, out_dir, ctx, export_date, months=months)
            except Exception as e:  # 单会话失败不拖垮整批
                import traceback
                log("失败 %s %s: %s" % (idx, conv_name, e))
                for ln in traceback.format_exc().splitlines()[-6:]:
                    log("    " + ln)
                state["failed"][dname] = {"idx": idx, "name": conv_name, "error": str(e)}
                _atomic_json(state_path, state)
                progress({"type": "session", "event": "error", "idx": idx, "name": conv_name,
                          "error": str(e), "done": i + 1, "total": total})
                continue
            if res is None:
                log("跳过（无消息表）%s %s" % (idx, conv_name))
                progress({"type": "session", "event": "skip", "idx": idx, "name": conv_name,
                          "done": i + 1, "total": total})
                continue
            if res is NO_MESSAGES_IN_RANGE:
                skipped_no_msg.append({"idx": idx, "name": conv_name})
                state["failed"].pop(dname, None)
                state["sessions"].pop(dname, None)
                log("跳过（所选年月无消息）%s %s" % (idx, conv_name))
                progress({"type": "session", "event": "skip", "idx": idx, "name": conv_name,
                          "reason": "所选年月无消息", "done": i + 1, "total": total})
                continue
            record, media_entries, written = res
            state["sessions"][dname] = record
            state["failed"].pop(dname, None)
            state["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
            _atomic_json(state_path, state)
            done_now += 1
            written_total += written
            log("完成 %s %s：%d 条（图 %d/语音 %d/文件 %d/视频 %d）" % (
                idx, conv_name, record["messages"], record["stat"]["image"],
                record["stat"]["voice"], record["stat"]["file"], record["stat"]["video"]))
            progress({"type": "session", "event": "done", "idx": idx, "name": conv_name,
                      "messages": record["messages"], "stat": record["stat"],
                      "done": i + 1, "total": total})

        # 汇总 out_dir 中全部已导出会话（续跑 / 分批补导时，之前已导出的会话也要保留在
        # 首页 index.html、README、gaps 与 manifest 里），按会话序号升序
        def _arch_idx_key(dname):
            rec = state["sessions"].get(dname) or {}
            try:
                return (0, int(str(rec.get("idx", ""))), dname)
            except (TypeError, ValueError):
                return (1, 0, dname)

        sessions = []
        media_all = []
        for dname in sorted(list(state["sessions"].keys()), key=_arch_idx_key):
            rec = state["sessions"].get(dname)
            if not rec:
                continue
            sid = out_dir / dname
            if not (sid / "messages.json").exists():
                continue
            mm = sid / "media_manifest.json"
            if mm.exists():
                try:
                    media_all.extend(json.loads(mm.read_text(encoding="utf-8")))
                except Exception:
                    pass
            rec.pop("gaps_backup", None)
            sessions.append(rec)

        progress({"type": "stage", "stage": "write_archives"})
        log("生成 index.html / README.md / gaps.md / manifest...")
        n_files = write_archives(out_dir, sessions, media_all, export_date, log=log)
        state["completed"] = bool(not state["failed"]) and not (cancelled and cancelled())
        state["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        state["last_run"] = {
            "finished_at": state["updated_at"],
            "requested": total,
            "run_completed": done_now,
            "exported": len(sessions),
            "month_filter": months,
            "skipped_no_messages": len(skipped_no_msg),
            "files": n_files,
            "written_bytes": written_total,
            "gaps_totals": {
                "thumb_only_images": sum(len(s.get("gaps", {}).get("thumb_only_images", [])) for s in sessions),
                "missing_files": sum(len(s.get("gaps", {}).get("missing_files", [])) for s in sessions),
                "missing_voices": sum(len(s.get("gaps", {}).get("missing_voices", [])) for s in sessions),
                "videos_metadata_only": sum(max(len(s.get("gaps", {}).get("missing_videos") or []),
                                                (0 if (s.get("gaps", {}).get("missing_videos")) else (s.get("gaps", {}).get("videos_metadata_only") or 0)))
                                            for s in sessions),
                "missing_videos": sum(len(s.get("gaps", {}).get("missing_videos") or []) or (s.get("gaps", {}).get("videos_metadata_only") or 0) for s in sessions),
                "incomplete_videos": sum(len(s.get("gaps", {}).get("incomplete_videos") or []) for s in sessions),
                "missing_emojis": sum(len(s.get("gaps", {}).get("missing_emojis") or []) for s in sessions),
            },
        }
        _atomic_json(state_path, state)
        summary = {
            "out_dir": str(out_dir),
            "sessions": len(sessions),
            "requested": total,
            "run_completed": done_now,
            "month_filter": months,
            "month_filter_label": month_filter_label(months) if months else "",
            "skipped_no_messages": len(skipped_no_msg),
            "skipped": skipped_no_msg,
            "files": n_files,
            "written_bytes": written_total,
            "failed": state["failed"],
            "gaps_totals": state["last_run"]["gaps_totals"],
            "completed": state["completed"],
        }
        progress({"type": "done", "summary": summary})
        return summary
    finally:
        close_shards(shard_info)
        shard_info = []
        gc.collect()
        shutil.rmtree(tmpdir, ignore_errors=True)
