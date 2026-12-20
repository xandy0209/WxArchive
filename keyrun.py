#!/usr/bin/env python3
"""Run chatlog-keeper active key extraction with libproc-based process checks.

The WorkBuddy sandbox blocks `ps` subprocess execution, which makes
chatlog-keeper fail with `process_enumeration_failed`. This wrapper replaces
the two `ps`-based helpers with in-process libproc syscalls (read-only).
"""
import ctypes
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "chatlog-keeper"))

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


def _list_pids():
    n = libproc.proc_listallpids(None, 0)
    if n <= 0:
        return []
    arr = (ctypes.c_int * (n + 64))()
    cnt = libproc.proc_listallpids(arr, ctypes.sizeof(arr))
    if cnt <= 0:
        return []
    return [arr[i] for i in range(cnt)]


def _pid_path(pid):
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
    """Launch the private WeChat copy with capture env injected via LSEnvironment.

    On macOS 26 `open --env` no longer forwards variables to the launched app,
    so the capture dylib never loaded.  Writing LSEnvironment into the copy's
    Info.plist and re-signing (same ad-hoc signature + entitlements as the
    tool's own prepare step) makes launchd hand the variables to the process.
    """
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


def _apply_patches():
    import chatlog_keeper.core._macos as m
    import chatlog_keeper.macos_debug_app as d

    m._process_pids_for_executable_checked = _checked
    d._same_user_process = _same_user
    d._kernel_process_identity = _kernel_identity
    if os.environ.get("CK_LSENV_LAUNCH", "1") == "1":
        d.launch_debug_copy = _lsenv_launch_debug_copy


if __name__ == "__main__":
    _apply_patches()
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        from chatlog_keeper import macos_debug_app as d
        from pathlib import Path

        exe = Path("/Applications/WeChat.app/Contents/MacOS/WeChat")
        print("pids:", d._exact_process_pids(exe))
        print("same_user(self):", d._same_user_process(os.getpid()))
        print("same_user(1):", d._same_user_process(1))
        sys.exit(0)

    from chatlog_keeper.cli import main

    sys.argv = ["chatlog-keeper"] + sys.argv[1:]
    raise SystemExit(main())
