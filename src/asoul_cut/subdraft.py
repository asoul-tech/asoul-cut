"""字幕草稿：人工精听字幕（.ass）的读取约定，以及给人工改的草稿字幕怎么出（重切、时间轴微调、按成员样式写 .ass）。

精听字幕的约定：
- 样式名里含成员名（嘉然 / 贝拉 / 乃琳 …）就当作说话人；两人同时说话就打两条时间重叠的字幕
- 唱的句子行首加 ♪
- 「多人」「其他」「待定」样式不算某个人；注释行里写「听不清」的时间段不计分
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np

from . import usage

MEMBERS = ["嘉然", "贝拉", "乃琳"]
_TAG = re.compile(r"\{[^}]*\}")
# 这些样式 / 标注不参与说话人打分（文字照常计分）
NO_SPK_STYLES = {"多人", "其他", "待定"}  # 待定：草稿里没改的说话人


def parse_ass(path: Path) -> list[dict]:
    lines = []
    fmt = None
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        if raw.startswith("Format:") and fmt is None and "Text" in raw and "Start" in raw:
            fmt = [x.strip() for x in raw[7:].split(",")]
        is_comment = raw.startswith("Comment:")
        if not raw.startswith("Dialogue:") and not is_comment:
            continue
        parts = raw.split(":", 1)[1].split(",", len(fmt) - 1)
        row = dict(zip(fmt, (p.strip() if k != "Text" else p for k, p in zip(fmt, parts))))
        text = _TAG.sub("", row["Text"]).replace("\\N", " ").replace("\\n", " ").strip()
        if not text:
            continue
        s, e = _ass_sec(row["Start"]), _ass_sec(row["End"])
        if is_comment:
            # 注释行只认「听不清」：这段时间里识别出什么都不计分；其他注释（示例、备注）忽略
            if "听不清" in text and e > s:
                lines.append({"s": s, "e": e, "t": "", "spk": None, "sing": False, "skip": True})
            continue
        style, name = row.get("Style", ""), row.get("Name", "")
        spk = next((m for m in MEMBERS if m in style or m in name), style or None)
        if style in NO_SPK_STYLES or "不确定" in name:
            spk = None
        lines.append({"s": s, "e": e, "t": text.lstrip("♪ "), "spk": spk, "sing": text.startswith("♪"), "skip": False})
    return sorted(lines, key=lambda x: x["s"])


def _ass_sec(ts: str) -> float:
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def _ass_sec(ts: str) -> float:
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


# ---------- 出草稿 ----------
# 字幕草稿 = 云端转写的逐字时间戳 + 声纹认出的成员 → 按 B 站习惯重切成行 → 按开口 / 收声微调起止 → 按成员样式写 .ass。
# 是给人在 Aegisub 里改的，不求完美：拿不准的说话人标「待定」，时间和 VAD 对不上的行在特效栏标「待查」。

MAX_CHARS = 20
GAP = 0.4
_END = set("。！？!?…")
_COMMA = set("，、,;；")
_KEEP = re.compile(r"[\w]")


def _n(text: str) -> int:
    return len(_KEEP.findall(text))


def words_of(segs: list[dict]) -> list[dict]:
    """转写句子 → 逐字 [{"s", "e", "t", "spk"}]，spk 用声纹认出的成员（没认就用服务给的编号）。
    没有逐字时间戳的句子整句当一个字。"""
    out = []
    for s in segs:
        spk = s.get("member") or s.get("spk")
        ws = s.get("w") or [[s["s"], s["e"], s["t"]]]
        out += [{"s": w[0], "e": w[1], "t": w[2], "spk": spk, "member": s.get("member"), "label": s.get("spk")}
                for w in ws]
    return out


def resegment(words: list[dict], max_chars: int = MAX_CHARS, gap: float = GAP) -> list[dict]:
    """字 → 字幕行：换说话人、停顿超过 gap、句末标点处断；逗号处行够长（≥10 字）就断；满 max_chars 硬断。"""
    out, cur = [], None
    for w in words:
        n = _n(w["t"])
        if cur and (w.get("spk") != cur["spk"] or w["s"] - cur["e"] > gap or cur["n"] + n > max_chars):
            out.append(cur)
            cur = None
        if cur is None:
            cur = {"s": w["s"], "e": w["e"], "t": "", "spk": w.get("spk"), "n": 0,
                   "member": w.get("member"), "label": w.get("label")}
        cur["t"] += w["t"]
        cur["e"] = max(cur["e"], w["e"])
        cur["n"] += n
        last = w["t"].strip()[-1:]
        if last in _END or (last in _COMMA and cur["n"] >= 10):
            out.append(cur)
            cur = None
    if cur:
        out.append(cur)
    return [x for x in out if x["n"]]


from .asr.vad import FRAME, speech_prob  # noqa: E402


def _edges(mask: np.ndarray, rising: bool) -> np.ndarray:
    d = np.diff(mask.astype(np.int8))
    return (np.where(d == (1 if rising else -1))[0] + 1) * FRAME


def adjust_timing(lines: list[dict], prob: np.ndarray | None, offset: float = 0.0, max_shift: float = 0.15,
                  end_shift: float = 0.0, lead_out: float = 0.0, chain_gap: float = 0.0,
                  min_dur: float = 0.6) -> list[dict]:
    """起止微调（只做有上限的小幅调整，VAD 只当参考）：

    1. 起点吸到 ±max_shift 内最近的开口处（VAD 由静到说），终点吸到 ±end_shift 内最近的收声处；附近没有就不动
    2. 一行里 VAD 认为几乎没人说话（说话帧 < 20%）：不删不改，特效栏标「待查」让人听
    3. 出点后延 lead_out 秒（不压到同一人的下一行）；和下一行间隔短于 chain_gap 的直接接上（减少闪烁）；
       每行至少 min_dur 秒
    prob 是 speech_prob 的结果，offset 是 prob 第 0 帧在行时间轴上的秒数。

    默认值按 10-04 片段的精听字幕挑的：只吸起点（起点偏差 0.12 → 0.10 秒），终点吸附、后延、
    连接都让指标变差——但参考字幕的终点大多沿用本地草稿的紧凑时间，还没人审过，偏向「不后延」。"""
    out = [dict(x) for x in sorted(lines, key=lambda x: x["s"])]
    if prob is not None and len(prob):
        mask = prob > 0.5
        on, off = _edges(mask, True) + offset, _edges(mask, False) + offset
        for x in out:
            if len(on):
                k = on[np.argmin(np.abs(on - x["s"]))]
                if abs(k - x["s"]) <= max_shift:
                    x["s"] = float(k)
            if len(off):
                k = off[np.argmin(np.abs(off - x["e"]))]
                if abs(k - x["e"]) <= end_shift and k > x["s"] + 0.2:
                    x["e"] = float(k)
            a, b = int((x["s"] - offset) / FRAME), int((x["e"] - offset) / FRAME)
            seg = mask[max(a, 0) : max(b, a + 1)]
            if len(seg) and seg.mean() < 0.2:
                x["flag"] = "待查"
    for i, x in enumerate(out):
        nxt = next((y for y in out[i + 1 :] if y.get("spk") == x.get("spk")), None)
        limit = nxt["s"] if nxt else float("inf")
        x["e"] = min(max(x["e"] + lead_out, x["s"] + min_dur), max(limit, x["e"]))
        if nxt and 0 < nxt["s"] - x["e"] < chain_gap:
            x["e"] = nxt["s"]
    return out


STYLE_FMT = ("Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
             "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
             "MarginL, MarginR, MarginV, Encoding")
# 「其他」（不是成员说的：游戏、影视、NPC、放的歌……）和成片字幕一样：小一号、中性色、放底部
EXTRA_STYLES = {"多人": "#292929", "待定": "#C00000"}


def _style(name: str, rgb: str, size: int = 90, outline: float = 6, shadow: int = 3, align: int = 2, bold: int = -1,
           font: str = "微软雅黑", margin_v: int = 20) -> str:
    from .transcript import ass_color

    return (f"Style: {name},{font},{size},&H00FFFFFF,&H000000FF,{ass_color(rgb)},&H00000000,{bold},0,0,0,"
            f"100,100,0,0,1,{outline:g},{shadow},{align},15,15,{margin_v},1")


def write_draft_ass(lines: list[dict], path: Path, colors: dict, title: str = "字幕草稿",
                    video: str = "", width: int = 1920, height: int = 1080, default: str = "待定",
                    other: dict | None = None, outline: float = 6, notes: list[dict] | None = None, **look) -> None:
    """按成员样式写 Aegisub 能直接打开的 .ass（内容见 draft_text；look 是 font / bold / size）。"""
    path.write_text(draft_text(lines, colors, title, video, width, height, default, other, outline, notes, **look), encoding="utf-8-sig")


def draft_text(lines: list[dict], colors: dict, title: str = "字幕草稿", video: str = "", width: int = 1920,
               height: int = 1080, default: str = "待定", other: dict | None = None, outline: float = 6,
               notes: list[dict] | None = None, font: str = "微软雅黑", bold: bool = True, size: float = 90,
               lift: float = 0) -> str:
    """Aegisub 能直接打开的 .ass 全文：每行样式 = 成员名（声纹认不准的用「待定」，审核页面标成其他的用「其他」；
    没认过成员的用 default：单播是主播，团播「待定」），Name 栏写服务给的说话人编号，Effect 栏写「待查」等提示。
    other：「其他」的颜色和缩放（transcript.other_style，不给用默认）；outline：描边粗细（[subtitle] outline，和成片一样）；
    notes：说明文字（notes.events，成片时间），样式「说明」放上面。允许两人的行时间重叠。
    font / bold / size：字幕的字体族名、粗不粗、1080p 时的字号（设置页第 5 步，fonts.sub_font、[subtitle] size，和成片一样）；
    lift：字幕往上抬画面高的百分之几（transcript.sub_lift，和成片一样，加在底边距 20 上）。"""
    from . import notes as notes_mod
    from .transcript import OTHER, _ass_ts, display_text, outline_px

    other = other or {"color": "#606060", "scale": 0.85}
    k = other["scale"]

    styles = {m: c for m, c in colors.items() if m != "通用"}
    styles.update(EXTRA_STYLES)
    head = [
        "[Script Info]", f"Title: {title}", "ScriptType: v4.00+", "WrapStyle: 0", "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709", f"PlayResX: {width}", f"PlayResY: {height}", "",
    ]
    if video:
        head[-1:] = [f"; 视频：{video}", ""]
        head += ["[Aegisub Project Garbage]", f"Audio File: {video}", f"Video File: {video}", ""]
    fs, b, mv = round(size), -1 if bold else 0, 20 + round(height * lift / 100)
    head += ["[V4+ Styles]", STYLE_FMT] + [_style(m, c, size=fs, outline=outline_px(fs, outline), shadow=max(1, round(fs / 30)), bold=b,
                                                  font=font, margin_v=mv) for m, c in styles.items()]
    head += [_style(OTHER, other["color"], size=round(fs * k), outline=outline_px(fs * k, outline), shadow=max(1, round(fs * k / 30)),
                    bold=b, font=font, margin_v=mv)]
    head += ([notes_mod.style_line((width, height), "微软雅黑")] if notes else []) + [""]
    head += ["[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    ev = []
    for x in sorted(lines, key=lambda x: x["s"]):
        text = display_text(x["t"])
        if not text:
            continue
        m = x.get("member")
        style = m if m in styles or m == OTHER else ("待定" if m or default not in styles else default)
        ev.append(f"Dialogue: 0,{_ass_ts(x['s'])},{_ass_ts(x['e'])},{style},{x.get('label') or ''},0,0,0,"
                  f"{x.get('flag') or ''},{text}")
    ev += [notes_mod.dialogue(x) for x in notes or []]
    return "\n".join(head + ev) + "\n"


def make_lines(segs: list[dict], prob: np.ndarray | None = None, prob_offset: float = 0.0, timing: bool = True,
               max_chars: int = MAX_CHARS) -> list[dict]:
    """转写句子（带 w / spk / member）→ 字幕行 [{"s", "e", "t", "member", "label", "flag"}]。"""
    lines = resegment(words_of(segs), max_chars=max_chars)
    for x in lines:
        x["label"] = str(x["label"] or "")
    return adjust_timing(lines, prob, prob_offset) if timing else lines


def apply_manual(lines: list[dict], segs: list[dict]) -> int:
    """审核界面里人工标的说话人（转写句子带 member_src）带进草稿：草稿是重新识别的，编号和转写对不上，
    按时间找重叠最多的转写句子，它是人工标的就用它的成员（标成「其他」的 member 是空的，草稿里写「其他」）。返回改了几行。"""
    from .transcript import OTHER

    marked = [s for s in segs if s.get("member_src")]
    n = 0
    for x in lines:
        best, ov = None, 0.0
        for s in marked:
            o = min(x["e"], s["e"]) - max(x["s"], s["s"])
            if o > ov:
                best, ov = s, o
        if best is not None:
            x["member"] = best.get("member") or OTHER
            n += 1
    return n


# ---------- 给候选出草稿 ----------

# 草稿从哪来（[subtitle] draft_source，设置页第 5 步）。
# review（默认）= 审核过的字幕，和成片里烧的一模一样（改的字、补的句子、拆开 / 合并 / 改过起止的、人工标的说话人、认出的歌词都在），
# 不送火山、不花钱、不用等；asr = 原来的做法，按成片范围重新送火山识别一次（不带审核页面改过的字），想从头精听的人用。
SOURCES = {"review": "审核过的字幕", "asr": "重新送火山识别"}

PAD = 3.0  # 每段前后多送几秒，句子不被切在半截
# 每次送去识别的音频至少这么长（以这一段为中心往两边扩）：只送二三十秒时，服务把三个人全分成一个编号，
# 还会漏句（10-04 c11 的 24 秒，整场转写里有的两句贝拉 / 乃琳的话没了）
MIN_REQUEST_SEC = 180.0


def source_of(cfg: dict) -> str:
    """[subtitle] draft_source（config.toml 里手改，默认 review）：没单独选过的候选用它，写错的按 review。"""
    v = str((cfg.get("subtitle") or {}).get("draft_source") or "review").strip().lower()
    return v if v in SOURCES else "review"


def source_for(cfg: dict, c: dict) -> str:
    """这条候选的草稿从哪来：审核页面点过「用火山重新识别」/「改回审核过的字幕」的记在候选的 draft_source，
    没点过的跟 source_of。出片时顺手出草稿也按它（重新识别过的不会被审核过的字幕盖掉）。"""
    v = c.get("draft_source")
    return v if v in SOURCES else source_of(cfg)


def status(rec, c: dict) -> dict:
    """审核页面「字幕草稿」那一行：有没有、从哪来的、几行、什么时候出的、在 Aegisub 里改过没有、另存过几份。
    source 是现在这份 draft.ass 实际的来源；
    want 是下次出草稿用哪个（source_for），pinned 是这条单独选过的。"""
    from .session import load_json

    cfg = rec.cfg
    out = rec.p("clips", c["id"], "draft.ass")
    cache = rec.p("clips", c["id"], "draft.json")
    st = {"file": f"clips/{c['id']}/draft.ass", "exists": out.is_file(), "want": source_for(cfg, c),
          "pinned": c.get("draft_source") if c.get("draft_source") in SOURCES else None,
          "default": source_of(cfg), "auto": bool(cfg["subtitle"].get("draft")), "sources": SOURCES,
          "backups": sorted(p.name for p in out.parent.glob("draft.改过-*.ass")) if out.parent.is_dir() else []}
    if out.is_file():
        old = load_json(cache) if cache.exists() else {}
        cur = out.read_text(encoding="utf-8-sig")
        st.update(at=out.stat().st_mtime, lines=sum(1 for ln in cur.splitlines() if ln.startswith("Dialogue:")),
                  source=old.get("source") or ("asr" if "key" in old else None), edited=_edited(cur, out, cache, old))
    return st


def read_range(wav: Path, t0: float, t1: float) -> np.ndarray:
    """从 16k 单声道 wav 里读 [t0, t1) 秒，不把整个文件读进内存。"""
    import wave

    with wave.open(str(wav), "rb") as w:
        sr = w.getframerate()
        a = max(0, int(t0 * sr))
        w.setpos(min(a, w.getnframes()))
        data = np.frombuffer(w.readframes(max(0, int(t1 * sr) - a)), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def clip_draft(rec, c: dict, force: bool = False, log=print, source: str | None = None) -> Path:
    """候选的字幕草稿 clips/<id>/draft.ass（时间按成片算，和 clip.mp4 对得上，可以直接用 Aegisub 打开）。

    source：review（审核过的字幕，review_lines）/ asr（重新送火山识别，_asr_lines），不给按这条候选选的（source_for）。
    内容和上次写的一样就不动 draft.ass（人在 Aegisub 里改过也不动）；要写新的、而 draft.ass 被人改过时，
    先另存成 draft.改过-<时间>.ass（_save），不悄悄冲掉。force 只对 asr 有用：识别结果有缓存也重新送。"""
    from .session import load_json

    source = source if source in SOURCES else source_for(rec.cfg, c)
    out = rec.p("clips", c["id"], "draft.ass")
    cache = rec.p("clips", c["id"], "draft.json")
    old = load_json(cache) if cache.exists() else {}
    if source == "review":
        lines = review_lines(rec, c, log)
        data = {"source": "review", "lines": lines}
    else:
        got = _asr_lines(rec, c, old, out, force, log)
        if got is None:
            return out
        lines, data = got
    if _save(out, cache, _text(rec, c, lines), old, data, log):
        from .transcript import OTHER

        named = sum(1 for x in lines if x.get("member") not in (None, "待定", OTHER))
        how = "审核过的字幕，和成片里的一样，没送火山" if source == "review" else \
            f"重新识别；认出成员 {named} 行，其中人工标的 {data.get('manual', 0)} 行，待查 {sum(1 for x in lines if x.get('flag'))} 行"
        log(f"  字幕草稿 {len(lines)} 行（{how}）→ {out}")
    else:
        log(f"  字幕草稿没变（{SOURCES[source]}和上次一样），draft.ass 不动")
    return out


def review_lines(rec, c: dict, log=print) -> list[dict]:
    """审核过的字幕 → 草稿的行，和成片里烧的一模一样：render.clip_segments（叠了人工改字、补句、拆开合并、认出的歌词）
    + transcript.screen_lines（长句照样拆屏、说完照样多停 [subtitle] lead_out），唱的行首加 ♪。
    样式照成片（transcript.sub_member）：认出 / 标了成员的写成员，待定和人工标成其他的写「其他」，
    没认过人的空着（写的时候用片段的字幕样式，团播是「待定」）。Name 栏是火山给的说话人编号。"""
    from . import cut
    from .render import _scaled_size, clip_segments
    from .transcript import hold_args, screen_chars, screen_lines, sub_member, sub_size

    cfg = rec.cfg
    segs, _ = clip_segments(rec, c, log)
    pieces, _, _ = cut.layout(rec, c)
    w, h = _scaled_size(rec.meta["width"], rec.meta["height"], cfg["render"]["max_height"])
    lead, chain = hold_args(cfg)
    members = {m for m in cfg["subtitle"]["colors"] if m != "通用"}
    out = []
    for x in screen_lines(segs, screen_chars(w, h, sub_size(cfg)), 0.0, cut.total(pieces), lead, chain):
        seg = x["seg"]
        out.append({"s": round(x["s"], 3), "e": round(x["e"], 3), "t": ("♪" if x.get("song") else "") + x["text"],
                    "member": sub_member(seg, members), "label": str(seg.get("spk") or "")})
    return out


def _asr_lines(rec, c: dict, old: dict, out: Path, force: bool, log) -> tuple[list[dict], dict] | None:
    """重新送火山识别出草稿的行（[subtitle] draft_source = "asr"）。返回 (行, 存进 draft.json 的)，不用重写时返回 None。

    每一段按成片范围（前后各多 PAD 秒，不到 MIN_REQUEST_SEC 的往两边扩）单独送一次云端识别：整段一次送，说话人编号在段里是一致的
    （实时模式按块送的编号块与块之间对不上）；开了声纹模块就认成员，按 B 站习惯重切，开了 VAD 模块再微调起点；
    最后带上审核界面里人工标的说话人。多段拼接的候选按 cut.layout 换算到成片时间，字幕在转场正中间换。
    识别结果按各段起止 + 本场成员缓存在 draft.json：没变、人工标注也没变就不重写；只是人工标注变了（或者上次是用审核过的字幕出的）
    就用缓存的识别结果重写，不再送识别。"""
    from . import cut, hotwords as hw, voiceprint as vp
    from .asr import ensure_audio, vad
    from .asr import volcengine as volc
    from .session import load_json

    cfg = rec.cfg
    sc = cfg["subtitle"]
    pieces, _, _ = cut.layout(rec, c)
    key = [[p.rec.id, p.s, p.e, round(p.out, 3), round(p.lo, 3), round(p.hi, 3)] for p in pieces]
    lineup = vp.lineup_of(rec)
    if lineup:  # 本场成员改了要重新认人（识别结果里只存了认出的名字），重送一次
        key.append(["本场成员", *lineup])
    clip_segs = cut.segments(pieces, cfg["asr"].get("context", ""))  # 成片时间轴上的转写，带人工标的说话人
    marks = [[round(x["s"], 2), x.get("member") or "", x["member_src"]] for x in clip_segs if x.get("member_src")]
    same = old.get("key") == key
    if out.exists() and not force and same and old.get("marks", []) == marks and old.get("source", "asr") == "asr":
        return None
    sent = 0.0
    if not force and same and "raw" in old:
        raw = old["raw"]
        log("  用上次的识别结果重写字幕草稿（不再送识别）")
    else:
        got = vp.load(cfg, log)
        bank, emb = got if got else (None, None)
        use_vad = vad.enabled(cfg, log)
        client = volc.Client(cfg, log, stage="draft")
        raw = []
        for p in pieces:
            extra = max(PAD, (MIN_REQUEST_SEC - p.dur) / 2)
            a0, a1 = max(0.0, p.s - extra), min(p.rec.duration, p.e + extra)
            audio = read_range(ensure_audio(p.rec, log), a0, a1)
            events = load_json(p.rec.p("danmaku.json")) if p.rec.has("danmaku.json") else None
            words = hw.for_window(cfg, events, a0, a1)
            segs = volc.recognize_audio(client, cfg, audio, a0, words, f"{a0:.0f}", log=log)
            if bank:
                vp.name_speakers(segs, audio, cfg, embedder=emb, bank=bank, offset=a0, allowed=lineup)
            ls = resegment(words_of(segs), max_chars=sc["draft_max_chars"])
            for x in ls:
                x["label"] = str(x["label"] or "")
            ls = adjust_timing(ls, speech_prob(audio) if use_vad else None, offset=a0, max_shift=sc["draft_snap_start"],
                               end_shift=sc["draft_snap_end"], lead_out=sc["draft_lead_out"],
                               chain_gap=sc["draft_chain_gap"])
            for x in ls:
                s, e = max(x["s"] - p.s + p.out, p.lo), min(x["e"] - p.s + p.out, p.hi)
                if e - s >= 0.1:
                    raw.append({**x, "s": round(s, 3), "e": round(e, 3)})
        sent = client.sent_sec
    lines = [dict(x) for x in raw]
    manual = apply_manual(lines, clip_segs)
    return lines, {"source": "asr", "key": key, "marks": marks, "raw": raw, "lines": lines, "manual": manual,
                   "sent_sec": round(sent or old.get("sent_sec", 0.0), 1)}


def _text(rec, c: dict, lines: list[dict]) -> str:
    from . import cut, notes
    from .render import _scaled_size, sub_font_of, sub_style
    from .transcript import other_style, sub_outline, sub_size

    cfg = rec.cfg
    w, h = _scaled_size(rec.meta["width"], rec.meta["height"], cfg["render"]["max_height"])
    style = sub_style(rec, c)  # 单播是主播的样式；团播、对不上的是「通用」→ 没认成员的行标「待定」
    return draft_text(lines, cfg["subtitle"]["colors"], title=f"{c['id']} 字幕草稿 {c.get('title', '')}", video="clip.mp4",
                      width=1080 if h > w else 1920, height=1920 if h > w else 1080,
                      default="待定" if style == "通用" else style, other=other_style(cfg), outline=sub_outline(cfg),
                      notes=notes.events(c, cut.layout(rec, c)[0]), **_look(cfg, sub_font_of(cfg), c))


def _look(cfg: dict, sf: dict, c: dict | None = None) -> dict:
    """草稿的字体、字号：默认的写「微软雅黑」（和原来一字不差，Aegisub 字体列表里认），选了别的写它的族名；字号照 [subtitle] size；
    字幕往上抬照这条候选的（sub_lift，没抬的不写，和原来一字不差）。"""
    from .transcript import sub_lift, sub_size

    out = {"font": "微软雅黑" if not sf["key"] else sf["ass"], "bold": sf["bold"], "size": sub_size(cfg)}
    if sub_lift(cfg, c):
        out["lift"] = sub_lift(cfg, c)
    return out


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _edited(cur: str, out: Path, cache: Path, old: dict) -> bool:
    """draft.ass（内容 cur）是不是被人改过：和 draft.json 记的 gen（上次生成内容的 sha1）对不上；
    老 draft.json 没记 gen 的按修改时间认（draft.ass 比 draft.json 晚 2 秒以上，两个是一起写的），连 draft.json 都没有的算改过。"""
    if old.get("gen"):
        return _digest(cur) != old["gen"]
    return not cache.exists() or out.stat().st_mtime > cache.stat().st_mtime + 2


def _save(out: Path, cache: Path, text: str, old: dict, data: dict, log) -> bool:
    """把草稿写进 draft.ass，写了返回 True。draft.json 的 gen 记着上次生成的内容（sha1）：
    - 这次生成的和上次一样（或者和文件里的一样）：不动 draft.ass——人在 Aegisub 里改过的照样留着；
    - 不一样（审核过的字幕改了、重新识别了）：draft.ass 被人改过（和 gen 对不上）先另存成 draft.改过-<时间>.ass 再写新的。"""
    import shutil
    import time

    from .session import save_json

    gen = _digest(text)
    cur = out.read_text(encoding="utf-8-sig") if out.exists() else None
    if cur is not None and (old.get("gen") == gen or cur == text):
        if old.get("gen") != gen or any(old.get(k) != v for k, v in data.items()):
            save_json(cache, {**old, **data, "gen": gen})
        return False
    if cur is not None:
        if _edited(cur, out, cache, old):
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bak, n = out.with_name(f"draft.改过-{stamp}.ass"), 2
            while bak.exists():
                bak, n = out.with_name(f"draft.改过-{stamp}-{n}.ass"), n + 1
            shutil.copy2(out, bak)
            log(f"  draft.ass 在 Aegisub 里改过：原来的另存成 {bak.name}，再写新的草稿")
    out.write_text(text, encoding="utf-8-sig")
    save_json(cache, {**old, **data, "gen": gen})
    return True
