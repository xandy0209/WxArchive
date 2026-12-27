"""命令行入口：wechat-export scan | export | web | config | app | keyrun"""
import argparse
import json
import sys
import time
from pathlib import Path

from . import __version__, config as cfgmod, core, runtime, scan as scanmod


def _log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def _parse_ids(spec, sessions):
    by_idx = {str(s["idx"]): s for s in sessions}
    picked = []
    seen = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            try:
                rng = range(int(a), int(b) + 1)
            except ValueError:
                raise SystemExit("无效序号范围: %s" % part)
        else:
            try:
                rng = [int(part)]
            except ValueError:
                raise SystemExit("无效序号: %s" % part)
        for i in rng:
            k = str(i)
            if k in by_idx and k not in seen:
                seen.add(k)
                picked.append((k, by_idx[k]["name"], by_idx[k]["cid"]))
    return picked


def _ensure_sessions(log=_log, force=False):
    doc = scanmod.load_sessions()
    if force or not doc.get("sessions"):
        doc = scanmod.scan(log=log)
    return doc["sessions"]


def cmd_scan(args):
    doc = scanmod.scan(log=_log)
    print("会话清单: %s / %s" % (scanmod.SESSIONS_JSON, scanmod.SESSIONS_CSV))
    print("共 %d 个会话，%d 条消息" % (doc["count"], sum(s["messages"] for s in doc["sessions"])))
    return 0


def cmd_export(args):
    cfg = cfgmod.load_config()
    out_dir = Path(args.out or cfg["out_dir"]).expanduser().resolve()
    try:
        months = core.parse_months_spec(args.months)
    except ValueError as e:
        raise SystemExit(str(e))
    sessions = _ensure_sessions()
    if args.all:
        convs = [(str(s["idx"]), s["name"], s["cid"]) for s in sessions]
    elif args.pick:
        convs = _parse_ids(args.pick, sessions)
        if not convs:
            raise SystemExit("--pick 没有匹配到任何会话")
    else:
        raise SystemExit("请指定导出范围：--all 或 --pick 1,3,5-8")
    log_path = Path(str(out_dir) + ".log")

    def log(msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        print(line, flush=True)
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def progress(ev):
        if ev.get("type") == "session" and ev.get("event") == "start":
            log("开始 %s %s（%d/%d）" % (ev.get("idx"), ev.get("name"), ev.get("done", 0) + 1, ev.get("total")))
        elif ev.get("type") == "stage":
            log("阶段: %s" % ev.get("stage"))

    log("导出 %d 个会话 -> %s（%s）" % (len(convs), out_dir, "续跑" if not args.force else "全新"))
    if months:
        log("备份年月：%s（仅导出所选年月内的消息）" % core.month_filter_label(months))
    summary = core.export_convs(convs, out_dir, resume=not args.force, log=log, progress=progress, months=months)
    print("\n完成: 本次导出 %d 个（请求 %d），归档共 %d 个会话, %d 个文件, 写入 %.1f MB" % (
        summary.get("run_completed", summary["sessions"]), summary.get("requested", summary["sessions"]),
        summary["sessions"], summary["files"], summary["written_bytes"] / 1048576.0))
    if summary.get("month_filter"):
        print("备份年月: %s（跳过所选年月无消息的会话 %d 个）" % (
            core.month_filter_label(summary["month_filter"]), summary.get("skipped_no_messages", 0)))
        for x in (summary.get("skipped") or []):
            print("  - 跳过 %s %s（所选年月无消息）" % (x.get("idx"), x.get("name")))
    gt = summary.get("gaps_totals") or {}
    print("缺口: 仅缩略图图片 %d、缺原件文件 %d、缺语音 %d、缺视频原件 %d、视频文件不完整 %d、缺表情 %d（详见 gaps.md）" % (
        gt.get("thumb_only_images", 0), gt.get("missing_files", 0),
        gt.get("missing_voices", 0),
        gt.get("missing_videos", gt.get("videos_metadata_only", 0)),
        gt.get("incomplete_videos", 0), gt.get("missing_emojis", 0)))
    if summary.get("failed"):
        print("失败 %d 个会话（可重跑续跑补齐）：" % len(summary["failed"]))
        for k, v in summary["failed"].items():
            print("  - %s %s: %s" % (v.get("idx"), v.get("name"), v.get("error")))
    print("归档入口: %s" % (out_dir / "index.html"))
    return 0


def cmd_web(args):
    from . import web as webmod
    cfg = cfgmod.load_config()
    port = args.port or cfg.get("port") or 8765
    webmod.serve(port=port, open_browser=not args.no_open)
    return 0


def cmd_app(args):
    from . import desktop
    return desktop.main()


def cmd_keyrun(args):
    from . import keytool
    return keytool.keyrun_main(args.ck_args)


def cmd_config(args):
    cfg = cfgmod.load_config()
    changed = False
    if args.out:
        cfg["out_dir"] = str(Path(args.out).expanduser().resolve())
        changed = True
    if args.port:
        cfg["port"] = int(args.port)
        changed = True
    if getattr(args, "auto_check_update", None) is not None:
        cfg["auto_check_update"] = (args.auto_check_update == "on")
        changed = True
    if changed:
        cfgmod.save_config(cfg)
        print("已保存配置: %s" % cfgmod.CONFIG_PATH)
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def cmd_update(args):
    from . import updater
    res = updater.check_update()
    if not res.get("ok"):
        print("检查更新失败：%s" % (res.get("error") or "未知错误"))
        return 1
    cur, latest = res["current"], res["latest"]
    if not res.get("has_update"):
        print("当前已是最新版本 v%s" % cur)
        return 0
    print("发现新版本 v%s（当前 v%s）" % (latest, cur))
    if res.get("published_at"):
        print("发布时间：%s" % res["published_at"])
    if res.get("url"):
        print("发布页：%s" % res["url"])
    notes = (res.get("notes") or "").strip()
    if notes:
        print("-" * 60)
        print(notes)
        print("-" * 60)
    if args.check:
        return 0
    if not runtime.FROZEN:
        print("提示：源码模式不支持自动替换，请前往发布页手动下载安装（或使用 --check 仅检查）。")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("非交互环境请加 --yes 确认自动升级。")
            return 0
        try:
            ans = input("是否立即下载并升级？[y/N] ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("已取消。")
            return 0
    last = {"pct": -1}
    def _prog(phase, done=0, total=0):
        if phase == "downloading":
            pct = int(done * 100 / total) if total else 0
            if pct // 5 != last["pct"]:
                last["pct"] = pct // 5
                print("\r正在下载更新包… %d%%（%.1f / %.1f MB）" % (
                    pct, done / 1048576.0, total / 1048576.0), end="", flush=True)
        elif phase == "verifying":
            print("\n正在校验 SHA256…", flush=True)
        elif phase == "extracting":
            print("正在解压更新包…", flush=True)
    try:
        st = updater.stage_update(res, progress=_prog)
    except Exception as e:
        print("\n升级失败：%s" % e)
        return 1
    print("更新包已就绪：%s" % (st.get("asset") or ""))
    r = updater.apply_update(st)
    if not r.get("ok"):
        print("无法自动替换：%s" % r.get("error"))
        return 1
    print("正在替换程序并重启，请稍候…")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="wechat-export",
        description="微信聊天记录只读导出工具（CLI + 本地 Web）")
    p.add_argument("--version", action="version", version="wechat-export " + __version__)
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("scan", help="扫描全部会话生成清单（sessions.json / sessions.csv）")
    sp.set_defaults(func=cmd_scan)

    ep = sub.add_parser("export", help="导出会话（--all 或 --pick）")
    ep.add_argument("--all", action="store_true", help="导出清单内全部会话")
    ep.add_argument("--pick", help="按清单序号导出，如 1,3,5-8")
    ep.add_argument("--out", help="输出目录（默认取配置）")
    ep.add_argument("--months", help="只导出指定年月的消息，如 2026-08 或 2026-08,2026-09 或 2026-08~2026-10 或 2026（整年）；默认全部")
    ep.add_argument("--force", action="store_true", help="清空输出目录后全新导出（默认续跑：跳过已导出）")
    ep.set_defaults(func=cmd_export)

    wp = sub.add_parser("web", help="启动本地 Web 界面（勾选会话 / 看进度）")
    wp.add_argument("--port", type=int, default=0, help="端口（默认 8765）")
    wp.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    wp.set_defaults(func=cmd_web)

    cp = sub.add_parser("config", help="查看 / 修改配置")
    cp.add_argument("--out", help="默认输出目录")
    cp.add_argument("--port", type=int, help="Web 端口")
    cp.add_argument("--auto-check-update", choices=["on", "off"], help="启动时是否自动检查更新（默认 on）")
    cp.set_defaults(func=cmd_config)

    up = sub.add_parser("update", help="检查并升级到最新版本（GitHub Release）")
    up.add_argument("--check", action="store_true", help="只检查是否有新版本，不下载")
    up.add_argument("--yes", "-y", action="store_true", help="确认下载并自动安装更新（不询问）")
    up.set_defaults(func=cmd_update)

    ap = sub.add_parser("app", help="启动桌面窗口（打包后的 .app 双击默认行为）")
    ap.set_defaults(func=cmd_app)

    kp = sub.add_parser("keyrun", help="增强：调用 chatlog-keeper（如 keyrun extract-key --source wechat --method active --data-root <xwechat_files>）")
    kp.add_argument("ck_args", nargs=argparse.REMAINDER)
    kp.set_defaults(func=cmd_keyrun)

    args = p.parse_args(argv)
    if getattr(args, "cmd", None) != "update":
        try:
            from . import updater
            updater.cleanup_staging()
        except Exception:
            pass
    if not getattr(args, "func", None):
        if runtime.FROZEN and argv is None:
            exe_stem = Path(sys.executable).stem.lower()
            if "cli" in exe_stem:
                # 命令行版 exe 不带参数运行 → 打印帮助
                p.print_help()
                return 0
            # 双击桌面 App（无子命令）→ 直接进桌面窗口
            return cmd_app(args)
        p.print_help()
        return 0
    return args.func(args) or 0
