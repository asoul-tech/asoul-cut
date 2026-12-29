"""声纹认成员：把转写服务给的说话人编号（只在一次请求内有效）对应到嘉然 / 贝拉 / 乃琳……

- 声纹模型：pyannote community-1 里的 WeSpeaker ResNet34（256 维）转成的 ONNX（models/wespeaker-resnet34.onnx，
  tools/export_voiceprint_model.py 转的），onnxruntime 在 CPU 上跑，不要 torch，一段 3 秒的音频约 30 ms。
  发布包带模型，解压就能用。
- 声纹库 data/voiceprints.json：每个人一个平均声纹（单位向量）+ 用了多少段 / 多少秒、来自哪些场次。存在自己电脑上。发布包带一份嘉然、贝拉、乃琳的
  （assets/voiceprints.json，不进代码仓库），本机还没有自己的声纹库时用它；第一次注册时连它一起写进自己的。
  注册：审核页面里把一条片段的句子标好是谁说的，再跑 `asoul-cut voiceprint enroll-clip <录播> --ids c01`（enroll_from_clips）；
  有人工打轴的 .ass（样式名就是说话人）也行：`asoul-cut voiceprint enroll <字幕.ass> <录播或工作目录> --offset 秒`。
- 认人：每个说话人编号取它「没和别人重叠、≥ 1 秒」的句子算平均声纹，和库里每位成员比余弦相似度；
  最像的达到 threshold、且比第二像的高出 margin 才认，否则标「待定」（不硬猜，留给人工）。
  2026-10 实测同一成员跨场次 0.82~0.95、成员之间 0.56~0.68（整类平均声纹），阈值取 0.75 左右。
- 本场成员（人工标的 lineup，审核页面顶栏「本场成员」）：只在这几位里挑（单播标了主播，就不会把一句认成别的成员）；
  存下的各成员相似度按全库算，事后改本场成员时 apply_lineup 直接重新挑，不用重算声纹。
- 可选模块：config 的 [voiceprint] enabled 默认 "auto"（onnxruntime、模型、声纹库都有就用，缺了当没开），true = 缺了说缺什么，
  false = 不用（load 统一判断）。不开时句子只带服务给的说话人编号、不带 member：单播的字幕用主播的样式；团播的字幕草稿标「待定」，
  Name 栏是编号（一个片段一次送识别，片段里编号是一致的），人工在 Aegisub 里按编号改样式。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from .config import installed, resolve_path
from .session import save_json

SR = 16000
UNKNOWN = "待定"
MODEL = "models/wespeaker-resnet34.onnx"
BUNDLED_BANK = "assets/voiceprints.json"  # 发布包带的声纹库（build_release 打包时放进去）
THREADS = 2  # 转写的时候录制、出片也在用 CPU


def _mel_filters(bins: int = 80, nfft: int = 512, low: float = 20.0) -> np.ndarray:
    def mel(f):
        return 1127.0 * np.log(1.0 + f / 700.0)

    step = (mel(SR / 2) - mel(low)) / (bins + 1)
    left = mel(low) + np.arange(bins)[:, None] * step
    center, right = left + step, left + 2 * step
    m = mel(SR / nfft * np.arange(nfft // 2))[None, :]
    tri = np.maximum(0.0, np.minimum((m - left) / (center - left), (right - m) / (right - center)))
    return np.pad(tri, ((0, 0), (0, 1)))


_FILTERS = _mel_filters()
_WINDOW = np.hamming(400)


def fbank(audio: np.ndarray) -> np.ndarray:
    """模型的输入：80 维 fbank，时间轴减均值。和 pyannote WeSpeakerResNet34.compute_fbank（torchaudio 的 kaldi.fbank：
    25 ms 帧长、10 ms 帧移、hamming 窗、不加抖动）算的一样，这样不用 torch。audio 是 16k float32，至少 25 ms。"""
    frames = np.lib.stride_tricks.sliding_window_view(audio.astype(np.float32) * 32768.0, 400)[::160].astype(np.float64)
    frames = frames - frames.mean(axis=1, keepdims=True)
    frames = (frames - 0.97 * np.concatenate([frames[:, :1], frames[:, :-1]], axis=1)) * _WINDOW
    power = np.abs(np.fft.rfft(frames, 512, axis=1)) ** 2
    e = np.log(np.maximum(power @ _FILTERS.T, np.finfo(np.float32).eps))
    return (e - e.mean(axis=0, keepdims=True)).astype(np.float32)


def model_path() -> Path:
    return resolve_path(MODEL)


class Embedder:
    def __init__(self, cfg: dict):
        import onnxruntime as ort

        opt = ort.SessionOptions()
        opt.intra_op_num_threads, opt.inter_op_num_threads = THREADS, 1
        opt.add_session_config_entry("session.intra_op.allow_spinning", "0")  # 闲着的线程别空转占 CPU
        self.sess = ort.InferenceSession(str(model_path()), opt, providers=["CPUExecutionProvider"])
        self.max_sec = cfg["voiceprint"]["max_seg_sec"]

    def __call__(self, audio: np.ndarray) -> np.ndarray:
        e = self.sess.run(None, {"feat": fbank(audio[: int(self.max_sec * SR)])[None]})[0][0]
        return e / (np.linalg.norm(e) + 1e-9)


def unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


# ---------- 声纹库 ----------

def bank_path(cfg: dict) -> Path:
    """读哪份声纹库：自己的（[voiceprint] file，默认 data/voiceprints.json）；还没有自己的就用发布包带的。"""
    own, bundled = resolve_path(cfg["voiceprint"]["file"]), resolve_path(BUNDLED_BANK)
    return bundled if bundled.exists() and not own.exists() else own


def load_bank(cfg: dict) -> dict:
    """{成员: {"emb": [256], "n": 段数, "sec": 秒数, "sources": [...]}}；没有文件返回空。"""
    p = bank_path(cfg)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # 写到一半坏了：当成空的，不认人
        return {}


def save_bank(cfg: dict, bank: dict) -> None:
    p = resolve_path(cfg["voiceprint"]["file"])
    p.parent.mkdir(parents=True, exist_ok=True)
    save_json(p, bank)  # 先写临时文件再换上（原来直接覆盖，写到一半断电声纹库就坏了，跟直播一启动就崩）


def add_to_bank(bank: dict, member: str, embs: list[np.ndarray], secs: list[float], source: str) -> None:
    """按时长加权并进成员的平均声纹（原来的按它累计的秒数算权重）。"""
    if not embs:
        return
    new = sum(e * s for e, s in zip(embs, secs))
    old = bank.get(member)
    if old:
        new = new + np.asarray(old["emb"]) * old["sec"]
    entry = old or {"n": 0, "sec": 0.0, "sources": []}
    entry["emb"] = [round(float(x), 6) for x in unit(new)]
    entry["n"] += len(embs)
    entry["sec"] = round(entry["sec"] + sum(secs), 1)
    if source not in entry["sources"]:
        entry["sources"].append(source)
    bank[member] = entry


# ---------- 选句、认人 ----------

def clean_segments(segs: list[dict], key: str, min_sec: float, pad: float = 0.1) -> list[dict]:
    """没和别的说话人重叠、够长的句子（声纹才可靠）。key 是说话人字段名。"""
    out = []
    for i, s in enumerate(segs):
        if s.get(key) is None or s["e"] - s["s"] < min_sec:
            continue
        if any(j != i and o.get(key) != s.get(key) and min(o["e"], s["e"] + pad) > max(o["s"], s["s"] - pad)
               for j, o in enumerate(segs[max(0, i - 8) : i + 8], start=max(0, i - 8))):
            continue
        out.append(s)
    return out


def pick(scores: list, allowed, threshold: float, margin: float) -> tuple[str, float]:
    """从各成员相似度 [(成员, 相似度), ...] 里认人：只在 allowed（本场成员，空 = 不限）里挑，
    最像的达到 threshold、且比第二像的高出 margin 才认，否则「待定」。返回 (成员或待定, 最高相似度)。"""
    cand = sorted(((float(s), m) for m, s in scores if not allowed or m in allowed), reverse=True)
    if not cand:
        return UNKNOWN, 0.0
    best, who = cand[0]
    second = cand[1][0] if len(cand) > 1 else -1.0
    return (who if best >= threshold and best - second >= margin else UNKNOWN), best


def match(emb: np.ndarray, bank: dict, threshold: float, margin: float, allowed=None) -> tuple[str, float, list]:
    """和库里成员比：返回 (成员或待定, 最高相似度, 各成员相似度从高到低)。各成员相似度按全库算、存下来，
    本场成员改了不用重算声纹（apply_lineup）；认人只在 allowed 里挑。"""
    scores = sorted(((float(np.dot(emb, np.asarray(v["emb"]))), m) for m, v in bank.items()), reverse=True)
    scores = [(m, round(s, 3)) for s, m in scores]
    who, best = pick(scores, allowed, threshold, margin)
    return who, best, scores


def lineup_of(rec) -> list[str]:
    """人工标的本场成员（transcript_edits.json 的 lineup，审核页面「本场成员」或 asoul-cut lineup 设的）；没标 = []。
    这个文件自己没标时跟同一场（stream.group_of）的：先看前面最近标了的，没有再看后面的。标完以后录播姬才切出来的
    新文件（断流重连、分段）没存这一项。"""
    from .transcript import load_edit_doc as _load

    def load_edit_doc(r) -> dict:  # 断电写坏了的当没标（审核页面照样打开；改的时候会报出是哪个文件坏了）
        try:
            return _load(r)
        except (OSError, ValueError):
            return {}

    doc = load_edit_doc(rec)
    if "lineup" in doc:
        return doc["lineup"] or []
    from . import stream

    try:
        g = [r for r, _ in stream.group_of(rec.cfg, rec.id, all_recs=True) or []]
    except (KeyError, OSError, ValueError):  # 不在工作目录里的录播（测试里临时建的）
        return []
    ids = [r.id for r in g]
    if rec.id not in ids:
        return []
    i = ids.index(rec.id)
    for r in [*reversed(g[:i]), *g[i + 1:]]:
        got = load_edit_doc(r).get("lineup")
        if got:
            return got
    return []


def apply_lineup(segs: list[dict], speakers: dict | None, lineup: list[str], cfg: dict) -> list[dict]:
    """标了本场成员时，自动认的成员只在这几位里挑：按编号存下的各成员相似度（transcript.json 的 speakers）
    重新认一遍；逐句修正认成本场成员的保留，认成别人的退回按编号认的结果。不动传进来的句子，人工标的另由
    apply_edits 叠加。没存相似度的（老转写）不在本场成员里就标「待定」。"""
    if not lineup:
        return segs
    allowed = set(lineup)
    v = cfg["voiceprint"]
    picks = {spk: pick(x.get("scores") or [], allowed, v["threshold"], v["margin"])[0]
             for spk, x in (speakers or {}).items()}
    out = []
    for s in segs:
        spk = s.get("spk")
        if (s.get("member") is None and spk not in picks) or (s.get("member_by") == "句" and s["member"] in allowed):
            out.append(s)
            continue
        m = picks[spk] if spk in picks else (s["member"] if s["member"] in allowed else UNKNOWN)
        out.append(s if m == s.get("member") else {**{k: x for k, x in s.items() if k != "member_by"}, "member": m})
    return out


def name_speakers(segs: list[dict], audio: np.ndarray, cfg: dict, embedder: Embedder | None = None,
                  bank: dict | None = None, offset: float = 0.0, log=print, allowed=None) -> dict:
    """给每句加上 "member"（成员名或「待定」），返回 {说话人编号: {"member", "score", "scores", "sec"}}。
    audio 是 16k float32，offset 是 audio[0] 在整场里的秒数（实时模式只给这一块的音频）。
    allowed：人工标的本场成员，只在这几位里挑（空 = 声纹库里的都算）。"""
    v = cfg["voiceprint"]
    bank = load_bank(cfg) if bank is None else bank
    out: dict = {}
    if not bank:
        return out
    embedder = embedder or Embedder(cfg)
    clean = clean_segments(segs, "spk", v["min_seg_sec"])
    by_spk: dict = {}
    for s in clean:
        by_spk.setdefault(s["spk"], []).append(s)
    for spk in {s.get("spk") for s in segs if s.get("spk") is not None}:
        # 干净的句子不够时退一步：用这个编号的全部句子
        pool = by_spk.get(spk) or [s for s in segs if s.get("spk") == spk and s["e"] - s["s"] >= 0.5]
        pool = sorted(pool, key=lambda s: s["s"] - s["e"])[: v["max_segs"]]
        embs, secs = [], []
        for s in pool:
            a, b = int((s["s"] - offset) * SR), int((s["e"] - offset) * SR)
            if b - a < SR // 2 or a < 0 or b > len(audio):
                continue
            embs.append(embedder(audio[a:b]))
            secs.append(min(s["e"] - s["s"], v["max_seg_sec"]))
        if not embs or sum(secs) < v["min_spk_sec"]:
            out[spk] = {"member": UNKNOWN, "score": 0.0, "scores": [], "sec": round(sum(secs), 1)}
            continue
        who, best, scores = match(unit(sum(e * s for e, s in zip(embs, secs))), bank, v["threshold"], v["margin"],
                                  allowed)
        out[spk] = {"member": who, "score": round(best, 3), "scores": scores, "sec": round(sum(secs), 1)}
    for s in segs:
        if s.get("spk") is not None:
            s["member"] = out.get(s["spk"], {}).get("member", UNKNOWN)
    if v["refine"]:
        refine(segs, audio, cfg, embedder, bank, offset, allowed)
    return out


def refine(segs: list[dict], audio: np.ndarray, cfg: dict, embedder: Embedder, bank: dict, offset: float = 0.0,
           allowed=None) -> int:
    """逐句修正：够长的句子自己算声纹，明显更像另一位成员时改过去（带 "member_by": "句"）。
    分块送时一个编号常混进两个人（10-04 片段按 2 分钟切块，有个编号一半贝拉一半嘉然），按编号认人只能对一半；
    单句声纹不如整类稳（同一人中位 0.64、不同人 0.32），所以要比原成员高出 refine_gap、且自身达到 refine_min_sim。
    实测 2 分钟切块认对 85% → 95%，整段一次送的不受影响。allowed：只改成本场成员里的（空 = 不限）。"""
    v = cfg["voiceprint"]
    members = {m: np.asarray(x["emb"]) for m, x in bank.items() if not allowed or m in allowed}
    n = 0
    for s in segs:
        if s.get("member") is None or s["e"] - s["s"] < v["refine_min_sec"]:
            continue
        a, b = int((s["s"] - offset) * SR), int((s["e"] - offset) * SR)
        if a < 0 or b > len(audio):
            continue
        e = embedder(audio[a:b])
        sims = {m: float(e @ x) for m, x in members.items()}
        best = max(sims, key=sims.get)
        if best != s["member"] and sims[best] >= v["refine_min_sim"] and                 sims[best] - sims.get(s["member"], -1.0) >= v["refine_gap"]:
            s["member"], s["member_by"] = best, "句"
            n += 1
    return n


def deps_ready() -> bool:
    return installed("onnxruntime")


def active(cfg: dict) -> bool:
    """这台电脑算不算开着声纹：false 不算；"auto"（默认）要 onnxruntime、模型、声纹库都有；true 算（缺东西由 load 提示）。"""
    flag = cfg["voiceprint"]["enabled"]
    return bool(flag) and (flag != "auto" or (deps_ready() and model_path().exists() and bool(load_bank(cfg))))


def load(cfg: dict, log=print) -> tuple[dict, Embedder] | None:
    """声纹模块：开着（active）、装了依赖、声纹库不空、模型加载得了，返回（声纹库, 声纹模型）；
    没开返回 None；开了但缺东西时说缺什么，也返回 None（说话人只留编号，不挡转写和出片）。"""
    if not active(cfg):
        return None
    if not deps_ready():
        log("  声纹模块开着但没装 onnxruntime（pip install -e .），说话人不认成员")
        return None
    bank = load_bank(cfg)
    if not bank:
        log(f"  声纹库是空的（{bank_path(cfg)}），说话人不认成员；用 asoul-cut voiceprint enroll 注册，或者拷别人的")
        return None
    try:
        return bank, Embedder(cfg)
    except Exception as e:  # noqa: BLE001 — 模型文件没有、坏了都不挡转写
        log(f"  声纹模型加载失败：{e}")
        log(f"  把装好的电脑上的 {MODEL} 拷过来（完整包里有）；这次说话人不认成员")
        return None


def run_naming(rec, log=print) -> dict | None:
    """离线：给 transcript.json 里的句子认成员（只在转写带说话人编号、声纹模块能用时做），结果写回 transcript.json。"""
    from .asr.qwen3 import load_wav
    from .session import load_json, save_json

    cfg = rec.cfg
    t = load_json(rec.p("transcript.json"))
    segs = t["segments"]
    if not any(s.get("spk") for s in segs):
        return None
    got = load(cfg, log)
    if not got:
        return None
    bank, emb = got
    tic = time.time()
    lineup = lineup_of(rec)
    if lineup:
        log(f"  本场成员：{'、'.join(lineup)}（只在这几位里认）")
    speakers = name_speakers(segs, load_wav(rec.p("audio.wav")), cfg, embedder=emb, bank=bank, log=log,
                             allowed=lineup)
    t["speakers"] = speakers
    save_json(rec.p("transcript.json"), t)
    named = {}
    for v in speakers.values():
        named[v["member"]] = named.get(v["member"], 0) + 1
    log(f"  声纹认人：{len(speakers)} 个说话人编号 → {named}（{time.time() - tic:.0f}s）")
    return speakers


def enroll_from_ass(cfg: dict, ass: Path, wav: Path, offset: float, source: str, log=print,
                    members: tuple[str, ...] = ()) -> dict:
    """从人工精听字幕注册声纹：样式名是成员名的行，去掉和别人重叠的、太短的，算声纹并进库。
    offset：字幕时间 + offset = 录播里的秒数（字幕按片段打轴时传片段起点）。"""
    from .asr.qwen3 import load_wav
    from .subdraft import MEMBERS, parse_ass  # 和评测共用一套精听字幕约定

    lines = [x for x in parse_ass(ass) if not x["skip"] and x["spk"] in (members or MEMBERS) and not x["sing"]]
    for x in lines:
        x["s"] += offset
        x["e"] += offset
    v = cfg["voiceprint"]
    clean = clean_segments(lines, "spk", v["min_seg_sec"])
    audio = load_wav(wav)
    emb = Embedder(cfg)
    bank = load_bank(cfg)
    got = {}
    for m in sorted({x["spk"] for x in clean}):
        rows = [x for x in clean if x["spk"] == m]
        embs = [emb(audio[int(x["s"] * SR) : int(x["e"] * SR)]) for x in rows]
        secs = [min(x["e"] - x["s"], v["max_seg_sec"]) for x in rows]
        add_to_bank(bank, m, embs, secs, source)
        got[m] = (len(rows), round(sum(secs), 1))
    save_bank(cfg, bank)
    log(f"注册声纹（{source}）：{got} → {bank_path(cfg)}")
    return got


def enroll_from_clips(cfg: dict, rec, ids: str | None, wav: Path, log=print) -> dict:
    """用审核页面里人工标过说话人的句子注册声纹：只认人标的（单句标的、按编号整批标的），声纹自己认出来的不算；
    去掉和别人重叠的、太短的。ids 是候选编号（逗号分隔），不写 = 整场标过的句子。返回 {说话人: (几句, 多少秒)}。"""
    from . import store
    from .asr.qwen3 import load_wav
    from .transcript import in_range, load_edited

    names = {k for k in cfg["subtitle"]["colors"] if k != "通用"}
    segs = load_edited(rec)
    if ids:
        ranges = [(c["start"], c["end"]) for c in store.select(rec, ids)]
        segs = [s for s in segs if any(in_range([s], a, b) for a, b in ranges)]
    v = cfg["voiceprint"]
    rows = [s for s in clean_segments(segs, "member", v["min_seg_sec"]) if s.get("member_src") and s.get("member") in names]
    if not rows:
        raise ValueError("没有人工标过说话人的句子（或者都太短、和别人叠在一起）：先在审核页面右边「转写与说话人」里标几句")
    audio, emb, bank, got = load_wav(wav), Embedder(cfg), load_bank(cfg), {}
    for m in sorted({s["member"] for s in rows}):
        mine = [s for s in rows if s["member"] == m]
        secs = [min(s["e"] - s["s"], v["max_seg_sec"]) for s in mine]
        add_to_bank(bank, m, [emb(audio[int(s["s"] * SR) : int(s["e"] * SR)]) for s in mine], secs, rec.id)
        got[m] = (len(mine), round(sum(secs), 1))
    save_bank(cfg, bank)
    for m, (n, sec) in got.items():
        log(f"注册声纹：{m}，{n} 句 {sec:.0f} 秒" + ("（偏少，最好凑够 30 秒以上）" if sec < 30 else ""))
    return got
