"""自动更新：检查 GitHub Release、下载并校验更新包、启动替换助手。

设计要点：
- 这是本软件唯一的联网功能：仅访问 GitHub（api.github.com / github.com / githubusercontent.com）
  检查最新 Release、下载对应平台安装包；不上传任何本机数据。
- 更新包必须校验 SHA256（优先取 GitHub Release API 返回的 asset.digest，其次取同 Release
  下的 `<zip>.sha256` 附件）；缺少校验值或校验失败一律取消自动升级。
- 打包版（FROZEN）才支持自动替换：macOS 由独立 /bin/sh 助手等待本进程退出后替换 .app 并重启；
  Windows 由纯 ASCII 的 .cmd 助手等待进程退出后替换 onedir 目录并重启。源码模式只提示、不替换。
"""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import runtime

REPO = "xandy0209/WxArchive"
API_URL = "https://api.github.com/repos/%s/releases/latest" % REPO
RELEASES_URL = "https://github.com/%s/releases" % REPO
DOWNLOAD_PREFIX = "https://github.com/%s/releases/download/" % REPO
MAX_ZIP_BYTES = 500 * 1024 * 1024
STAGE_PREFIX = "wxarchive-update-"

# 测试用：WXARCHIVE_UPDATE_API 可指向本地 JSON 接口（仅测试时设置）
def _api_url():
    return os.environ.get("WXARCHIVE_UPDATE_API") or API_URL


def _test_mode():
    return bool(os.environ.get("WXARCHIVE_UPDATE_API"))


def current_version():
    from . import __version__
    return __version__


def parse_version(s):
    """'v1.2.0' / 'wechat-export 1.2.0' → (1, 2, 0)；解析失败返回 None。"""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(s or ""))
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def is_newer(latest, current):
    a, b = parse_version(latest), parse_version(current)
    if not a or not b:
        return False
    return a > b


def platform_tag():
    if runtime.IS_MAC:
        return "macOS-arm64"
    if runtime.IS_WIN:
        return "Windows-x64"
    return ""


def _net_error_text(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (403, 429):
            return "GitHub 接口暂时不可用（HTTP %d，可能触发限流）" % e.code
        return "GitHub 返回 HTTP %d" % e.code
    if isinstance(e, urllib.error.URLError):
        reason = e.reason
        if isinstance(reason, (TimeoutError, OSError)) and "timed out" in str(reason).lower():
            return "连接 GitHub 超时"
        return "无法连接 GitHub（%s）" % reason
    if isinstance(e, TimeoutError) or "timed out" in str(e).lower():
        return "连接 GitHub 超时"
    return str(e) or e.__class__.__name__


def _ua():
    return "WxArchive-Updater/%s" % current_version()


def _pick_asset(assets, latest_ver):
    """从 Release 资产中选出当前平台、对应最新版本的 zip（及同名 .sha256）。"""
    tag = platform_tag()
    if not tag or not latest_ver:
        return None, None
    exact = "WxArchive-%s-%s.zip" % (latest_ver, tag)
    pick = None
    for a in assets:
        name = str(a.get("name") or "")
        if name.lower() == exact.lower():
            pick = a
            break
    if pick is None:
        # 兼容版本 tag 与文件名版本不一致的情况：取当前平台后缀的 zip
        for a in assets:
            name = str(a.get("name") or "")
            if name.lower().endswith(("-%s.zip" % tag).lower()) and name.lower().startswith("wxarchive-"):
                pick = a
                break
    if pick is None:
        return None, None
    sha_asset = None
    for a in assets:
        if str(a.get("name") or "").lower() == (str(pick.get("name") or "") + ".sha256").lower():
            sha_asset = a
            break
    return pick, sha_asset


def _asset_sha256(asset):
    d = str(asset.get("digest") or "").strip().lower()
    if d.startswith("sha256:"):
        v = d[len("sha256:"):].strip()
        if re.fullmatch(r"[0-9a-f]{64}", v):
            return v
    return ""


def _fetch_sha_asset(sha_asset, timeout):
    url = str((sha_asset or {}).get("browser_download_url") or (sha_asset or {}).get("url") or "")
    if not url or not _url_allowed(url):
        return ""
    req = urllib.request.Request(url, headers={"User-Agent": _ua()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(4096).decode("utf-8", "replace")
    m = re.search(r"\b([0-9a-fA-F]{64})\b", raw)
    return m.group(1).lower() if m else ""


def check_update(timeout=6.0, api_url=None):
    """查询 GitHub 最新 Release 并与当前版本比较。失败不抛异常，返回 ok=False + error。"""
    cur = current_version()
    res = {
        "ok": False, "current": cur, "latest": "", "has_update": False,
        "url": RELEASES_URL, "notes": "", "published_at": "",
        "asset": None, "error": "",
    }
    url = api_url or _api_url()
    try:
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": _ua(),
            "X-GitHub-Api-Version": "2022-11-28",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        res["error"] = _net_error_text(e)
        runtime.log_line("update check failed: %r" % (e,))
        return res
    if not isinstance(data, dict):
        res["error"] = "更新接口返回格式不正确"
        return res
    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    pv = parse_version(tag)
    if not pv:
        res["error"] = "无法识别最新版本号（%s）" % (tag or "空")
        return res
    latest = ".".join(str(x) for x in pv)
    res.update({
        "ok": True,
        "latest": latest,
        "has_update": is_newer(latest, cur),
        "url": str(data.get("html_url") or RELEASES_URL),
        "notes": str(data.get("body") or ""),
        "published_at": str(data.get("published_at") or data.get("created_at") or ""),
    })
    assets = data.get("assets") or []
    pick, sha_asset = _pick_asset(assets, latest)
    if pick is not None:
        asset = {
            "name": str(pick.get("name") or ""),
            "url": str(pick.get("browser_download_url") or pick.get("url") or ""),
            "size": int(pick.get("size") or 0),
            "sha256": _asset_sha256(pick),
            "sha_asset": sha_asset,
        }
        res["asset"] = {k: v for k, v in asset.items() if k != "sha_asset"}
        res["_asset_full"] = asset
    return res


def _url_allowed(url):
    u = str(url or "")
    if u.startswith(DOWNLOAD_PREFIX):
        return True
    if _test_mode() and re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?/", u):
        return True
    return False


def _final_url_allowed(url):
    """跟随 github.com 跳转后的最终下载地址（GitHub 资产存储域）必须仍是 GitHub / 测试本地。"""
    u = str(url or "")
    if re.match(r"^https://([a-z0-9-]+\.)*(github\.com|githubusercontent\.com)/", u, re.I):
        return True
    if _test_mode() and re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?/", u):
        return True
    return False


def _download_single(url, dst, expected_size=0, progress=None, timeout=30):
    """单连接整文件下载，返回 sha256 摘要；失败抛异常。"""
    if not _url_allowed(url):
        raise RuntimeError("更新包下载地址不在允许的 GitHub Release 范围内，已取消升级")
    req = urllib.request.Request(url, headers={"User-Agent": _ua(), "Accept": "application/octet-stream"})
    h = hashlib.sha256()
    done = 0
    with urllib.request.urlopen(req, timeout=timeout) as r, open(str(dst), "wb") as f:
        total = int(r.headers.get("Content-Length") or 0) or int(expected_size or 0)
        if total > MAX_ZIP_BYTES:
            raise RuntimeError("更新包体积异常（%d 字节），已取消升级" % total)
        while True:
            chunk = r.read(262144)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if done > MAX_ZIP_BYTES:
                raise RuntimeError("更新包超过大小上限，已取消升级")
            if progress:
                try:
                    progress(done, total or expected_size or 0)
                except Exception:
                    pass
    if expected_size and done != int(expected_size):
        raise RuntimeError("更新包下载不完整（%d/%d 字节）" % (done, int(expected_size)))
    return h.hexdigest()


def _probe_range(url, timeout):
    """用 Range: bytes=0-0 探测是否支持分段下载，返回 (final_url, total_size) 或 None。"""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": _ua(), "Accept": "application/octet-stream", "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if getattr(r, "status", r.getcode()) != 206:
                return None
            cr = r.headers.get("Content-Range") or ""
            m = re.match(r"bytes 0-0/(\d+)", cr)
            if not m:
                return None
            final_url = r.geturl()
            total = int(m.group(1))
            if total <= 0 or total > MAX_ZIP_BYTES:
                return None
            if not _final_url_allowed(final_url):
                return None
            return final_url, total
    except Exception:
        return None


def _range_part(final_url, start, end, part_path, timeout, on_bytes):
    req = urllib.request.Request(final_url, headers={
        "User-Agent": _ua(), "Accept": "application/octet-stream",
        "Range": "bytes=%d-%d" % (start, end)})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if getattr(r, "status", r.getcode()) != 206:
            raise RuntimeError("no range support")
        cr = r.headers.get("Content-Range") or ""
        if not cr.startswith("bytes %d-%d/" % (start, end)):
            raise RuntimeError("unexpected Content-Range: %s" % cr)
        with open(str(part_path), "wb") as f:
            while True:
                chunk = r.read(131072)
                if not chunk:
                    break
                f.write(chunk)
                on_bytes(len(chunk))
    if os.path.getsize(str(part_path)) != end - start + 1:
        raise RuntimeError("part size mismatch")


def _download(url, dst, expected_size=0, progress=None, timeout=30):
    """下载到 dst（优先 8 连接分段并行，失败自动退回单连接），返回 sha256 hex。"""
    if not _url_allowed(url):
        raise RuntimeError("更新包下载地址不在允许的 GitHub Release 范围内，已取消升级")
    if os.environ.get("WXARCHIVE_UPDATE_SINGLE_STREAM") == "1":
        return _download_single(url, dst, expected_size, progress, timeout)
    probe = _probe_range(url, min(timeout, 15))
    if not probe:
        return _download_single(url, dst, expected_size, progress, timeout)
    final_url, total = probe
    if expected_size and int(expected_size) != total:
        raise RuntimeError("更新包体积与 Release 记录不一致（%d/%d），已取消升级" % (total, int(expected_size)))
    n = 8 if total >= 4 * 1024 * 1024 else 1
    if n == 1:
        return _download_single(url, dst, expected_size or total, progress, timeout)
    dst = str(dst)
    base = dst + ".parts"
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        return _download_single(url, dst, expected_size or total, progress, timeout)
    lock = threading.Lock()
    done = {"n": 0, "err": None}
    parts = []
    seg = (total + n - 1) // n
    for i in range(n):
        s = i * seg
        e = min(total - 1, s + seg - 1)
        if s > e:
            break
        parts.append((i, s, e))

    def on_bytes(k):
        with lock:
            done["n"] += k
            cur = done["n"]
        if progress:
            try:
                progress(cur, total)
            except Exception:
                pass

    def worker(i, s, e):
        pth = os.path.join(base, "part_%02d" % i)
        last = None
        for attempt in range(2):
            try:
                _range_part(final_url, s, e, pth, timeout, on_bytes)
                return
            except Exception as ex:
                last = ex
                # 重试前把本次已计入的进度扣回
                try:
                    on_bytes(-min(os.path.getsize(pth) if os.path.exists(pth) else 0, e - s + 1))
                except Exception:
                    pass
                time.sleep(0.5 + attempt)
        with lock:
            if done["err"] is None:
                done["err"] = last
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(parts)) as ex:
        futs = [ex.submit(worker, i, s, e) for (i, s, e) in parts]
        for f in futs:
            f.result()
    if done["err"] is not None:
        # 分段失败：清理后整文件重下（进度从 0 重新计）
        shutil.rmtree(base, ignore_errors=True)
        if progress:
            try:
                progress(0, total)
            except Exception:
                pass
        return _download_single(url, dst, expected_size or total, progress, timeout)
    h = hashlib.sha256()
    with open(dst, "wb") as out:
        for i, s, e in parts:
            pth = os.path.join(base, "part_%02d" % i)
            with open(pth, "rb") as f:
                while True:
                    chunk = f.read(1048576)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
    shutil.rmtree(base, ignore_errors=True)
    if os.path.getsize(dst) != total:
        raise RuntimeError("更新包下载不完整（%d/%d 字节）" % (os.path.getsize(dst), total))
    return h.hexdigest()


def _safe_extract_zip(zip_path, dest):
    """Windows：用 zipfile 解压并阻止路径穿越。"""
    dest = Path(dest).resolve()
    with zipfile.ZipFile(str(zip_path)) as z:
        if len(z.namelist()) > 20000:
            raise RuntimeError("更新包文件数量异常，已取消升级")
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise RuntimeError("更新包包含非法路径，已取消升级")
            target = (dest / name).resolve()
            if dest != target and dest not in target.parents:
                raise RuntimeError("更新包包含越界路径，已取消升级")
        z.extractall(str(dest))


def _find_mac_app(extract_dir):
    p = Path(extract_dir)
    direct = p / "WxArchive.app"
    if direct.is_dir():
        return direct
    for c in p.iterdir():
        if c.is_dir() and c.name.endswith(".app"):
            return c
    return None


def _find_win_dir(extract_dir):
    p = Path(extract_dir)
    if (p / "WxArchive.exe").is_file():
        return p
    for c in p.iterdir():
        if c.is_dir() and (c / "WxArchive.exe").is_file():
            return c
    return None


class UpdateError(RuntimeError):
    pass


def stage_update(rel, progress=None, log=None):
    """下载 + SHA256 校验 + 解压更新包到临时目录。失败抛 UpdateError（并清理暂存）。"""
    def emit(phase, done=0, total=0):
        if progress:
            try:
                progress(phase, done, total)
            except Exception:
                pass
        if log:
            log(phase)

    if not rel or not rel.get("ok"):
        raise UpdateError("更新信息无效，请重新检查更新")
    asset = rel.get("_asset_full") or rel.get("asset")
    if not asset or not asset.get("url"):
        raise UpdateError("未找到适用于当前平台的更新包（%s）" % (platform_tag() or platform.system()))
    if not platform_tag():
        raise UpdateError("当前平台不支持自动更新，请前往 Release 页面手动下载")
    expected = str(asset.get("sha256") or "").strip().lower()
    if not expected:
        sha_asset = asset.get("sha_asset") or (rel.get("sha_asset"))
        if sha_asset:
            try:
                expected = _fetch_sha_asset(sha_asset, timeout=10)
            except Exception as e:
                raise UpdateError("获取更新包校验值失败：%s" % _net_error_text(e))
    if not re.fullmatch(r"[0-9a-f]{64}", expected or ""):
        raise UpdateError("更新包缺少 SHA256 校验值，已取消自动升级")
    stage_dir = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX))
    try:
        zip_path = stage_dir / "update.zip"
        emit("downloading", 0, int(asset.get("size") or 0))
        digest = _download(
            asset["url"], zip_path, expected_size=int(asset.get("size") or 0),
            progress=lambda d, t: emit("downloading", d, t))
        emit("verifying")
        if digest != expected:
            raise UpdateError("更新包校验失败（SHA256 不匹配），已取消升级")
        emit("extracting")
        extract_dir = stage_dir / "extract"
        extract_dir.mkdir()
        if runtime.IS_MAC:
            if not os.path.exists("/usr/bin/ditto"):
                raise UpdateError("系统缺少解压组件 ditto，无法自动升级")
            proc = subprocess.run(
                ["/usr/bin/ditto", "-x", "-k", str(zip_path), str(extract_dir)],
                capture_output=True, timeout=180)
            if proc.returncode != 0:
                raise UpdateError("解压更新包失败（ditto 退出码 %d）" % proc.returncode)
            new_app = _find_mac_app(extract_dir)
            exe = (new_app / "Contents" / "MacOS" / "WxArchive") if new_app else None
            if not new_app or not exe or not exe.is_file():
                raise UpdateError("更新包结构不正确（缺少 WxArchive.app）")
            st = {"ok": True, "stage_dir": str(stage_dir), "zip": str(zip_path),
                  "extract_dir": str(extract_dir), "new_app": str(new_app),
                  "sha256": digest, "version": rel.get("latest") or "",
                  "asset": asset.get("name") or "", "size": zip_path.stat().st_size}
        elif runtime.IS_WIN:
            try:
                _safe_extract_zip(zip_path, extract_dir)
            except UpdateError:
                raise
            except Exception as e:
                raise UpdateError("解压更新包失败：%s" % e)
            new_dir = _find_win_dir(extract_dir)
            if not new_dir or not (new_dir / "WxArchive.exe").is_file():
                raise UpdateError("更新包结构不正确（缺少 WxArchive.exe）")
            st = {"ok": True, "stage_dir": str(stage_dir), "zip": str(zip_path),
                  "extract_dir": str(extract_dir), "new_dir": str(new_dir),
                  "sha256": digest, "version": rel.get("latest") or "",
                  "asset": asset.get("name") or "", "size": zip_path.stat().st_size}
        else:
            raise UpdateError("当前平台不支持自动更新，请前往 Release 页面手动下载")
        runtime.log_line("update staged: version=%s asset=%s sha256=%s" % (
            st.get("version"), st.get("asset"), digest[:16]))
        return st
    except Exception as e:
        shutil.rmtree(str(stage_dir), ignore_errors=True)
        if isinstance(e, UpdateError):
            raise
        if isinstance(e, (urllib.error.URLError, TimeoutError, OSError)) and not isinstance(e, UpdateError):
            raise UpdateError("下载更新包失败：%s" % _net_error_text(e))
        raise UpdateError(str(e))


MAC_HELPER = r"""#!/bin/sh
# WxArchive updater helper (macOS) - generated, ASCII only. Paths come from env.
LOG="$WXARCHIVE_UPDATE_LOG"
APP="$WXARCHIVE_UPDATE_APP"
NEW="$WXARCHIVE_UPDATE_NEW"
PID="$WXARCHIVE_UPDATE_PID"
STAGE="$WXARCHIVE_UPDATE_STAGE"
say() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }
say "helper start pid=$PID app=$APP"
i=0
while kill -0 "$PID" 2>/dev/null; do
  i=$((i+1))
  [ "$i" -gt 600 ] && { say "wait timeout"; break; }
  sleep 0.5
done
sleep 0.5
BK="${APP}.old.$$"
if mv "$APP" "$BK" >>"$LOG" 2>&1; then
  if /usr/bin/ditto "$NEW" "$APP" >>"$LOG" 2>&1; then
    /usr/bin/xattr -dr com.apple.quarantine "$APP" >>"$LOG" 2>&1 || true
    say "replaced ok, relaunching"
    if [ -z "$WXARCHIVE_UPDATE_NO_RELAUNCH" ]; then
      /usr/bin/open "$APP" >>"$LOG" 2>&1 || say "open failed"
    fi
    sleep 2
    rm -rf "$BK" >>"$LOG" 2>&1 || true
  else
    say "copy new failed, restore"
    rm -rf "$APP" >>"$LOG" 2>&1 || true
    mv "$BK" "$APP" >>"$LOG" 2>&1 || true
    if [ -z "$WXARCHIVE_UPDATE_NO_RELAUNCH" ]; then
      /usr/bin/open "$APP" >>"$LOG" 2>&1 || say "open old failed"
    fi
  fi
else
  say "rename old failed"
  if [ -z "$WXARCHIVE_UPDATE_NO_RELAUNCH" ]; then
    /usr/bin/open "$APP" >>"$LOG" 2>&1 || say "open old failed"
  fi
fi
[ -n "$STAGE" ] && rm -rf "$STAGE" >>"$LOG" 2>&1 || true
say "helper done"
exit 0
"""

WIN_HELPER = r"""@echo off
rem WxArchive updater helper (Windows) - generated, ASCII only.
rem Args: 1=PID 2=APP_DIR 3=NEW_DIR 4=LOG_FILE
setlocal
set "PID=%~1"
set "APP=%~2"
set "NEW=%~3"
set "LOG=%~4"
echo [%date% %time%] helper start pid=%PID%>>"%LOG%"
powershell -NoProfile -Command "Wait-Process -Id %PID% -ErrorAction SilentlyContinue">>"%LOG%" 2>&1
ping -n 2 127.0.0.1>nul
set "OLD=%APP%.old"
if exist "%OLD%" rd /s /q "%OLD%">>"%LOG%" 2>&1
move "%APP%" "%OLD%">>"%LOG%" 2>&1
if errorlevel 1 (
  echo rename old failed>>"%LOG%"
  goto done
)
move "%NEW%" "%APP%">>"%LOG%" 2>&1
if errorlevel 1 (
  echo move new failed, restore>>"%LOG%"
  move "%OLD%" "%APP%">>"%LOG%" 2>&1
  goto done
)
start "" /D "%APP%" "%APP%\WxArchive.exe"
ping -n 3 127.0.0.1>nul
rd /s /q "%OLD%">>"%LOG%" 2>&1
:done
echo [%date% %time%] helper done>>"%LOG%"
exit /b 0
"""


def _updater_log_path():
    try:
        return str(Path(runtime.USER_DIR) / "updater.log")
    except Exception:
        return str(Path(tempfile.gettempdir()) / "wxarchive-updater.log")


def apply_update(staging, log=None):
    """启动替换助手（等待本进程退出后替换并重启）。返回 ok=True 后调用方应尽快退出进程。"""
    if not runtime.FROZEN:
        return {"ok": False, "error": "源码模式不支持自动替换，请前往 Release 页面手动下载安装后覆盖"}
    if not staging or not staging.get("stage_dir"):
        return {"ok": False, "error": "更新尚未准备完成，请重新下载"}
    log_path = _updater_log_path()
    try:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        if runtime.IS_MAC:
            exe = Path(sys.executable).resolve()
            # .../WxArchive.app/Contents/MacOS/WxArchive
            bundle = exe.parents[2] if len(exe.parents) >= 3 else None
            if not bundle or bundle.suffix != ".app" or not bundle.is_dir():
                return {"ok": False, "error": "当前不是打包 App（无法定位 WxArchive.app），请手动下载安装"}
            new_app = Path(staging.get("new_app") or "")
            if not new_app.is_dir():
                return {"ok": False, "error": "暂存的更新包已不存在，请重新下载"}
            script = Path(staging["stage_dir"]) / "apply_update.sh"
            script.write_text(MAC_HELPER, encoding="utf-8")
            try:
                os.chmod(str(script), 0o755)
            except OSError:
                pass
            env = dict(os.environ)
            env.update({
                "WXARCHIVE_UPDATE_PID": str(os.getpid()),
                "WXARCHIVE_UPDATE_APP": str(bundle),
                "WXARCHIVE_UPDATE_NEW": str(new_app),
                "WXARCHIVE_UPDATE_LOG": log_path,
                "WXARCHIVE_UPDATE_STAGE": str(staging["stage_dir"]),
            })
            if os.environ.get("WXARCHIVE_UPDATE_NO_RELAUNCH"):
                env["WXARCHIVE_UPDATE_NO_RELAUNCH"] = "1"
            logf = open(log_path, "a", encoding="utf-8")
            try:
                subprocess.Popen(
                    ["/bin/sh", str(script)], cwd=str(staging["stage_dir"]), env=env,
                    stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                    start_new_session=True, close_fds=True)
            finally:
                logf.close()
            runtime.log_line("update helper started (mac): bundle=%s" % bundle)
            return {"ok": True, "restarting": True}
        if runtime.IS_WIN:
            exe_dir = Path(sys.executable).resolve().parent
            if not (exe_dir / "WxArchive.exe").is_file():
                return {"ok": False, "error": "当前不是打包目录（无法定位 WxArchive.exe），请手动下载安装"}
            new_dir = Path(staging.get("new_dir") or "")
            if not new_dir.is_dir():
                return {"ok": False, "error": "暂存的更新包已不存在，请重新下载"}
            script = Path(staging["stage_dir"]) / "apply_update.cmd"
            script.write_bytes(WIN_HELPER.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))
            flags = 0
            for attr in ("CREATE_NEW_PROCESS_GROUP", "DETACHED_PROCESS", "CREATE_NO_WINDOW"):
                flags |= int(getattr(subprocess, attr, 0))
            subprocess.Popen(
                ["cmd.exe", "/c", "apply_update.cmd", str(os.getpid()),
                 str(exe_dir), str(new_dir), log_path],
                cwd=str(staging["stage_dir"]), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags, close_fds=True)
            runtime.log_line("update helper started (win): dir=%s" % exe_dir)
            return {"ok": True, "restarting": True}
        return {"ok": False, "error": "当前平台不支持自动更新，请前往 Release 页面手动下载"}
    except Exception as e:
        runtime.log_line("update helper start failed: %r" % (e,))
        return {"ok": False, "error": "启动更新助手失败：%s" % e}


def exit_soon(delay=1.5):
    """延迟退出本进程（让 HTTP 响应先返回，助手随后替换并重启）。"""
    def _do():
        time.sleep(float(delay))
        try:
            runtime.log_line("exiting for update")
        except Exception:
            pass
        os._exit(0)
    t = threading.Thread(target=_do, daemon=True)
    t.start()


def cleanup_staging(max_age=600):
    """清理遗留的更新暂存目录（启动时调用；正在使用的目录因未超时不会被动）。"""
    tmp = Path(tempfile.gettempdir())
    now = time.time()
    try:
        for d in tmp.glob(STAGE_PREFIX + "*"):
            try:
                if not d.is_dir() or d.is_symlink():
                    continue
                if now - d.stat().st_mtime < max_age:
                    continue
                shutil.rmtree(str(d), ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass
