"""Qwen3-ASR 后端：Qwen3-ASR-1.7B 识别（带标点）+ Qwen3-ForcedAligner-0.6B 逐字时间戳，再按标点 / 停顿重组成句。

qwen-asr 内部会把音频按低能量点切成 ≤180s 的块分批识别；这里再按 ~15 分钟一大块调用，方便显示进度、控制显存。
"""

from __future__ import annotations

import re
import time
import wave
from pathlib import Path

import numpy as np

from ..transcript import is_echo

SR = 16000
_END = re.compile(r"[。！？!?…]")
_SOFT = re.compile(r"[，,、；;：:]")
# 陷入重复循环的块对半重转，短于这个长度就不再切
MIN_SPLIT_SEC = 20
# 每次送进模型的小段上限。qwen-asr 带时间戳时内部按 180 秒切块，而且切点会在目标前后 5 秒内找安静处，
# 所以这里取 170 秒，保证每段送进去不会再被切开（实测按 180 切会出 184 秒的段）
PIECE_SEC = 170
MAX_NEW_TOKENS = 2048


def budget(sec: float) -> int:
    """生成上限按音频长度给：每秒 10 个 token（快语速约 7 字/秒，留足余量），最少 256、最多 MAX_NEW_TOKENS。
    陷入循环时会一直生成到上限，短段的上限小，白跑的时间就少（固定 1024 时一段 24 秒的音乐重转了 80 多秒）。"""
    return int(min(MAX_NEW_TOKENS, max(256, sec * 10)))


def looped(raw: list[str]) -> bool:
    """模型原始输出里有没有重复循环：qwen-asr 折叠重复后少了几百字，说明一直重复到了生成上限。"""
    from qwen_asr.inference.utils import detect_and_fix_repetitions

    return any(len(r) - len(detect_and_fix_repetitions(r)) > 300 for r in raw)


def quiet_mid(audio: np.ndarray, span_sec: float = 10.0) -> int:
    """在中点前后 span_sec 秒内找能量最低的 100ms，返回切点（样本下标）。"""
    win = SR // 10
    mid = len(audio) // 2
    lo, hi = max(0, mid - int(span_sec * SR)), min(len(audio), mid + int(span_sec * SR))
    if hi - lo <= win:
        return mid
    c = np.concatenate([[0.0], np.cumsum(np.abs(audio[lo:hi]), dtype=np.float64)])
    return lo + int(np.argmin(c[win:] - c[:-win])) + win // 2


def model_name(cfg: dict) -> str:
    return f"{cfg['asr']['qwen3_model']}+{cfg['asr']['qwen3_aligner']}"


def ensure_model(repo_or_path: str) -> str:
    """本地路径直接用；HF 仓库名则下载到 models/<名字>（不用 HF 缓存，Windows 上建符号链接要管理员权限）。"""
    from ..config import resolve_path

    p = Path(repo_or_path)
    if p.is_absolute() and p.exists():
        return str(p)
    local = resolve_path("models") / repo_or_path.split("/")[-1]
    if not (local / "config.json").exists():
        from huggingface_hub import snapshot_download

        snapshot_download(repo_or_path, local_dir=str(local))
    return str(local)


def load_wav(path: Path) -> np.ndarray:
    """整个读进来。按文件实际大小读、不信头里记的长度：跟直播被杀掉时头里的长度还没回填，原来最后几秒没转、没认人。"""
    from ..waveform import _from_wav

    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2, "需要 16k 单声道 16bit wav"
    data, _ = _from_wav(Path(path), 0.0, Path(path).stat().st_size / (2 * SR) + 1)  # 读到文件结尾（wave 模块只读到头里记的长度）
    return data.astype(np.float32) / 32768.0


def build_sentences(text: str, items: list[tuple[str, float, float]], soft_max: int = 18,
                    hard_max: int = 45, gap: float = 0.8) -> list[dict]:
    """把带标点的整段文本和逐字时间戳对齐，切成句子。

    切分规则：句末标点必切；逗号类标点在句子已经够长时切；两字间停顿超过 gap 秒切；超长强制切。
    """
    out: list[dict] = []
    cur, cs, ce = "", None, None

    def flush():
        nonlocal cur, cs, ce
        t = cur.strip()
        if t and cs is not None:
            out.append({"s": round(cs, 3), "e": round(max(ce, cs + 0.2), 3), "t": t})
        cur, cs, ce = "", None, None

    pos = 0
    for tok, s, e in items:
        idx = text.find(tok, pos)
        if idx < 0:  # 对不上（识别文本被修正过等），按顺序硬接
            between, nxt = "", pos
        else:
            between, nxt = text[pos:idx], idx + len(tok)
        punct = between.strip()
        if cur and (_END.search(punct) or (_SOFT.search(punct) and len(cur) >= soft_max)):
            cur += punct
            flush()
        elif cur and (s - ce > gap or len(cur) >= hard_max):
            cur += punct
            flush()
        else:
            cur += between
        if cs is None:
            cs = s
        cur += tok
        ce = e
        pos = nxt
    cur += text[pos:].strip()
    flush()
    return out


class Transcriber:
    """模型常驻，按块转写。离线和实时模式共用。"""

    def __init__(self, cfg: dict, log=print, live: bool = False):
        import torch
        from qwen_asr import Qwen3ASRModel

        a = cfg["asr"]
        self.log = log
        self.context = a.get("context", "")
        asr_model = a["qwen3_live_model"] if live else a["qwen3_model"]
        log(f"  加载 {asr_model} + {a['qwen3_aligner']}")
        # 生成上限每次按送进去的音频长度重设（budget），这里给的是最大值
        self.model = Qwen3ASRModel.from_pretrained(
            ensure_model(asr_model), dtype=torch.bfloat16, device_map=a["device"], attn_implementation="sdpa",
            max_new_tokens=MAX_NEW_TOKENS, max_inference_batch_size=a["batch_size"],
            forced_aligner=ensure_model(a["qwen3_aligner"]),
            forced_aligner_kwargs=dict(dtype=torch.bfloat16, device_map=a["device"], attn_implementation="sdpa"),
        )

    def __call__(self, audio: np.ndarray, offset: float = 0.0) -> list[dict]:
        """audio: 16k float32；offset: 这块在整场里的起始秒数。

        先按 qwen-asr 内部同样的规则切成 ≤PIECE_SEC 的小段，整批送进模型（批处理不变慢），逐段检查有没有陷入重复循环。
        模型偶尔在笑声、唱歌处陷进「哈哈哈…」，一直生成到上限，qwen-asr 再把重复折叠掉，那一段只剩几个字
        。只把出问题的那一段在安静处切开重转，其余照常——
        以前整块对半重转，实时模式追积压时一块 27 分钟，一段出错就要整块重来。
        """
        from qwen_asr.inference.utils import split_audio_into_chunks

        pieces = split_audio_into_chunks(audio, SR, max_chunk_sec=PIECE_SEC)
        return self._run([(w, offset + off) for w, off in pieces])

    def _run(self, pieces: list[tuple[np.ndarray, float]]) -> list[dict]:
        raw: list[str] = []
        infer = self.model._infer_asr

        def spy(*args, **kwargs):
            out = infer(*args, **kwargs)
            raw.extend(out)
            return out

        self.model._infer_asr = spy
        self.model.max_new_tokens = budget(max(len(w) for w, _ in pieces) / SR)
        try:
            results = self.model.transcribe(
                audio=[(w, SR) for w, _ in pieces], language="Chinese", context=self.context, return_time_stamps=True
            )
        finally:
            self.model._infer_asr = infer
        # 原始输出按 qwen-asr 内部的切块排列：用同样的规则算出每段切成几块，把输出对回每一段
        from qwen_asr.inference.utils import MAX_FORCE_ALIGN_INPUT_SECONDS, split_audio_into_chunks

        bad, k = [], 0
        for w, _ in pieces:
            n = len(split_audio_into_chunks(w, SR, max_chunk_sec=MAX_FORCE_ALIGN_INPUT_SECONDS))
            bad.append(looped(raw[k : k + n]))
            k += n
        out: list[dict] = []
        for (w, off), res, b in zip(pieces, results, bad):
            if b and len(w) > MIN_SPLIT_SEC * SR:
                cut = quiet_mid(w)
                self.log(f"  转写陷入重复循环（{off / 60:.1f} 分起 {len(w) / SR:.0f}s），这一段切成两半重转")
                out += self._run([(w[:cut], off), (w[cut:], off + cut / SR)])
                continue
            items = [(it.text, it.start_time + off, it.end_time + off) for it in (res.time_stamps or [])]
            # 唱歌 / 没人说话时模型会把 context 原样念出来，丢掉（否则还会挡住"转写为空就按弹幕出候选"的兜底）
            out += [s for s in build_sentences(res.text, items) if not is_echo(s["t"], self.context)]
        return out

    def trim(self) -> None:
        """释放 PyTorch 缓存的显存（实时模式每块之后调用，给 LLM 腾地方）。"""
        import torch

        torch.cuda.empty_cache()

    def close(self) -> None:
        import torch

        del self.model
        torch.cuda.empty_cache()


def transcribe(wav: Path, cfg: dict, log) -> list[dict]:
    from qwen_asr.inference.utils import split_audio_into_chunks

    tr = Transcriber(cfg, log)
    audio = load_wav(wav)
    total = len(audio) / SR
    blocks = split_audio_into_chunks(audio, SR, max_chunk_sec=900)
    segs: list[dict] = []
    t0 = time.time()
    try:
        for block, offset in blocks:
            got = tr(block, offset)
            segs += got
            done = offset + len(block) / SR
            el = time.time() - t0
            log(f"  {done / 60:5.1f}/{total / 60:.1f} 分钟  {len(got)} 句  {el:.0f}s  预计剩余 {el / done * (total - done):.0f}s")
    finally:
        tr.close()
    return segs
