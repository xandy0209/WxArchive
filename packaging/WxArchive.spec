# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec — 微信聊天记录导出 macOS 桌面 App（WxArchive.app）。

构建（在项目根执行）：
  env -u PYTHONPATH -u PYTHONSTARTUP venv/bin/python -m PyInstaller packaging/WxArchive.spec \
      --noconfirm --clean --distpath dist --workpath build/pyi

产物：dist/WxArchive.app
- 入口 packaging/wxarchive_main.py（等价 `python -m wxarchive`）：无子命令 → 桌面窗口；带子命令 → CLI。
- chatlog_keeper 以「纯源码目录」放到 Contents/Resources/tools/chatlog-keeper/chatlog_keeper，
  运行时由 wxarchive.runtime 拼 sys.path 导入（不做 PYZ 打包，避免 __file__ 指向 _MEIPASS 导致
  scripts/macos_memory_scan、macos_wechat_key_capture.dylib 找不到）。
- 第三方依赖 Crypto / zstandard 通过 collect_all 收集（chatlog_keeper 源码不在静态分析图里）。
- 不打包 tools/chatlog-keeper/data/secrets（属本机密钥，运行时按账号自动推导写入用户目录）。
"""
import ast
import os

from PyInstaller.utils.hooks import collect_all

SPEC_DIR = SPECPATH
ROOT = os.path.dirname(SPEC_DIR)
CK_PKG_SRC = os.path.join(ROOT, "tools", "chatlog-keeper", "chatlog_keeper")
CK_PKG_DST = os.path.join("tools", "chatlog-keeper", "chatlog_keeper")
BIN_SRC = os.path.join(ROOT, "tools", "bin")
PREBUILT = os.path.join(SPEC_DIR, "prebuilt")
SCRIPTS_DST = os.path.join(CK_PKG_DST, "scripts")

binaries = []
datas = [
    (os.path.join(ROOT, "wxarchive", "webui.html"), "wxarchive"),
    (os.path.join(ROOT, "wxarchive", "assets", "wxemoji"),
     os.path.join("wxarchive", "assets", "wxemoji")),
    (os.path.join(BIN_SRC, "hevc2jpg"), "tools/bin"),
    (os.path.join(BIN_SRC, "wxgfx2img"), "tools/bin"),
    (os.path.join(BIN_SRC, "silk_decoder"), "tools/bin"),
]


def _add_tree(src, dst):
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if fn == ".DS_Store" or fn.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, src)
            sub = os.path.dirname(rel)
            target = os.path.join(dst, sub) if sub else dst
            datas.append((full, target))


_add_tree(CK_PKG_SRC, CK_PKG_DST)
# 预编译 helper（arm64，自签 adhoc）：覆盖 scripts 下的编译产物，目标机器无需 Xcode/CLT
datas.append((os.path.join(PREBUILT, "macos_memory_scan"), SCRIPTS_DST))
datas.append((os.path.join(PREBUILT, "macos_wechat_key_capture.dylib"), SCRIPTS_DST))

hiddenimports = [
    "webview.platforms.cocoa",
    "UniformTypeIdentifiers",
    "bottle",
    "wxarchive.updater",
    "ctypes.wintypes",
]

# chatlog_keeper 以源码目录随包分发（不参与 PyInstaller 静态分析），
# 这里扫描其全部 import，把用到的标准库/第三方模块补进 hiddenimports，
# 避免打包后 ImportError（如 ctypes.wintypes、html、zlib 等）。
_EXCLUDED = {
    "numpy", "PIL", "cv2", "easyocr", "paddleocr", "rapidocr_onnxruntime",
    "watchdog", "bs4", "tkinter", "test", "unittest", "pydoc_data",
}
_SKIP_IMPORTS = {
    "__future__", "chatlog_keeper", "gdb", "msvcrt", "winreg", "_winapi",
    "nt", "win32api", "win32con", "win32security", "Crypto", "Cryptodome",
    "zstandard",
}


def _ck_import_names():
    names = set()
    for dirpath, dirnames, filenames in os.walk(CK_PKG_SRC):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if not fn.endswith(".py"):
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
for _pkg in ("Crypto", "zstandard"):
    _cd, _cb, _ch = collect_all(_pkg)
    datas += _cd
    binaries += _cb
    hiddenimports += _ch

a = Analysis(
    [os.path.join(SPEC_DIR, "wxarchive_main.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 精简体积：chatlog_keeper 的 OCR/重型依赖均为懒加载，导出主链路不需要
    excludes=[
        "numpy", "PIL", "cv2", "easyocr", "paddleocr", "rapidocr_onnxruntime",
        "watchdog", "bs4", "tkinter", "test", "unittest", "pydoc_data",
        "webview.platforms.gtk", "webview.platforms.qt", "webview.platforms.cef",
        "webview.platforms.android", "webview.platforms.edgechromium",
        "webview.platforms.mshtml", "webview.platforms.win32",
        "webview.platforms.winforms",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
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
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="WxArchive",
)

app = BUNDLE(
    coll,
    name="WxArchive.app",
    icon=os.path.join(SPEC_DIR, "AppIcon.icns"),
    bundle_identifier="com.wxarchive.app",
    info_plist={
        "CFBundleDisplayName": "微信聊天记录导出",
        "CFBundleName": "微信聊天记录导出",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "CFBundleShortVersionString": "1.2.0",
        "CFBundleVersion": "1.2.0",
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "11.0",
        "NSHumanReadableCopyright": "微信聊天记录只读导出工具",
        "CFBundleDevelopmentRegion": "zh_CN",
        "NSPrincipalClass": "NSApplication",
    },
)
