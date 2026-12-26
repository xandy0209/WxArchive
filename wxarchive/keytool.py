"""获取/更新微信数据库密钥（内嵌 keyrun.py 的 libproc 补丁 + chatlog_keeper extract-key）。

源码模式与打包后的 App 通用：打包后自带预编译 helper，无需本机 Xcode/命令行工具。
Windows 下不加载 libproc 补丁，直接交由 chatlog_keeper 的 Windows 取钥流程（被动内存扫描 / PowerShell 调试器）。
"""
import contextlib
import ctypes
import io
import json
import logging
import os
import re
import sys

from . import runtime

IS_DARWIN = sys.platform == "darwin"

if IS_DARWIN:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    libproc.proc_listallpids.restype = ctypes.c_int
    libproc.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
    libproc.proc_pidpath.restype = ctypes.c_int
    libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    libproc.proc_pidinfo.restype = ctypes.c_int
    libproc.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
else:
    libproc = None


def _list_pids():
    if libproc is None:
        return []
    n = libproc.proc_listallpids(None, 0)
    if n <= 0:
        return []
    arr = (ctypes.c_int * (n + 64))()
    cnt = libproc.proc_listallpids(arr, ctypes.sizeof(arr))
    if cnt <= 0:
        return []
    return [arr[i] for i in range(cnt)]


def _pid_path(pid):
    if libproc is None:
        return None
    buf = ctypes.create_string_buffer(4096)
    r = libproc.proc_pidpath(pid, buf, 4096)
    if r <= 0:
        return None
    return buf.value.decode("utf-8", "replace")


def _checked(executable):
    try:
        expected = os.path.realpath(os.fspath(executable))
    except (OSError, TypeError, ValueError):
        return False, []
    found = []
    for pid in _list_pids():
        if _pid_path(pid) == expected:
            found.append(pid)
    return True, sorted(set(found))


class _ProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
    ]


def _same_user(pid):
    import struct

    buf = ctypes.create_string_buffer(256)
    r = libproc.proc_pidinfo(int(pid), 3, 0, buf, 256)
    if r <= 0:
        return False
    uid = struct.unpack_from("<I", buf.raw, 20)[0]
    return uid == os.geteuid()


def _kernel_identity(pid):
    """Return (path_bytes, start_sec, start_usec) using libproc only."""
    import struct

    buf = ctypes.create_string_buffer(256)
    r = libproc.proc_pidinfo(int(pid), 3, 0, buf, 256)
    if r < 16:
        return None
    path = _pid_path(int(pid))
    if not path:
        return None
    start_sec, start_usec = struct.unpack_from("<QQ", buf.raw, r - 16)
    if start_sec <= 0 or not 0 <= start_usec < 1000000:
        return None
    return os.fsencode(path), start_sec, start_usec


def _lsenv_launch_debug_copy(
    source,
    wait_s=15.0,
    settle_s=5.0,
    *,
    capture_library=None,
    capture_library_identity=None,
    capture_fifo=None,
    capture_fifo_identity=None,
    durable_launch_record=None,
    durable_watchdog_record=None,
):
    """Launch the private WeChat copy with capture env injected via LSEnvironment."""
    import plistlib
    import subprocess
    import tempfile

    from chatlog_keeper import macos_debug_app as d
    from chatlog_keeper.macos_wechat_capture import (
        validate_capture_fifo,
        validate_launch_capture_library,
    )

    if (
        source != "wechat"
        or capture_library is None
        or capture_library_identity is None
        or capture_fifo is None
        or capture_fifo_identity is None
    ):
        d._LAST_ERROR = "capture_launch_configuration_invalid"
        return None
    original, exe_name = d._APPS["wechat"]
    daily = original / "Contents" / "MacOS" / exe_name
    daily_pids = d._exact_process_pids(daily)
    if daily_pids is None:
        d._LAST_ERROR = "process_enumeration_failed"
        return None
    if daily_pids:
        d._LAST_ERROR = "daily_client_single_instance_conflict"
        return None
    if not validate_launch_capture_library(
        capture_library, expected_identity=capture_library_identity
    ) or not validate_capture_fifo(
        capture_fifo, expected_identity=capture_fifo_identity
    ):
        d._LAST_ERROR = "capture_launch_configuration_invalid"
        return None
    target = d.prepare_debug_copy("wechat")
    if not target:
        return None
    executable = target / "Contents" / "MacOS" / exe_name
    if d._exact_process_pids(executable):
        d._LAST_ERROR = "debug_copy_already_running"
        return None
    plist_path = target / "Contents" / "Info.plist"
    try:
        info = plistlib.loads(plist_path.read_bytes())
    except Exception:
        d._LAST_ERROR = "debug_copy_info_plist_failed"
        return None
    info["LSEnvironment"] = {
        "DYLD_INSERT_LIBRARIES": str(capture_library),
        "CHATLOG_KEEPER_WECHAT_KEY_FIFO": str(capture_fifo),
    }
    try:
        plist_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_XML))
    except OSError:
        d._LAST_ERROR = "debug_copy_info_plist_failed"
        return None

    proc = subprocess.run(
        ["codesign", "-d", "--entitlements", ":-", str(target)],
        capture_output=True,
        text=True,
    )
    raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
    start = raw.find("<?xml")
    if start < 0:
        d._LAST_ERROR = "debug_copy_entitlements_unreadable"
        return None
    ent_text = raw[start:]
    end = ent_text.rfind("</plist>")
    if end >= 0:
        ent_text = ent_text[: end + len("</plist>")]
    with tempfile.NamedTemporaryFile(
        prefix="ck-ent-", suffix=".plist", delete=False
    ) as handle:
        handle.write(ent_text.encode("utf-8"))
        ent_path = handle.name
    try:
        proc = subprocess.run(
            [
                "codesign",
                "--force",
                "--sign",
                "-",
                "--entitlements",
                ent_path,
                str(target),
            ],
            capture_output=True,
            text=True,
        )
    finally:
        try:
            os.unlink(ent_path)
        except OSError:
            pass
    if proc.returncode != 0:
        d._LAST_ERROR = "debug_copy_resign_failed"
        return None
    proc = subprocess.run(["open", "-n", str(target)], capture_output=True, text=True)
    if proc.returncode != 0:
        d._LAST_ERROR = "debug_copy_launch_failed"
        return None

    stable, saw_pid, observed = d._wait_for_stable_pid(
        "wechat", executable, wait_s=wait_s, settle_s=0.0
    )
    if stable is not None:
        d._ACTIVE_DEBUG_PROCESSES[("wechat", stable.pid)] = stable
        return stable.pid
    try:
        for token in observed:
            os.kill(token.pid, 15)
    except OSError:
        pass
    d._LAST_ERROR = (
        "debug_copy_ephemeral_exit" if saw_pid else "debug_copy_launch_failed"
    )
    return None


def _install_prereqs():
    ck = str(runtime.CHATLOG_KEEPER_DIR)
    if os.path.isdir(ck) and ck not in sys.path:
        sys.path.insert(0, ck)


def _apply_patches():
    _install_prereqs()
    if not IS_DARWIN:
        return
    import chatlog_keeper.core._macos as m
    import chatlog_keeper.macos_debug_app as d

    m._process_pids_for_executable_checked = _checked
    d._same_user_process = _same_user
    d._kernel_process_identity = _kernel_identity
    if os.environ.get("CK_LSENV_LAUNCH", "1") == "1":
        d.launch_debug_copy = _lsenv_launch_debug_copy


def keyrun_main(argv):
    """等价于 `python keyrun.py <argv...>`：透传 chatlog-keeper 全部子命令。"""
    _apply_patches()
    from chatlog_keeper.cli import main as ck_main
    argv = list(argv or [])
    sys.argv = ["chatlog-keeper"] + argv
    return ck_main(argv)


def ensure_libproc_patch():
    """仅打补丁（供 chatlog_keeper.cli.main 在进程内直接调用）。"""
    _apply_patches()


def _parse_json_output(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    # 混有日志行时，从最后一行起尝试整段 JSON
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        seg = "\n".join(lines[i:]).strip()
        if seg.startswith("{"):
            try:
                return json.loads(seg)
            except Exception:
                continue
    return None


_DIAG = {"active_transcript": "", "log_records": []}


class _DiagLogHandler(logging.Handler):
    """收集 chatlog_keeper 的 WARNING 日志（打包后无终端，否则会被丢弃）。"""

    def emit(self, record):
        try:
            _DIAG["log_records"].append(str(record.getMessage())[:400])
        except Exception:
            pass


def _install_active_diag():
    """包装 active_key._run_active：记录调试脚本的完整输出文本，失败时写入 app.log 便于排障。"""
    try:
        import chatlog_keeper.active_key as ak
    except Exception:
        return
    cur = getattr(ak, "_run_active", None)
    if cur is None or getattr(cur, "_wxarchive_wrapped", False):
        return
    orig = cur

    def _wrapped(*a, **kw):
        text = orig(*a, **kw)
        try:
            _DIAG["active_transcript"] = text or ""
        except Exception:
            pass
        return text

    _wrapped._wxarchive_wrapped = True
    ak._run_active = _wrapped


def _log_extract_diag():
    """把上次提取收集到的日志/脚本输出（脱敏后）追加到 app.log。"""
    try:
        recs = list(_DIAG.get("log_records") or [])
        _DIAG["log_records"] = []
        if recs:
            runtime.log_line("extract_key log: " + " | ".join(recs[-8:])[:1500])
        txt = _DIAG.get("active_transcript") or ""
        _DIAG["active_transcript"] = ""
        if txt:
            txt = re.sub(r"[0-9a-fA-F]{64}", "<hex64>", txt)
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            tail = "\n".join(lines[-40:])
            runtime.log_line("extract_key active transcript tail:\n" + tail[:3000])
    except Exception as e:
        runtime.log_line("extract_key diag log error: %r" % (e,))


def extract_key(method="auto", data_root=None):
    """调用 chatlog_keeper extract-key（wechat），返回其结果 dict（ok/error/saved_to...）。"""
    _install_prereqs()
    try:
        _apply_patches()
        _install_active_diag()
        from chatlog_keeper.cli import main as ck_main
    except Exception as e:
        return {"ok": False, "error": "extract_unavailable: %s" % e}
    argv = ["extract-key", "--source", "wechat", "--method", str(method or "auto")]
    if data_root:
        argv += ["--data-root", str(data_root)]
    buf = io.StringIO()
    _DIAG["active_transcript"] = ""
    _DIAG["log_records"] = []
    handler = _DiagLogHandler(level=logging.WARNING)
    root_logger = logging.getLogger()
    try:
        root_logger.addHandler(handler)
    except Exception:
        pass
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = ck_main(argv)
    except SystemExit as e:
        rc = e.code
    except Exception as e:
        runtime.log_line("extract_key exception: %r" % (e,))
        return {"ok": False, "error": str(e), "raw": buf.getvalue()[-800:]}
    finally:
        try:
            root_logger.removeHandler(handler)
        except Exception:
            pass
    raw = buf.getvalue()
    data = _parse_json_output(raw)
    if not isinstance(data, dict):
        data = {"ok": False, "error": "no_json_output", "raw": raw[-800:], "rc": rc}
    if not data.get("ok"):
        runtime.log_line("extract_key failed: %s" % json.dumps(
            {k: v for k, v in data.items() if k in ("error", "method", "rc", "saved_to")},
            ensure_ascii=False)[:400])
        _log_extract_diag()
    else:
        _DIAG["active_transcript"] = ""
        _DIAG["log_records"] = []
        runtime.log_line("extract_key ok method=%s" % data.get("method"))
    return data


def explain_result(res):
    """把 extract-key 结果转成给界面看的中文提示。"""
    if not isinstance(res, dict):
        return "获取密钥失败"
    if res.get("ok"):
        return "密钥已获取并保存"
    err = str(res.get("error") or "")
    low = err.lower()
    if "daily wechat client is still running" in low or "daily_client_single_instance_conflict" in low:
        return "电脑版微信正在运行：请先从微信菜单正常退出微信，等待完全退出后再点「获取密钥」"
    if "timed out" in low or "timeout" in low:
        return "获取密钥超时：请确认电脑版微信已登录后重试"
    if "permission" in low or "process_access_denied" in low:
        return "系统拒绝了进程访问权限（SIP/系统策略），未能获取密钥：%s" % err[:160]
    if "no db-verified key" in low or "no db_verified key" in low:
        return ("未获取到通过数据库校验的密钥：请确认电脑版微信已登录后重试（调试方式会重新启动微信，"
                "需在弹出的微信窗口完成登录，约 10 分钟内）；仍失败请查看日志 %s" % runtime.LOG_PATH)
    if "no local" in low or "verification" in low or "no_json_output" in low:
        return "未能通过数据库校验获取密钥：%s" % (err[:160] or "未知原因")
    return "获取密钥失败：%s" % (err[:200] or "未知原因")
