"""审核页面字幕时间轴的波形：一段音频每一小格的峰值。

先读工作目录里转写时存下的 audio.wav（16k 单声道 16 bit；跟直播时边录边写，头部的长度可能还没回填，按文件实际大小读），
没有就用 ffmpeg 从录播里解这一段（8k 单声道，几秒钟的事）。只读，不写任何文件。
"""

from __future__ import annotations

import struct
import subprocess
from pathlib import Path

import numpy as np

from . import media
from .session import Recording

MAX_SEC = 1800.0  # 一次最多给这么长（审核页面一次要一条候选的预览范围）


def _wav_layout(f) -> tuple[int, int, int]:
    """WAV 里 data 块从第几个字节开始、采样率、声道数。只认 16 bit PCM。ffmpeg 写的头里可能多一个 LIST 块，按块找。"""
    head = f.read(12)
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise ValueError("不是 WAV 文件")
    pos, sr, ch = 12, 16000, 1
    while True:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            raise ValueError("WAV 里没有 data 块")
        cid, size = h[:4], struct.unpack("<I", h[4:])[0]
        if cid == b"fmt ":
            fmt = f.read(16)
            ch, sr = struct.unpack("<HI", fmt[2:8])
            if struct.unpack("<H", fmt[14:16])[0] != 16:
                raise ValueError("只认 16 bit 的 WAV")
        elif cid == b"data":
            return pos + 8, sr, max(1, ch)
        pos += 8 + size + (size & 1)


def _from_wav(path: Path, t0: float, t1: float) -> tuple[np.ndarray, int]:
    with open(path, "rb") as f:
        off, sr, ch = _wav_layout(f)
        f.seek(off + int(t0 * sr) * ch * 2)
        buf = f.read(max(0, int((t1 - t0) * sr)) * ch * 2)
    x = np.frombuffer(buf[: len(buf) // (2 * ch) * 2 * ch], dtype="<i2")
    return (x.reshape(-1, ch).mean(axis=1) if ch > 1 else x), sr


def _from_media(cfg: dict, src: Path, t0: float, t1: float, sr: int = 8000) -> tuple[np.ndarray, int]:
    cmd = [media.ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}",
           "-i", f"file:{src}", "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "pipe:1"]
    out = subprocess.run(cmd, capture_output=True, timeout=120, check=True).stdout
    return np.frombuffer(out[: len(out) // 2 * 2], dtype="<i2"), sr


def peaks(rec: Recording, t0: float, t1: float, step: float = 0.01) -> dict:
    """[t0, t1]（录播文件里的秒数）每 step 秒一格的峰值，0～255：按这一段第 99 百分位拉满（轻声的场次也看得清，个别尖峰顶格）。
    返回 {t0, step（实际每格秒数）, peaks}，音频比要的短（录到这儿为止）时 peaks 也短。"""
    t0 = max(0.0, float(t0))
    t1 = min(max(t0, float(t1)), t0 + MAX_SEC)
    wav = rec.p("audio.wav")
    x, sr = None, 0
    if wav.exists():
        try:
            x, sr = _from_wav(wav, t0, t1)
        except (OSError, ValueError, struct.error):
            x = None
    if x is None or (not len(x) and t1 > t0):
        x, sr = _from_media(rec.cfg, rec.src, t0, t1)
    hop = max(1, int(round(sr * step)))
    n = len(x) // hop
    if not n:
        return {"t0": t0, "step": hop / sr if sr else step, "peaks": []}
    blk = np.abs(x[: n * hop].astype(np.int32)).reshape(n, hop).max(axis=1)
    top = float(np.percentile(blk, 99)) or 1.0
    return {"t0": t0, "step": hop / sr, "peaks": np.clip(blk / top * 255, 0, 255).astype(int).tolist()}
