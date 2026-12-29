"""本地 VAD（silero-vad，CPU）：每 32 ms 一帧的说话概率。

用途：云端识别漏段检测（volcengine.fill_gaps）、字幕草稿的起点微调（subdraft.adjust_timing）。
团播里几乎一直有人在说话（10-04 片段 93% 的帧判为说话），所以只拿它找「明显有声音却没识别出字」的长空档，
不拿它判断句子边界的对错。

两种跑法：
- ONNX：onnxruntime（完整包本来就有，声纹在用）+ models/silero_vad.onnx（silero-vad 的 ONNX 模型，MIT，
  完整包带；

- torch：装了 pip install -e ".[voice]" 的老办法。
[vad] enabled 默认 "auto"：有一种能跑就用；false 不用；true 开着、哪种都跑不了时提示一次。
"""

from __future__ import annotations

import importlib.util
import threading
from pathlib import Path

import numpy as np

from ..config import installed, resolve_path

FRAME = 512 / 16000  # silero-vad 每帧 32 ms
MODEL = "models/silero_vad.onnx"

_lock = threading.Lock()
_warned = False
_sess = None


def onnx_model() -> Path | None:
    """silero-vad 的 ONNX 模型：models/ 里的（完整包带），没有用装着的 silero-vad 包里那份；都没有是 None。"""
    p = resolve_path(MODEL)
    if p.exists():
        return p
    spec = importlib.util.find_spec("silero_vad")
    if spec and spec.origin:
        q = Path(spec.origin).parent / "data" / "silero_vad.onnx"
        if q.exists():
            return q
    return None


def backend() -> str:
    """能用哪种跑法：onnx / torch / ""（都不行）。"""
    if installed("onnxruntime") and onnx_model() is not None:
        return "onnx"
    if installed("silero_vad", "torch"):
        return "torch"
    return ""


def enabled(cfg: dict, log=None) -> bool:
    """[vad] enabled：auto（默认）= 能跑就用；true = 要用，跑不了提示一次（给了 log 时）、当作没开；false = 不用。"""
    global _warned
    v = cfg["vad"]["enabled"]
    if v is False or str(v).lower() in ("false", "0", "off", ""):
        return False
    if backend():
        return True
    if v != "auto" and log and not _warned:
        _warned = True
        log("  [vad] 开着但跑不了（没有 onnxruntime + models/silero_vad.onnx，也没装 silero-vad）：不补识别漏段、不微调草稿起点")
    return False


def _onnx_prob(audio: np.ndarray) -> np.ndarray:
    """onnxruntime 跑 silero-vad（和 silero_vad.utils_vad.OnnxWrapper 一样：每帧前面接上一帧最后 64 个样本，状态接着传）。"""
    global _sess
    import onnxruntime as ort

    if _sess is None:
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        _sess = ort.InferenceSession(str(onnx_model()), sess_options=opts, providers=["CPUExecutionProvider"])
    state = np.zeros((2, 1, 128), np.float32)
    ctx = np.zeros((1, 64), np.float32)
    sr = np.array(16000, dtype=np.int64)
    x = audio.astype(np.float32)
    n = len(x) // 512
    out = np.empty(n)
    for i in range(n):
        xin = np.concatenate([ctx, x[i * 512:(i + 1) * 512][None, :]], axis=1)
        o, state = _sess.run(None, {"input": xin, "state": state, "sr": sr})
        ctx = xin[:, -64:]
        out[i] = float(np.asarray(o).reshape(-1)[0])
    return out


def speech_prob(audio: np.ndarray) -> np.ndarray:
    """每 32 ms 一帧的说话概率（silero-vad，CPU，320 秒约 2.5 秒）。模型带状态，每次从头算；并发时串行。"""
    with _lock:
        if backend() == "onnx":
            return _onnx_prob(audio)
    import torch
    from silero_vad import load_silero_vad

    with _lock:
        model = load_silero_vad()
        x = torch.from_numpy(audio.astype(np.float32))
        n = len(x) // 512
        with torch.no_grad():
            return np.array([model(x[i * 512 : (i + 1) * 512], 16000).item() for i in range(n)])


def runs(mask: np.ndarray, min_len: float, max_hole: float = 0.5) -> list[tuple[float, float]]:
    """mask 里连续为真的段（秒），中间短于 max_hole 的空隙连起来，只留长于 min_len 的。"""
    out: list[list[float]] = []
    idx = np.flatnonzero(mask)
    for i in idx:
        t = i * FRAME
        if out and t - out[-1][1] <= max_hole:
            out[-1][1] = t + FRAME
        else:
            out.append([t, t + FRAME])
    return [(a, b) for a, b in out if b - a >= min_len]





# 漏段重送时往前 / 往后多带的秒数：往前先带 15 秒，补不回来再试 35 秒（换个起点，服务的切分就不一样）
REFILL_BEFORE = (15.0, 35.0)
REFILL_AFTER = 10.0


def find_gaps(audio: np.ndarray, spans: list[tuple[float, float]], min_sec: float = 2.0, pad: float = 0.3,
              join: float = 8.0) -> list[list[float]]:
    """识别漏段：VAD 判为说话、前后 pad 秒内却没有任何识别出的字（spans：字的起止，相对 audio 开头的秒数），
    连续超过 min_sec 秒算一处；相隔不到 join 秒的并成一处（漏掉的那段里常夹着几个被拉长的字，把空档切碎了：
    10-04 c11 一个「好」字被挂了 4 秒）。返回 [[起, 止], ...]（秒）。"""
    mask = speech_prob(audio) > 0.5
    covered = np.zeros(len(mask), dtype=bool)
    for s, e in spans:
        a, b = int((s - pad) / FRAME), int((e + pad) / FRAME) + 1
        covered[max(a, 0) : max(b, 0)] = True
    gaps: list[list[float]] = []
    for a, b in runs(mask & ~covered, min_sec):
        if gaps and a - gaps[-1][1] < join:
            gaps[-1][1] = b
        else:
            gaps.append([a, b])
    return gaps
