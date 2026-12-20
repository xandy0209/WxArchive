"""跨平台媒体辅助：wxgf（HEVC 容器）转 JPEG / 动画 GIF、SILK 语音解码。

- macOS 打包版优先使用 tools/bin 下的预编译工具（VideoToolbox / silk_decoder），本模块作为兜底；
- Windows 版无 VideoToolbox：在 Python 里解析 wxgf 中的 HEVC Annex-B 码流，再调用 ffmpeg
  （打包时内置 imageio-ffmpeg 的 ffmpeg.exe）解码为 JPEG 帧并合成 GIF；SILK 语音用 pilk 解码。
所有函数只做本机离线处理，不联网。
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import runtime

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_FFMPEG_CACHE = None
_FFMPEG_TRIED = False


# ---------------------------------------------------------------- wxgf / HEVC

def _find_start_codes(data):
    res = []
    i = 0
    n = len(data)
    while i + 2 < n:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            s = i
            if i > 0 and data[i - 1] == 0:
                s = i - 1
            res.append(s)
            i += 3
        else:
            i += 1
    return res


def _parse_nals(data):
    """提取合法 HEVC NAL（跳过 wxgf 容器元数据块里的伪起始码）。"""
    sc = _find_start_codes(data)
    if not sc:
        return []
    out = []
    for idx, s in enumerate(sc):
        end = sc[idx + 1] if idx + 1 < len(sc) else len(data)
        p = s
        while p < end and data[p] == 0:
            p += 1
        if p >= end or data[p] != 1:
            continue
        p += 1
        if p >= end:
            continue
        nal = bytes(data[p:end])
        if len(nal) < 2:
            continue
        # forbidden_zero_bit 必须为 0；nuh_temporal_id_plus1 必须非 0
        if (nal[0] & 0x80) != 0:
            continue
        if (nal[1] & 0x07) == 0:
            continue
        t = (nal[0] >> 1) & 0x3F
        out.append((t, nal))
    return out


def extract_hevc_stream(data):
    """从 wxgf 容器（或任意裸 Annex-B 字节）提取干净的 HEVC Annex-B 码流。

    与 tools/bin/wxgfx2img.swift 相同的解析思路：找到后面跟着 SPS/PPS 的 VPS，
    保留 VPS/SPS/PPS 与全部 VCL 片段（类型 < 32），跳过元数据与 SEI。失败返回 None。
    """
    nals = _parse_nals(bytes(data or b""))
    if not nals:
        return None
    start = -1
    for i, (t, _b) in enumerate(nals):
        if t != 32:
            continue
        has_s = has_p = False
        j = i + 1
        while j < min(len(nals), i + 12):
            if nals[j][0] == 33:
                has_s = True
            elif nals[j][0] == 34:
                has_p = True
            if has_s and has_p:
                break
            j += 1
        if has_s and has_p:
            start = i
            break
    if start < 0:
        return None
    vps = sps = pps = None
    slices = []
    for t, nal in nals[start:]:
        if t == 32:
            vps = nal
        elif t == 33:
            sps = nal
        elif t == 34:
            pps = nal
        elif t in (39, 40):
            continue
        elif t < 32:
            slices.append(nal)
    if not (vps and sps and pps and slices):
        return None
    parts = [vps, sps, pps] + slices
    return b"".join(b"\x00\x00\x00\x01" + n for n in parts)


def ffmpeg_exe():
    """定位可用的 ffmpeg：环境变量 → imageio-ffmpeg 自带 → tools/bin → PATH。"""
    global _FFMPEG_CACHE, _FFMPEG_TRIED
    if _FFMPEG_TRIED:
        return _FFMPEG_CACHE
    _FFMPEG_TRIED = True
    cands = []
    for key in ("WXARCHIVE_FFMPEG", "FFMPEG"):
        env = (os.environ.get(key) or "").strip()
        if env:
            cands.append(Path(env))
    try:
        import imageio_ffmpeg
        p = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if p.is_file():
            cands.append(p)
    except Exception:
        pass
    for name in ("ffmpeg.exe", "ffmpeg"):
        cands.append(runtime.BIN_DIR / name)
    try:
        if runtime.BIN_DIR.is_dir():
            for pat in ("ffmpeg*.exe", "ffmpeg-*"):
                cands.extend(sorted(runtime.BIN_DIR.glob(pat)))
    except OSError:
        pass
    w = shutil.which("ffmpeg")
    if w:
        cands.append(Path(w))
    for c in cands:
        try:
            if c.is_file():
                _FFMPEG_CACHE = str(c)
                return _FFMPEG_CACHE
        except OSError:
            continue
    _FFMPEG_CACHE = None
    return None


def _decode_frames(stream, workdir, max_frames):
    """把 HEVC 码流解码为 JPEG 帧序列，返回按帧序排列的路径列表。"""
    ff = ffmpeg_exe()
    if not ff:
        return []
    inp = workdir / "in.hevc"
    inp.write_bytes(stream)
    pattern = workdir / "frame_%04d.jpg"
    cmd = [
        ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "hevc", "-i", str(inp),
        "-frames:v", str(int(max_frames)), "-q:v", "2", str(pattern),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120,
                       creationflags=_NO_WINDOW)
    except Exception:
        return []
    return sorted(workdir.glob("frame_*.jpg"))


def _nonwhite_ratio(path):
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        im.thumbnail((64, 64))
        px = list(im.getdata())
        if not px:
            return 0.0
        nw = sum(1 for r, g, b in px if r < 240 or g < 240 or b < 240)
        return float(nw) / float(len(px))
    except Exception:
        return 0.0


def wxgf_to_jpeg(data):
    """wxgf（HEVC 静图/首帧）→ JPEG 字节；多帧时挑选非白内容最多的一帧（对齐 hevc2jpg）。
    失败返回 None。"""
    stream = extract_hevc_stream(data)
    if not stream:
        return None
    with tempfile.TemporaryDirectory(prefix="wxgf-") as td:
        frames = _decode_frames(stream, Path(td), 40)
        if not frames:
            return None
        best_bytes = None
        best_score = -1.0
        for p in frames:
            try:
                b = p.read_bytes()
            except OSError:
                continue
            if len(b) <= 500:
                continue
            sc = _nonwhite_ratio(p)
            if sc > best_score:
                best_score = sc
                best_bytes = b
        if best_bytes and best_bytes[:3] == b"\xff\xd8\xff":
            return best_bytes
        return None


def wxgf_to_emoji(data):
    """wxgf 表情（可多帧）→ (ext, bytes, note)。单帧 JPEG；多帧动画 GIF（100ms/帧，无限循环）。"""
    stream = extract_hevc_stream(data)
    if not stream:
        return None, None, "wxgf 无有效 HEVC 码流"
    with tempfile.TemporaryDirectory(prefix="wxgf-") as td:
        frames = _decode_frames(stream, Path(td), 200)
        if not frames:
            ff = ffmpeg_exe()
            return None, None, ("wxgf 转换失败（未找到 ffmpeg）" if not ff
                                else "wxgf 转换失败（ffmpeg 解码无输出）")
        if len(frames) == 1:
            try:
                b = frames[0].read_bytes()
            except OSError:
                b = b""
            if b[:3] == b"\xff\xd8\xff":
                return "jpg", b, ""
            return None, None, "wxgf 转换失败（单帧读取失败）"
        try:
            from PIL import Image
            ims = []
            for p in frames:
                try:
                    ims.append(Image.open(p).convert("RGB").copy())
                except Exception:
                    continue
            if not ims:
                return None, None, "wxgf 转换失败（帧读取失败）"
            if len(ims) == 1:
                buf = io.BytesIO()
                ims[0].save(buf, format="JPEG", quality=90)
                return "jpg", buf.getvalue(), ""
            buf = io.BytesIO()
            ims[0].save(buf, format="GIF", save_all=True, append_images=ims[1:],
                        duration=100, loop=0, disposal=2, optimize=True)
            return "gif", buf.getvalue(), ""
        except Exception as e:
            return None, None, "wxgf 合成 GIF 失败: %s" % e


# ---------------------------------------------------------------- SILK 语音

def silk_to_pcm(vblob):
    """解码 SILK_V3 语音为 24kHz/16bit/mono PCM 字节（Windows 用 pilk）；失败返回 None。"""
    if not vblob:
        return None
    try:
        from pilk import SilkDecoder
    except Exception:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="silk-") as td:
            sp = Path(td) / "in.silk"
            pp = Path(td) / "out.pcm"
            sp.write_bytes(vblob)
            SilkDecoder(pcm_rate=24000).decode(str(sp), str(pp))
            if pp.exists() and pp.stat().st_size > 0:
                return pp.read_bytes()
    except Exception:
        return None
    return None
