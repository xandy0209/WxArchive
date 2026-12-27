# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec — 微信聊天记录导出 Windows 版（WxArchive.exe 桌面窗口 + WxArchiveCLI.exe 命令行）。

构建（Windows，Python 3.11 x64，项目根执行，依赖见 requirements-win.txt）：
  python -m PyInstaller packaging/WxArchive-win.spec --noconfirm --clean --distpath dist/win --workpath build/win

产物：dist/win/WxArchive/
- WxArchive.exe     桌面版（console=False，双击进 pywebview 原生窗口；缺 WebView2 时降级默认浏览器）
- WxArchiveCLI.exe  命令行版（console=True，无子命令打印帮助）
- _internal/        共享运行库、资源与内置工具（两个 exe 共用）
  - wxarchive/webui.html、wxarchive/assets/wxemoji、wxarchive/mediatools.py
  - tools/chatlog-keeper/chatlog_keeper（纯源码目录，运行时由 wxarchive.runtime 拼 sys.path 导入；
    含 scripts/windows_wechat_get_key.ps1，供 Windows 取密钥使用）
  - tools/bin/ffmpeg-*.exe（来自 imageio-ffmpeg，wxgf 表情/图片 HEVC 解码用）
- 与 macOS 版差异：不打包 tools/bin 下的 mac 专用二进制与 prebuilt 辅助程序；
  SILK 语音解码用 pilk（预编译扩展）；HEVC 解码用 ffmpeg；GUI 后端为 pywebview + pythonnet + WebView2。
"""
import ast
import os
import sys

from PyInstaller.utils.hooks import collect_all, collect_data_files

SPEC_DIR = SPECPATH
ROOT = os.path.dirname(SPEC_DIR)
CK_PKG_SRC = os.path.join(ROOT, "tools", "chatlog-keeper", "chatlog_keeper")
CK_PKG_SRC_ROOT = os.path.join(ROOT, "tools", "chatlog-keeper")
CK_PKG_DST = os.path.join("tools", "chatlog-keeper", "chatlog_keeper")
FFMPEG_DST = os.path.join("tools", "bin")
_NORM_DIR = os.path.join(ROOT, "build", "norm_scripts")

binaries = []
datas = [
    (os.path.join(ROOT, "wxarchive", "webui.html"), "wxarchive"),
    (os.path.join(ROOT, "wxarchive", "assets", "wxemoji"),
     os.path.join("wxarchive", "assets", "wxemoji")),
    # 第三方许可/免责声明随包保留
    (os.path.join(CK_PKG_SRC_ROOT, "LICENSE"), os.path.join("tools", "chatlog-keeper")),
    (os.path.join(CK_PKG_SRC_ROOT, "DISCLAIMER.zh.md"), os.path.join("tools", "chatlog-keeper")),
]


def _add_tree(src, dst):
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if fn == ".DS_Store" or fn.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(dirpath, fn)
            if fn.endswith(".ps1"):
                # chatlog_keeper 用固定 SHA256 校验内置 .ps1 调试脚本；Windows 上若把 LF 签出成
                # CRLF，校验必失败 → 取密钥直接报「未获取到通过数据库校验的密钥」。这里统一按 LF 落盘。
                with open(full, "rb") as _f:
                    _raw = _f.read()
                if b"\r\n" in _raw:
                    os.makedirs(_NORM_DIR, exist_ok=True)
                    norm = os.path.join(_NORM_DIR, fn)
                    with open(norm, "wb") as _f:
                        _f.write(_raw.replace(b"\r\n", b"\n"))
                    print("normalized CRLF->LF:", fn)
                    full = norm
            rel = os.path.relpath(full, src)
            sub = os.path.dirname(rel)
            target = os.path.join(dst, sub) if sub else dst
            datas.append((full, target))


_add_tree(CK_PKG_SRC, CK_PKG_DST)

# pywebview：显式收集 webview/lib 互操作 DLL、WebView2Loader 与 js（不依赖 entry-point hook 自动发现）
try:
    datas += collect_data_files("webview")
except Exception as e:
    print("collect_data_files(webview) failed:", e)

# ffmpeg.exe（imageio-ffmpeg 自带，构建机已安装）：放到 tools/bin，供 wxarchive.mediatools 直接调用
try:
    import imageio_ffmpeg as _iff
    _ff = _iff.get_ffmpeg_exe()
    if _ff and os.path.isfile(_ff):
        datas.append((_ff, FFMPEG_DST))
        print("ffmpeg bundled:", _ff)
    else:
        print("WARNING: imageio-ffmpeg ffmpeg executable not found")
except Exception as e:
    print("WARNING: imageio-ffmpeg unavailable:", e)

hiddenimports = [
    # pywebview Windows 后端（guilib 动态导入 winforms，winforms 内再导入 edgechromium/win32）
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "webview.platforms.win32",
    # pythonnet / clr_loader
    "clr",
    "pythonnet",
    "clr_loader",
    "clr_loader.netfx",
    "clr_loader.hostfxr",
    "clr_loader.mono",
    "clr_loader.ffi",
    "cffi",
    "_cffi_backend",
    # 其他
    "bottle",
    "wxarchive.updater",
    "typing_extensions",
    "ctypes.wintypes",
]

# chatlog_keeper 以源码目录随包分发（不参与 PyInstaller 静态分析），
# 这里扫描其全部 import，把用到的标准库/第三方模块补进 hiddenimports。
# Windows 版保留 msvcrt/winreg/_winapi（Windows 取密钥、私密文件 ACL、快照锁会用到）。
_EXCLUDED = {
    "numpy", "PIL", "cv2", "easyocr", "paddleocr", "rapidocr_onnxruntime",
    "watchdog", "bs4", "tkinter", "test", "unittest", "pydoc_data",
}
_SKIP_IMPORTS = {
    "__future__", "chatlog_keeper", "gdb", "fcntl", "pwd", "grp", "termios",
    "resource", "syslog", "Crypto", "Cryptodome", "zstandard",
}
_SKIP_FILES = {
    "macos_debug_app.py", "macos_wechat_capture.py", "macos_wechat_key_capture.py",
    "_macos.py", "_linux_process_memory.py", "linux_key.py",
    "linux_wechat_key_capture.py", "linux_wechat_gdb_capture.py",
}


def _ck_import_names():
    names = set()
    for dirpath, dirnames, filenames in os.walk(CK_PKG_SRC):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if not fn.endswith(".py") or fn in _SKIP_FILES:
                continue
            try:
                tree = ast.parse(open(os.path.join(dirpath, fn), encoding="utf-8").read())
            except Exception:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for al in node.names:
                        names.add(al.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        names.add(node.module)
    out = set()
    for name in names:
        top = name.split(".")[0]
        if top in _SKIP_IMPORTS or top in _EXCLUDED or top == "__main__":
            continue
        out.add(name)
    return sorted(out)


hiddenimports += _ck_import_names()

# 第三方依赖（chatlog_keeper 源码不在静态分析图里；pythonnet/clr_loader 有动态导入）
# 注意：imageio_ffmpeg 的 ffmpeg.exe 已单独放 tools/bin，运行时不需要该 Python 包（见 excludes）
for _pkg in ("Crypto", "zstandard", "pilk", "clr_loader", "pythonnet", "cffi"):
    try:
        _cd, _cb, _ch = collect_all(_pkg)
        datas += _cd
        binaries += _cb
        hiddenimports += _ch
    except Exception as _e:
        print("collect_all failed:", _pkg, _e)

a = Analysis(
    [os.path.join(SPEC_DIR, "wxarchive_main.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "numpy", "cv2", "easyocr", "paddleocr", "rapidocr_onnxruntime",
        "watchdog", "bs4", "tkinter", "test", "unittest", "pydoc_data",
        # ffmpeg.exe 已在 tools/bin 内置；不打包 imageio_ffmpeg 的 38MB 二进制副本
        "imageio_ffmpeg",
        # 非 Windows 的 pywebview 后端
        "webview.platforms.gtk", "webview.platforms.qt", "webview.platforms.cef",
        "webview.platforms.android", "webview.platforms.cocoa",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

ICON = os.path.join(SPEC_DIR, "AppIcon.ico")
VER = os.path.join(SPEC_DIR, "version_win.txt")
VER_CLI = os.path.join(SPEC_DIR, "version_win_cli.txt")

exe_desktop = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="WxArchive",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=ICON,
    version=VER,
)

exe_cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="WxArchiveCLI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=ICON,
    version=VER_CLI,
)

coll = COLLECT(
    exe_desktop,
    exe_cli,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="WxArchive",
)

# .NET 运行时配置：允许加载带「网络来源标记」的程序集（下载 zip 解压后 pythonnet 组件被拒绝加载的兜底）
try:
    import shutil
    for _cfg in ("WxArchive.exe.config", "WxArchiveCLI.exe.config"):
        shutil.copyfile(os.path.join(SPEC_DIR, _cfg),
                        os.path.join(DISTPATH, "WxArchive", _cfg))
        print("copied:", _cfg)
except Exception as _e:
    print("WARNING: copy exe.config failed:", _e)
