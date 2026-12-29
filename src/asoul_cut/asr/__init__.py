"""语音转写。后端可换：volcengine（火山引擎云端，带说话人，默认）/ qwen3（Qwen3-ASR + ForcedAligner，本地）/
funasr（Paraformer，本地）。本地的两个是可选模块：要 N 卡和 pip install -e ".[asr]"，config.toml 里选了才用。

每个后端实现 transcribe(audio_path, cfg, log) -> list[{"s", "e", "t"}]，按句切分、带秒级时间戳。
volcengine 的句子还带 "spk"（说话人编号，「块起点秒:编号」）和 "w"（逐字时间戳 [[s, e, 字], ...]），
transcribe 多一个 events 参数（弹幕，用来出动态热词）。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from .. import media, usage
from ..config import installed
from ..session import Recording, load_json, save_json
from ..transcript import write_srt

# 本地后端 → 它的 Python 包（pip install -e ".[asr]"）
LOCAL = {"qwen3": "qwen_asr", "funasr": "funasr"}


def live_chunk_sec(cfg: dict) -> float:
    """跟直播时转写每块多少秒：云端火山用 asr.volcengine.live_chunk_sec，本地用 asr.chunk_sec（审核页面拿它估计还要多久转写到片段结尾）。"""
    if cfg["asr"]["backend"] == "volcengine":
        return float(cfg["asr"]["volcengine"]["live_chunk_sec"])
    return float(cfg["asr"]["chunk_sec"])


def local_ready(backend: str) -> bool:
    """本地转写模块装了没有。"""
    return backend in LOCAL and installed(LOCAL[backend], "torch")


def check_backend(cfg: dict) -> str:
    """选的转写后端能不能用；本地的没装就直接报错（转写是必经的一步，不能跳过）。"""
    backend = cfg["asr"]["backend"]
    if backend in LOCAL and not local_ready(backend):
        raise SystemExit(f"asr.backend = {backend} 是本地模型，要 N 卡和 pip install -e \".[asr]\"（见 README「可选模块」）；"
                         "没有的话删掉这一项，用默认的云端火山（secrets.toml 填 [volcengine] api_key）")
    if backend not in LOCAL and backend != "volcengine":
        raise ValueError(f"未知 ASR 后端：{backend}")
    return backend


def ensure_audio(rec: Recording, log: Callable[[str], None] = print) -> Path:
    wav = rec.p("audio.wav")
    if not wav.exists():
        log("  提取音频（16k 单声道）")
        tmp = wav.with_suffix(".tmp.wav")
        media.extract_audio(rec.cfg, rec.src, tmp)
        tmp.replace(wav)
    return wav


def load_transcriber(cfg: dict, log: Callable[[str], None] = print, live: bool = False):
    """常驻模型的转写器：tr(audio_16k_float32, offset_sec) -> segments；用完 tr.close()。"""
    backend = check_backend(cfg)
    if backend == "qwen3":
        from .qwen3 import Transcriber
    elif backend == "funasr":
        from .funasr_backend import Transcriber
    elif backend == "volcengine":
        from .volcengine import Transcriber
    else:
        raise ValueError(f"未知 ASR 后端：{backend}")
    return Transcriber(cfg, log, live=live)


@usage.scoped
def run_transcribe(rec: Recording, force: bool = False, log: Callable[[str], None] = print) -> Path:
    out = rec.p("transcript.json")
    if out.exists() and not force:
        log("  已有转写，跳过")
        _name_again(rec, log)
        return out
    cfg = rec.cfg
    backend = check_backend(cfg)
    wav = ensure_audio(rec, log)
    t = time.time()
    unheard: list = []
    if backend == "volcengine":
        from .. import danmaku
        from .volcengine import model_name, transcribe

        danmaku.run_parse(rec)  # 弹幕热词要用
        from ..dmtime import fix_events

        transcribe.unheard = []
        ckpt = rec.p("transcript_parts.json")  # 转好的块：中途失败再转时直接用（转完删掉）
        segs = transcribe(wav, cfg, log, events=fix_events(rec, load_json(rec.p("danmaku.json"))), ckpt=ckpt)
        unheard = list(getattr(transcribe, "unheard", []) or [])
        ckpt.unlink(missing_ok=True)
    else:
        if backend == "qwen3":
            from .qwen3 import model_name, transcribe
        elif backend == "funasr":
            from .funasr_backend import model_name, transcribe
        else:
            raise ValueError(f"未知 ASR 后端：{backend}")
        from ..llm import Ollama

        freed = Ollama(cfg).unload_others()
        if freed:
            log(f"  释放 Ollama 显存：{', '.join(freed)}")
        segs = transcribe(wav, cfg, log)
        usage.Meter(cfg, "transcribe", "local", backend, local=True).audio(rec.meta["duration"])  # 本地模型：只记用量
    elapsed = time.time() - t
    dur = rec.meta["duration"]
    log(f"  {len(segs)} 句，用时 {elapsed:.0f}s（{dur / max(elapsed, 1):.0f}x 实时）")
    doc = {"backend": backend, "model": model_name(cfg), "elapsed": round(elapsed, 1), "segments": segs}
    if backend == "volcengine" and unheard:  # 有声音、补漏也没转出字的段：审核页面在那儿标一行，能重转这一段
        doc["unheard"] = unheard
    save_json(out, doc)
    write_srt(segs, rec.p("transcript.srt"))
    if any(s.get("spk") for s in segs):  # 带说话人编号的（云端转写）：开了声纹模块就认成员，写回 transcript.json
        _name_again(rec, log, first=True)
    return out


def _name_again(rec: Recording, log, first: bool = False) -> None:
    """认成员：转写带说话人编号、开着声纹、还没认过（transcript.json 没有 speakers）就认一次。认不成只说一声：
    原来认人出错会让「处理录播」失败，而转写已经存了，之后一直「已有转写，跳过」，再也不认。"""
    from .. import voiceprint

    try:
        t = load_json(rec.p("transcript.json"))
        if not first and (t.get("speakers") or not any(s.get("spk") for s in t.get("segments") or [])):
            return
        if not voiceprint.active(rec.cfg):
            return
        if not first:
            log("  上次没认成说话人：现在认")
        voiceprint.run_naming(rec, log=log)
    except Exception as e:  # noqa: BLE001 — 认不了人不挡后面的（说话人留编号，下次处理录播再试）
        log(f"  声纹认人没做成（{e}），说话人先留编号；下次「处理录播」会再试")


def _gap_segments(rec: Recording, wav: Path, gaps: list, log, events: list | None = None) -> list[dict]:
    """key：用哪把 key（按需补的时候人选的，见 load_transcriber）。
    声音按段从 audio.wav 读（waveform._from_wav：不整个读进内存，4 小时约 1 GB；跟直播时正在写、头里的长度还没回填的也读得了）。"""
    import numpy as np

    from .. import waveform

    cfg = rec.cfg

    def read(a: float, b: float) -> np.ndarray:
        x, sr = waveform._from_wav(wav, a, b)
        if sr != 16000:
            raise ValueError(f"{wav.name} 要是 16k 单声道（现在是 {sr} Hz）")
        return x.astype(np.float32) / 32768.0

    tr = load_transcriber(cfg, log)
    if not getattr(tr, "uses_hotwords", False):
        events = None
    elif events is None:  # 跟直播中补的由 follow 给（XML 还没写完，别在这里解析、写 danmaku.json）
        from .. import danmaku

        danmaku.run_parse(rec)
        events = load_json(rec.p("danmaku.json"))
    step = float(cfg["asr"]["volcengine"]["offline_chunk_sec"] if cfg["asr"]["backend"] == "volcengine" else cfg["asr"]["chunk_sec"])
    out: list[dict] = []
    try:
        for a, b in gaps:
            pos = a
            while b - pos > 0.05:
                end = min(b, pos + step)
                block = read(pos, end)
                if not len(block):  # 声音还没录到这儿（跟直播）/ 录播比转写短
                    break
                if end < b and len(block) > 16000 * 10:  # 不是最后一段：在末尾 5 秒最安静处切（follow.quiet_cut）
                    from ..follow import quiet_cut

                    block = block[:quiet_cut(block)]
                    end = pos + len(block) / 16000
                if len(block) >= 8000:
                    if events is not None:
                        from .. import hotwords

                        got = tr(block, pos, hotwords=hotwords.for_window(cfg, events, pos, end))
                    else:
                        got = tr(block, pos)
                        usage.Meter(cfg, "transcribe", "local", cfg["asr"]["backend"], local=True).audio(len(block) / 16000)
                    out += got
                pos = end
    finally:
        tr.close()
    return out


# ---------- 重转这一段----------

def redo_range(rec: Recording, ranges: list, log: Callable[[str], None] = print) -> dict:
    """录完的文件只重转这几段（这个文件的秒数）：这几段里原来的句子（中点落在里面的）去掉，用这台电脑录下的声音重新转、插进去；
    「有声音没转出字」（unheard）里这几段去掉。原来要么整份重转（要钱），要么一句句「＋补」。key：用哪把。话题时间线、AI 修正按行号记的跟着换；这几段里改过的字对不上原句，不生效（返回 orphans）。
    返回 {removed, added, secs, ranges}。跟直播中、这台电脑转不了的抛 ValueError。"""
    from .. import stream, txutil
    from ..transcript import write_srt

    if stream.following(rec):
        raise ValueError("这个录播还在跟直播：跟直播中用片段上的「现在转写这段」，跟完再重转这一段")
    why = can_self(rec.cfg)
    if why:
        raise ValueError(f"这台电脑转不了：{why}")
    if not rec.has("transcript.json"):
        raise ValueError("这个录播还没有转写：先「处理录播」")
    dur = float(rec.meta.get("duration") or 0) or float("inf")
    rs = txutil.merge([[max(0.0, float(a)), min(dur, float(b))] for a, b in ranges if float(b) - float(a) >= 0.5])
    if not rs:
        raise ValueError("要重转的段太短了（至少半秒）")
    t = load_json(rec.p("transcript.json"))
    segs = t["segments"]
    inside = lambda s: any(a <= (s["s"] + s["e"]) / 2 <= b for a, b in rs)  # noqa: E731
    secs = round(sum(b - a for a, b in rs), 1)
    log(f"  [{rec.id}] 重转 {txutil.fmt_gaps(rs)}（{secs:.0f} 秒）")
    own = _gap_segments(rec, ensure_audio(rec, log), rs, log)
    ai, tp = txutil.ai_before(rec, segs), txutil.topics_before(rec, segs)
    before = list(segs)
    gone = [s for s in segs if inside(s)]
    t["segments"] = segs = sorted([s for s in segs if not inside(s)] + own, key=lambda s: s["s"])
    if t.get("unheard"):
        left = txutil.subtract(t["unheard"], rs)
        if left:
            t["unheard"] = left
        else:
            t.pop("unheard")
    save_json(rec.p("transcript.json"), t)
    write_srt(segs, rec.p("transcript.srt"))
    f = txutil.index_map(before, segs)
    txutil.ai_after(rec, ai, {}, segs, f)
    txutil.topics_after(rec, tp, segs, f, len(before))
    if own and any(s.get("spk") for s in own):
        try:
            from ..voiceprint import run_naming

            run_naming(rec, log=log)
        except Exception as e:  # noqa: BLE001 — 认不了人不挡重转的句子
            log(f"  声纹认人没做成：{e}")
    log(f"  [{rec.id}] 重转好了：去掉 {len(gone)} 句、转出 {len(own)} 句")
    return {"removed": len(gone), "added": len(own), "secs": secs, "ranges": rs}


def can_self(cfg: dict) -> str:
    """这台电脑现在能不能转写：能返回 ""，不能返回原因。只看配置，不联网。"""
    from ..config import secret_section

    b = cfg["asr"]["backend"]
    if b == "volcengine":
        return "" if secret_section(cfg, "volcengine")[0].get("api_key") else "没有火山引擎的 key（设置页第 1 步填）"
    if b in LOCAL:
        return "" if local_ready(b) else f"本地转写（{b}）的模块没装"
    return f"不认识的转写后端 {b}"
