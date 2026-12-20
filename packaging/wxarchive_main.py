# -*- coding: utf-8 -*-
"""PyInstaller 入口：与 `python -m wxarchive` 等价；无子命令且为打包运行时直接进桌面窗口。"""
import os
import sys

if __name__ == "__main__":
    # 窗口化 App（console=False）下 stdout/stderr 可能为 None，兜底到 /dev/null 防止 print 崩溃
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    from wxarchive.cli import main
    sys.exit(main())
