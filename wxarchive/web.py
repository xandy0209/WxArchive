"""本地 Web 界面：会话清单勾选 → 后台导出 → 进度/结果。"""
import json
import re
import mimetypes
import shutil
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

from . import config as cfgmod, core, runtime, scan as scanmod, updater

JOB_LOCK = threading.Lock()
JOB = {}
CANCEL = {"flag": False}

UPDATE_LOCK = threading.Lock()
UPDATE = {"running": False, "phase": "idle", "done": 0, "total": 0,
          "error": "", "version": "", "staging": None, "asset": ""}


def _update_snap():
    with UPDATE_LOCK:
        return {
            "running": bool(UPDATE["running"]), "phase": UPDATE["phase"],
            "done": UPDATE["done"], "total": UPDATE["total"],
            "error": UPDATE["error"], "version": UPDATE["version"],
            "asset": UPDATE["asset"], "ready": UPDATE["phase"] == "ready",
            "applying": UPDATE["phase"] == "applying",
            "frozen": runtime.FROZEN, "current": updater.current_version(),
        }


def _discard_staging():
    old = UPDATE.get("staging")
    if old and old.get("stage_dir"):
        try:
            shutil.rmtree(old["stage_dir"], ignore_errors=True)
        except Exception:
            pass


def _update_job():
    """后台线程：重新查询最新 Release → 下载/校验/解压更新包。"""
    try:
        res = updater.check_update()
        if not res.get("ok"):
            raise updater.UpdateError(res.get("error") or "检查更新失败")
        if not res.get("has_update"):
            raise updater.UpdateError("当前已是最新版本 v%s" % (res.get("current") or ""))

        def prog(phase, done=0, total=0):
            with UPDATE_LOCK:
                UPDATE.update({"phase": phase, "done": int(done or 0), "total": int(total or 0)})

        st = updater.stage_update(res, progress=prog)
        with UPDATE_LOCK:
            tot = UPDATE["total"] or st.get("size") or 0
            UPDATE.update({"phase": "ready", "done": tot, "total": tot,
                           "staging": st, "version": res.get("latest") or "",
                           "asset": st.get("asset") or "", "error": ""})
    except Exception as e:
        runtime.log_line("update job failed: %r" % (e,))
        with UPDATE_LOCK:
            UPDATE.update({"phase": "error", "error": str(e) or "升级失败"})
    finally:
        with UPDATE_LOCK:
            UPDATE["running"] = False


def _reset_job():
    JOB.clear()
    JOB.update({
        "running": False, "phase": "idle", "total": 0, "done": 0, "current": "",
        "started_at": None, "finished_at": None,
        "log": [], "rows": [], "result": None, "error": None,
        "out_dir": None, "months": None,
    })


_reset_job()


def _snap():
    with JOB_LOCK:
        return {
            "running": JOB["running"], "phase": JOB["phase"], "total": JOB["total"],
            "done": JOB["done"], "current": JOB["current"],
            "started_at": JOB["started_at"], "finished_at": JOB["finished_at"],
            "log": JOB["log"][-160:], "rows": JOB["rows"][-40:],
            "result": JOB["result"], "error": JOB["error"],
            "out_dir": JOB["out_dir"], "months": JOB.get("months"),
        }


def _exported_info(out_dir):
    info = {"cids": [], "dirs": [], "completed": False, "out_dir": str(out_dir),
            "exists": Path(out_dir).exists()}
    st = Path(out_dir) / "state.json"
    if st.exists():
        try:
            d = json.loads(st.read_text(encoding="utf-8"))
            recs = d.get("sessions") or {}
            info["cids"] = [v.get("cid") for v in recs.values() if v.get("cid")]
            info["dirs"] = [v.get("dir") for v in recs.values() if v.get("dir")]
            info["completed"] = bool(d.get("completed"))
        except Exception:
            pass
    return info


def _run_job(convs, out_dir, months=None):
    def log(msg):
        with JOB_LOCK:
            JOB["log"].append("[%s] %s" % (time.strftime("%H:%M:%S"), msg))
            if len(JOB["log"]) > 500:
                del JOB["log"][:200]

    def progress(ev):
        t = ev.get("type")
        with JOB_LOCK:
            if t == "start":
                JOB["total"] = ev.get("total", 0)
                JOB["phase"] = "export"
            elif t == "session":
                evn = ev.get("event")
                if evn == "start":
                    JOB["current"] = "%s %s" % (ev.get("idx"), ev.get("name"))
                    JOB["done"] = ev.get("done", 0)
                else:
                    JOB["done"] = ev.get("done", 0)
                    JOB["current"] = ""
                    JOB["rows"].append({
                        "idx": ev.get("idx"), "name": ev.get("name"),
                        "messages": ev.get("messages"), "status": evn,
                        "error": ev.get("error"), "reason": ev.get("reason"),
                    })
            elif t == "stage":
                JOB["phase"] = "正在生成归档索引与校验清单…" if ev.get("stage") == "write_archives" else str(ev.get("stage"))
            elif t == "done":
                JOB["phase"] = "finishing"

    try:
        if months:
            log("备份年月：%s（仅导出所选年月内的消息）" % core.month_filter_label(months))
        summary = core.export_convs(convs, out_dir, resume=True, log=log, progress=progress,
                                    cancelled=lambda: CANCEL["flag"], months=months)
        with JOB_LOCK:
            JOB["result"] = summary
            JOB["phase"] = "done"
    except Exception as e:
        log("导出出错: %s" % e)
        for ln in traceback.format_exc().splitlines()[-8:]:
            log("    " + ln)
        with JOB_LOCK:
            JOB["error"] = str(e)
            JOB["phase"] = "error"
    finally:
        with JOB_LOCK:
            JOB["running"] = False
            JOB["current"] = ""
            JOB["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


class Handler(BaseHTTPRequestHandler):
    server_version = "wechat-export/1.0"

    def log_message(self, fmt, *args):
        return

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        p = urlparse(self.path).path
        cfg = cfgmod.load_config()
        if p in ("/", "/index.html"):
            page = runtime.WEBUI_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
            return
        if p == "/api/state":
            doc = scanmod.load_sessions()
            sessions = doc.get("sessions") or []
            out_dir = cfg["out_dir"]
            return self._json({
                "sessions": sessions, "count": len(sessions),
                "scanned_at": doc.get("scanned_at"),
                "config": cfg, "exported": _exported_info(out_dir),
                "job": _snap(), "key": core.key_status(),
                "desktop": runtime.FROZEN, "frozen": runtime.FROZEN,
                "auto_check_update": bool(cfg.get("auto_check_update", True)),
                "version": __import__("wxarchive").__version__,
            })
        if p == "/api/job":
            return self._json(_snap())
        if p == "/api/update/status":
            return self._json(_update_snap())
        if p == "/api/update/check":
            qs = parse_qs(urlparse(self.path).query)
            auto = "1" in (qs.get("auto") or [])
            if auto and not cfg.get("auto_check_update", True):
                return self._json({"ok": True, "skipped": True,
                                   "current": updater.current_version()})
            res = updater.check_update()
            return self._json({k: v for k, v in res.items() if not k.startswith("_")})
        if p.startswith("/files/"):
            return self._serve_file(cfg, p[len("/files/"):])
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        p = urlparse(self.path).path
        body = self._read_body()
        cfg = cfgmod.load_config()
        if p == "/api/scan":
            if JOB["running"]:
                return self._json({"ok": False, "error": "任务进行中，请稍后再扫描"}, 409)
            try:
                doc = scanmod.scan(log=lambda m: None)
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json({"ok": True, "sessions": doc["sessions"], "count": doc["count"],
                               "scanned_at": doc["scanned_at"], "config": cfg,
                               "exported": _exported_info(cfg["out_dir"]), "job": _snap()})
        if p == "/api/export":
            if JOB["running"]:
                return self._json({"ok": False, "error": "已有导出任务在进行中"}, 409)
            ids = [str(x) for x in (body.get("ids") or [])]
            if not ids:
                return self._json({"ok": False, "error": "请先勾选要导出的会话"}, 400)
            doc = scanmod.load_sessions()
            sessions = doc.get("sessions") or []
            if not sessions:
                return self._json({"ok": False, "error": "会话清单为空，请先点击“重新扫描”"}, 400)
            idset = set(ids)
            convs = [(str(s["idx"]), s["name"], s["cid"]) for s in sessions if str(s["idx"]) in idset]
            if not convs:
                return self._json({"ok": False, "error": "未匹配到所选会话，请重新扫描"}, 400)
            raw_months = body.get("months")
            months = None
            if raw_months not in (None, "", []):
                try:
                    if isinstance(raw_months, str):
                        months = core.parse_months_spec(raw_months)
                    elif isinstance(raw_months, list):
                        months = core.normalize_months(raw_months)
                    else:
                        return self._json({"ok": False, "error": "months 参数格式不正确"}, 400)
                except ValueError as e:
                    return self._json({"ok": False, "error": str(e)}, 400)
            out_dir = str(body.get("out_dir") or "").strip() or cfg["out_dir"]
            out_dir = str(Path(out_dir).expanduser())
            cfg["out_dir"] = out_dir
            cfgmod.save_config(cfg)
            with JOB_LOCK:
                _reset_job()
                JOB["running"] = True
                JOB["phase"] = "starting"
                JOB["total"] = len(convs)
                JOB["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                JOB["out_dir"] = out_dir
                JOB["months"] = months
            CANCEL["flag"] = False
            t = threading.Thread(target=_run_job, args=(convs, out_dir, months), daemon=True)
            t.start()
            return self._json({"ok": True, "total": len(convs), "out_dir": out_dir,
                               "months": months, "month_filter": months})
        if p == "/api/config":
            if "out_dir" in body and str(body["out_dir"]).strip():
                cfg["out_dir"] = str(Path(str(body["out_dir"]).strip()).expanduser())
            cfg.pop("upload", None)
            cfgmod.save_config(cfg)
            return self._json({"ok": True, "config": cfg})
        if p == "/api/cancel":
            CANCEL["flag"] = True
            return self._json({"ok": True})
        if p == "/api/update/download":
            with UPDATE_LOCK:
                if UPDATE["running"] or UPDATE["phase"] in ("downloading", "verifying", "extracting", "starting"):
                    return self._json({"ok": False, "error": "更新包正在下载中，请稍候"})
                if UPDATE["phase"] == "ready" and UPDATE.get("staging"):
                    return self._json({"ok": True, "ready": True})
                _discard_staging()
                UPDATE.update({"running": True, "phase": "starting", "done": 0, "total": 0,
                               "error": "", "staging": None, "version": "", "asset": ""})
            threading.Thread(target=_update_job, daemon=True).start()
            return self._json({"ok": True})
        if p == "/api/update/apply":
            if JOB["running"]:
                return self._json({"ok": False, "error": "导出任务进行中，请等待导出完成后再升级"}, 409)
            with UPDATE_LOCK:
                if UPDATE["phase"] != "ready" or not UPDATE.get("staging"):
                    return self._json({"ok": False, "error": "更新包尚未就绪，请重新下载"}, 400)
                st = UPDATE["staging"]
                UPDATE["phase"] = "applying"
            r = updater.apply_update(st)
            if not r.get("ok"):
                with UPDATE_LOCK:
                    UPDATE["phase"] = "ready"
                return self._json({"ok": False, "error": r.get("error") or "无法自动升级"})
            updater.exit_soon(1.8)
            return self._json({"ok": True, "restarting": True})
        if p == "/api/update/reset":
            with UPDATE_LOCK:
                if UPDATE["running"]:
                    return self._json({"ok": False, "error": "更新正在进行中，请稍候"})
                _discard_staging()
                UPDATE.update({"running": False, "phase": "idle", "done": 0, "total": 0,
                               "error": "", "staging": None, "version": "", "asset": ""})
            return self._json({"ok": True})
        if p == "/api/extract-key":
            if JOB["running"]:
                return self._json({"ok": False, "error": "任务进行中，请稍后再获取密钥"}, 409)
            try:
                from . import keytool
                res = keytool.extract_key(method=str(body.get("method") or "auto"), data_root=str(runtime.WX_ROOT))
                ok = bool(res.get("ok"))
                msg = keytool.explain_result(res)
            except Exception as e:
                runtime.log_line("extract_key route exception: %r" % (e,))
                res = {"ok": False, "error": str(e)}
                ok = False
                msg = "获取密钥失败：%s" % e
            ks = core.key_status()
            return self._json({"ok": ok, "result": res, "message": msg, "key": ks})
        return self._json({"error": "not found"}, 404)

    def _serve_file(self, cfg, rel):
        out_dir = Path(cfg["out_dir"]).resolve()
        rel = unquote(rel)
        try:
            target = (out_dir / rel).resolve()
            target.relative_to(out_dir)
        except (ValueError, OSError):
            return self._json({"error": "forbidden"}, 403)
        if target.is_dir():
            target = target / "index.html"
        if not target.exists() or not target.is_file():
            return self._json({"error": "not found", "path": str(target)}, 404)
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix.lower() in (".html", ".htm"):
            ctype = "text/html; charset=utf-8"
        elif target.suffix.lower() == ".json":
            ctype = "application/json; charset=utf-8"
        elif target.suffix.lower() == ".mp4":
            ctype = "video/mp4"
        size = target.stat().st_size
        # Range 请求（视频拖动进度条需要）：bytes=start-end，支持单段
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
        if m and size > 0:
            if m.group(1) == "" and m.group(2):
                n = int(m.group(2))
                start = max(0, size - n)
            elif m.group(1) != "":
                start = int(m.group(1))
            if m.group(2) != "" and m.group(1) != "":
                end = min(int(m.group(2)), size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = max(0, end - start + 1) if size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not length:
            return
        try:
            with open(str(target), "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def make_server(port=8765):
    """在 127.0.0.1 上绑定端口（从 port 起尝试 20 个），返回 (httpd, 实际端口)。"""
    last_err = None
    for p in range(int(port), int(port) + 20):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            httpd.daemon_threads = True
            return httpd, p
        except OSError as e:
            last_err = e
            continue
    raise SystemExit("端口 %d~%d 均被占用: %s" % (port, port + 19, last_err))


def serve(port=8765, open_browser=True):
    httpd, port = make_server(port)
    url = "http://127.0.0.1:%d/" % port
    print("wechat-export web: %s  （Ctrl+C 退出）" % url, flush=True)
    if open_browser:
        try:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        httpd.server_close()
