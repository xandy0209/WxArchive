"""桌面版入口：本地 HTTP 服务 + pywebview 原生窗口（打包后的 .app / .exe 双击即用）。"""
import os
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

from . import config as cfgmod, runtime, web as webmod

APP_TITLE = "微信聊天记录导出"


def _clear_zone_identifiers():
    """Windows 专属：清除下载压缩包解压后继承的「网络来源标记」（Zone.Identifier ADS）。

    浏览器下载的 zip 在 Windows 上会给文件打上 Zone.Identifier；解压时标记被继承到每个文件，
    .NET 的 Assembly.LoadFrom 会拒绝加载带该标记的程序集，导致 pythonnet 初始化失败
    （Failed to resolve Python.Runtime.Loader.Initialize from ...Python.Runtime.dll）。
    启动时（import webview 之前）顺手清掉自身目录下所有文件的标记，失败文件忽略。
    只遍历文件（目录 ADS 不影响程序集加载），并跳过已被父目录覆盖的子树（onedir 下
    _MEIPASS = exe 目录/_internal，避免整棵 _internal 被走两遍）。
    """
    if not runtime.IS_WIN or not runtime.FROZEN:
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        delete_file = ctypes.WinDLL("kernel32", use_last_error=True).DeleteFileW
        delete_file.argtypes = [wintypes.LPCWSTR]
        delete_file.restype = wintypes.BOOL
    except Exception as e:
        runtime.log_line("zone identifier cleanup init failed: %r" % (e,))
        return 0
    roots = []
    for cand in (Path(sys.executable).resolve().parent, getattr(sys, "_MEIPASS", None)):
        if not cand:
            continue
        try:
            p = Path(cand).resolve()
        except OSError:
            continue
        if any(p == r or r in p.parents for r in roots):
            continue
        roots = [r for r in roots if p not in r.parents]
        roots.append(p)
    cleared = 0
    for root in roots:
        for dirpath, _dirnames, filenames in os.walk(str(root)):
            for fn in filenames:
                try:
                    lp = os.path.join(dirpath, fn)
                    if not lp.startswith("\\\\?\\"):
                        lp = "\\\\?\\" + lp
                    if delete_file(lp + ":Zone.Identifier"):
                        cleared += 1
                except Exception:
                    continue
    if cleared:
        runtime.log_line("cleared Zone.Identifier on %d files" % cleared)
    return cleared


class DesktopApi:
    """暴露给页面 JS 的 `window.pywebview.api.*`。

    ⚠️ 所有内部持有对象必须以下划线开头（私有属性）。
    pywebview 6.2.x 在页面导航完成时注入 JS 桥接对象，`webview.util.inject_pywebview()`
    里的 get_functions() 会递归内省 js_api 的**所有公开属性**（名字不以 `_` 开头且未标
    `_serializable = False` 的属性，类实例还会被继续展开）。曾把窗口存成公开属性
    `self.window`，内省便一路走进 Window → native（WinForms Form / WebView2 控件）的
    .NET 对象图：在持有 GIL 的注入线程里做大量跨线程/COM 访问（触发 RecursionError 风暴），
    同时 UI 线程靠 500ms 的 Python timer_tick 与阻塞式 Control.Invoke 回抢 GIL，
    形成循环等待 → 消息泵停摆 → Windows 把窗口置灰并显示「(未响应)」卡死数十秒乃至不恢复。
    所以这里只允许出现「公开方法」（会被暴露成 JS API）和「下划线私有属性」。
    """

    def __init__(self, base_url):
        self._base_url = base_url
        self._window = None

    def desktop_ready(self, info=None):
        runtime.log_line("desktop_ready %s" % (info if info is not None else ""))
        return {"ok": True, "version": __import__("wxarchive").__version__}

    def choose_out_dir(self, current=""):
        """弹出系统文件夹选择框，返回所选目录（取消返回空串）。"""
        import webview
        start = ""
        try:
            cand = Path(str(current or "").strip()).expanduser() if str(current or "").strip() else None
            if cand is None:
                cand = Path(cfgmod.load_config()["out_dir"]).expanduser()
            if cand.is_dir():
                start = str(cand)
            elif cand.parent.is_dir():
                start = str(cand.parent)
            else:
                start = str(Path.home())
        except Exception:
            start = str(Path.home())
        try:
            folder = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
            res = self._window.create_file_dialog(
                folder, directory=start, allow_multiple=False)
        except Exception as e:
            runtime.log_line("choose_out_dir error: %r" % (e,))
            return ""
        if not res:
            return ""
        if isinstance(res, (list, tuple)):
            return str(res[0]) if res else ""
        return str(res)

    def open_archive(self, rel="/files/index.html"):
        """在系统默认浏览器中打开归档页面（/files/…）。"""
        rel = str(rel or "/files/index.html")
        if rel.startswith("http://") or rel.startswith("https://"):
            url = rel
        else:
            url = self._base_url.rstrip("/") + "/" + rel.lstrip("/")
        try:
            webbrowser.open(url)
        except Exception as e:
            runtime.log_line("open_archive error: %r" % (e,))
        return True

    def open_ui_in_browser(self):
        """在系统默认浏览器中打开导出界面（完整浏览器能力兜底）。"""
        try:
            webbrowser.open(self._base_url)
        except Exception as e:
            runtime.log_line("open_ui_in_browser error: %r" % (e,))
        return True


def _alert(msg):
    """无终端时用系统弹窗提示启动错误。"""
    try:
        if runtime.IS_WIN:
            import ctypes
            text = str(msg)[:800]
            ctypes.windll.user32.MessageBoxW(0, text, APP_TITLE, 0x10)
            return
        import subprocess
        safe = str(msg).replace("\\", " ").replace('"', "'")[:400]
        subprocess.run(
            ["osascript", "-e",
             'display alert "%s" message "%s" as critical' % (APP_TITLE, safe)],
            capture_output=True, timeout=20)
    except Exception:
        pass


def run():
    """启动本地服务 + 原生窗口（须在主线程调用，阻塞直到窗口关闭）。"""
    runtime.log_line("desktop start frozen=%s platform=%s account=%s user_dir=%s wx_root=%s" % (
        runtime.FROZEN, sys.platform, runtime.ACCOUNT, runtime.USER_DIR, runtime.WX_ROOT))
    try:
        from . import updater
        updater.cleanup_staging()
    except Exception:
        pass
    if runtime.IS_WIN and runtime.FROZEN:
        _t0 = time.time()
        try:
            _n = _clear_zone_identifiers()
            runtime.log_line("zone identifier cleanup done: cleared=%d in %.2fs" % (_n, time.time() - _t0))
        except Exception as e:
            runtime.log_line("zone identifier cleanup failed: %r" % (e,))
    cfg = cfgmod.load_config()
    httpd, port = webmod.make_server(cfg.get("port") or 8765)
    base_url = "http://127.0.0.1:%d/" % port
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    t.start()
    runtime.log_line("http server on %s" % base_url)
    window_failed = False
    try:
        try:
            import webview
            api = DesktopApi(base_url)
            win = webview.create_window(
                APP_TITLE, base_url, js_api=api,
                width=1200, height=800, min_size=(960, 640),
                background_color="#f4f5f7")
            api._window = win
            runtime.log_line("native window created; starting webview loop")
            webview.start()
            runtime.log_line("webview loop finished")
        except Exception as e:
            # 原生窗口不可用（如 Windows 缺少 WebView2 Runtime）时，用默认浏览器打开界面兜底
            runtime.log_line("webview unavailable: %r" % (e,))
            if not runtime.IS_WIN:
                raise
            window_failed = True
            try:
                webbrowser.open(base_url)
            except Exception:
                pass
            msg = str(e)
            low_msg = msg.lower()
            if ("python.runtime" in low_msg or "failed to resolve" in low_msg
                    or "pythonnet" in low_msg or "clr_loader" in low_msg):
                text = (
                    "原生窗口组件加载失败（系统 .NET 拒绝加载程序集，常见于从浏览器下载的压缩包解压后），"
                    "已改用默认浏览器打开导出界面：\n%s\n\n"
                    "可先关闭本程序，再尝试：右键下载的 zip → 属性 → 勾选「解除锁定」→ 重新解压后运行；"
                    "或在该文件夹打开 PowerShell 执行：Get-ChildItem -Recurse -File | Unblock-File\n\n%s"
                    % (base_url, msg)
                )
            else:
                text = "原生窗口启动失败，已改用默认浏览器打开导出界面：\n%s\n\n%s" % (base_url, msg)
            _alert(text)
            # 保持本地服务运行，直到进程被结束
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        runtime.log_line("desktop exit fallback=%s" % window_failed)
    return 0


def main():
    try:
        return run()
    except Exception as e:
        runtime.log_line("desktop fatal: %s\n%s" % (e, traceback.format_exc()))
        _alert("启动失败：%s\n详情见日志 %s" % (e, runtime.LOG_PATH))
        return 1
