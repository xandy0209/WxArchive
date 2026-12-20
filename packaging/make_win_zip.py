# -*- coding: utf-8 -*-
"""把 Windows 打包产物压成发布用 zip（并生成 .sha256）。

用法（项目根执行）：
  python packaging/make_win_zip.py --src dist/win/WxArchive --out-dir dist

zip 内结构：
  WxArchive-Windows/WxArchive.exe
  WxArchive-Windows/WxArchiveCLI.exe
  WxArchive-Windows/_internal/...
  WxArchive-Windows/README.txt   （packaging/使用说明-win.txt）
"""
import argparse
import hashlib
import os
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOP = "WxArchive-Windows"


def read_version():
    init = os.path.join(ROOT, "wxarchive", "__init__.py")
    with open(init, encoding="utf-8") as f:
        for line in f:
            if line.startswith("__version__"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("cannot read __version__")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(ROOT, "dist", "win", "WxArchive"))
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "dist"))
    ap.add_argument("--readme", default=os.path.join(HERE, "使用说明-win.txt"))
    args = ap.parse_args()

    src = os.path.abspath(args.src)
    if not os.path.isdir(src):
        raise SystemExit("missing build output: %s" % src)
    ver = read_version()
    os.makedirs(args.out_dir, exist_ok=True)
    out = os.path.join(args.out_dir, "WxArchive-%s-Windows-x64.zip" % ver)

    entries = []
    for folder, dirs, names in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for fn in sorted(names):
            if fn in (".DS_Store", "Thumbs.db") or fn.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(folder, fn)
            rel = os.path.relpath(full, src).replace("\\", "/")
            entries.append((full, TOP + "/" + rel))
    if os.path.isfile(args.readme):
        entries.append((args.readme, TOP + "/README.txt"))
    entries.sort(key=lambda x: x[1])

    if os.path.exists(out):
        os.remove(out)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for full, arc in entries:
            z.write(full, arc)

    h = hashlib.sha256()
    with open(out, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    size = os.path.getsize(out)
    with open(out + ".sha256", "w", encoding="utf-8") as f:
        f.write("%s  %s\n" % (h.hexdigest(), os.path.basename(out)))
    print("zip: %s" % out)
    print("size: %d bytes" % size)
    print("entries: %d" % len(entries))
    print("sha256: %s" % h.hexdigest())


if __name__ == "__main__":
    sys.exit(main())
