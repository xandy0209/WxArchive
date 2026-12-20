# -*- coding: utf-8 -*-
"""生成桌面 App 图标（1024 master → AppIcon.icns）。用法：python packaging/make_icon.py

图案：绿色渐变圆角方块 + 白色聊天气泡（三个绿点）+ 右下角琥珀色「归档/下载」徽章
（向下箭头 + 托盘），表达「把聊天记录导出归档」。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
OUT_ICNS = HERE / "AppIcon.icns"
OUT_PNG = HERE / "AppIcon-1024.png"

S = 1024          # 输出尺寸
SS = 2            # 超采样倍数（2048 画完再 LANCZOS 缩回 1024）


def k(v):
    return int(round(v * SS))


def vertical_gradient(w, h, top, bottom):
    """返回 w×h 的 RGBA 竖向渐变图（先生成 1px 竖条再拉伸，快）。"""
    strip = Image.new("RGBA", (1, h))
    px = strip.load()
    for y in range(h):
        t = y / max(1, h - 1)
        c = tuple(int(round(top[i] + (bottom[i] - top[i]) * t)) for i in range(3))
        px[0, y] = c + (255,)
    return strip.resize((w, h), Image.BILINEAR)


def paste_shape(base, mask, fill_img):
    base.paste(fill_img, (0, 0), mask)


def make_master():
    W = S * SS
    img = Image.new("RGBA", (W, W), (0, 0, 0, 0))

    # ---------- 背景圆角方块（内容区 824，四周留 100，符合 macOS 图标网格） ----------
    inset, radius = 100, 186
    box = (k(inset), k(inset), k(S - inset), k(S - inset))
    mask = Image.new("L", (W, W), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=k(radius), fill=255)
    grad = vertical_gradient(W, W, (44, 214, 130), (3, 150, 78))
    paste_shape(img, mask, grad)

    # 左上柔光 + 右下轻微压暗，做出体积感
    hi = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    ImageDraw.Draw(hi).ellipse((k(120), k(20), k(760), k(470)), fill=(255, 255, 255, 52))
    hi = hi.filter(ImageFilter.GaussianBlur(k(80)))
    hi.putalpha(Image.composite(hi.getchannel("A"), Image.new("L", (W, W), 0), mask))
    img = Image.alpha_composite(img, hi)

    lo = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    ImageDraw.Draw(lo).ellipse((k(300), k(700), k(1000), k(1100)), fill=(0, 78, 40, 70))
    lo = lo.filter(ImageFilter.GaussianBlur(k(90)))
    lo.putalpha(Image.composite(lo.getchannel("A"), Image.new("L", (W, W), 0), mask))
    img = Image.alpha_composite(img, lo)

    # ---------- 白色聊天气泡（含左下小尾巴） ----------
    b_x1, b_y1, b_x2, b_y2 = 188, 206, 796, 604
    b_r = 128
    tail = [(284, 566), (256, 744), (438, 590)]

    def bubble_mask():
        m = Image.new("L", (W, W), 0)
        d = ImageDraw.Draw(m)
        d.rounded_rectangle((k(b_x1), k(b_y1), k(b_x2), k(b_y2)), radius=k(b_r), fill=255)
        d.polygon([(k(x), k(y)) for x, y in tail], fill=255)
        return m

    bmask = bubble_mask()

    # 气泡投影（落在背景上，裁切到圆角方块内）
    shm = bmask.filter(ImageFilter.GaussianBlur(k(24)))
    shm = Image.composite(shm, Image.new("L", (W, W), 0), mask)
    shm = shm.point(lambda a: int(a * 0.42))
    sh_off = Image.new("L", (W, W), 0)
    sh_off.paste(shm, (0, k(20)))
    sh_layer = Image.new("RGBA", (W, W), (0, 72, 38, 0))
    sh_layer.putalpha(sh_off)
    img = Image.alpha_composite(img, sh_layer)

    # 气泡本体：白色略带顶部亮/底部微灰的渐变
    bub = vertical_gradient(W, W, (255, 255, 255), (238, 247, 242))
    img.paste(bub, (0, 0), bmask)

    # 气泡内三个绿色圆点
    d = ImageDraw.Draw(img)
    dot_r = 35
    dot_y = 404
    for cx in (398, 492, 586):
        d.ellipse((k(cx - dot_r), k(dot_y - dot_r), k(cx + dot_r), k(dot_y + dot_r)),
                  fill=(7, 193, 96, 255))

    # ---------- 右下角琥珀色归档/下载徽章 ----------
    bx, by = 728, 692
    outer_r, inner_r = 152, 126
    ring = Image.new("L", (W, W), 0)
    ImageDraw.Draw(ring).ellipse((k(bx - outer_r), k(by - outer_r), k(bx + outer_r), k(by + outer_r)), fill=255)

    # 徽章投影（落在气泡/背景上）
    bsh = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    bsh.paste((0, 86, 46, 95), (0, 0), ring)
    bsh = bsh.filter(ImageFilter.GaussianBlur(k(16)))
    bsh_off = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    bsh_off.paste(bsh, (0, k(12)))
    img = Image.alpha_composite(img, bsh_off)

    # 白色圆环
    img.paste((255, 255, 255, 255), (0, 0), ring)

    # 内圆：琥珀渐变
    inner = Image.new("L", (W, W), 0)
    ImageDraw.Draw(inner).ellipse(
        (k(bx - inner_r), k(by - inner_r), k(bx + inner_r), k(by + inner_r)), fill=255)
    amber = vertical_gradient(W, W, (255, 203, 84), (255, 146, 16))
    img.paste(amber, (0, 0), inner)

    # 内圆顶部柔光
    gh = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    ImageDraw.Draw(gh).ellipse((k(bx - 108), k(by - 142), k(bx + 108), k(by - 34)), fill=(255, 255, 255, 80))
    gh = gh.filter(ImageFilter.GaussianBlur(k(22)))
    gh.putalpha(Image.composite(gh.getchannel("A"), Image.new("L", (W, W), 0), inner))
    img = Image.alpha_composite(img, gh)

    # 白色下载箭头 + 托盘
    g = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    gd = ImageDraw.Draw(g)
    white = (255, 255, 255, 255)

    def rline(p1, p2, width, fill):
        gd.line([(k(p1[0]), k(p1[1])), (k(p2[0]), k(p2[1]))], fill=fill, width=k(width))
        r = width / 2.0
        for p in (p1, p2):
            gd.ellipse((k(p[0] - r), k(p[1] - r), k(p[0] + r), k(p[1] + r)), fill=fill)

    # 箭杆
    rline((bx, 632), (bx, 724), 34, white)
    # 箭头两翼
    rline((bx - 38, 694), (bx, 732), 32, white)
    rline((bx + 38, 694), (bx, 732), 32, white)
    # 托盘横条
    gd.rounded_rectangle((k(bx - 62), k(766), k(bx + 62), k(788)), radius=k(11), fill=white)
    img = Image.alpha_composite(img, g)

    return img.resize((S, S), Image.LANCZOS)


def main():
    master = make_master()
    master.save(OUT_PNG)
    iconset = HERE / "AppIcon.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir()
    specs = [(16, "icon_16x16.png"), (32, "icon_16x16@2x.png"),
             (32, "icon_32x32.png"), (64, "icon_32x32@2x.png"),
             (128, "icon_128x128.png"), (256, "icon_128x128@2x.png"),
             (256, "icon_256x256.png"), (512, "icon_256x256@2x.png"),
             (512, "icon_512x512.png"), (1024, "icon_512x512@2x.png")]
    for size, name in specs:
        master.resize((size, size), Image.LANCZOS).save(iconset / name)
    r = subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(OUT_ICNS)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print("iconutil failed:", r.stderr)
        return 1
    shutil.rmtree(iconset)
    print("OK", OUT_ICNS, OUT_ICNS.stat().st_size)
    return 0


if __name__ == "__main__":
    sys.exit(main())
