"""桌面版入口：本地 HTTP 服务 + pywebview 原生窗口（打包后的 .app / .exe 双击即用）。"""
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

from . import config as cfgmod, runtime, web as webmod

APP_TITLE = "微信聊天记录导出"


class DesktopApi:
    """暴露给页面 JS 的 `window.pywebview.api.*`。"""

    def __init__(self, base_url):
        self.base_url = base_url
        self.window = None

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
            res = self.window.create_file_dialog(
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
            url = self.base_url.rstrip("/") + "/" + rel.lstrip("/")
        try:
            webbrowser.open(url)
        except Exception as e:
            runtime.log_line("open_archive error: %r" % (e,))
        return True

    def open_ui_in_browser(self):
        """在系统默认浏览器中打开导出界面（完整浏览器能力兜底）。"""
        try:
            webbrowser.open(self.base_url)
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
            api.window = win
            webview.start()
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
            _alert("原生窗口启动失败，已改用默认浏览器打开导出界面：\n%s\n\n%s" % (base_url, e))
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
