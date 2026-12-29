"""转写结果的数据格式与字幕输出（SRT / ASS）。

transcript.json:
  {"backend": "...", "model": "...", "segments": [{"s": 起始秒, "e": 结束秒, "t": "文本"}, ...]}
transcript_edits.json（审核界面里人工改的字、标的说话人，叠加在转写上，不改 transcript.json）:
  {"edits": [{"s": 原句起始秒, "orig": "原文", "text": "改后", "deleted": false, "member": "嘉然", "at": "修改时间"}, ...],
   "speakers": {"600:1": "贝拉", ...}, "lineup": ["嘉然", "贝拉"]}
  edits 里的 member 是单句标的说话人（没有这个键 = 没单独标）；speakers 是按说话人编号整批标的（编号只在一次识别请求里有效，
  所以是「块起点秒:编号」）。成员是 "" 表示人工标成「其他」（不是成员说的；原来叫「不标」「不确定」）：字幕用「其他」样式（sub_member）。
  lineup 是人工标的本场成员：声纹自动认人只在这几位里挑（voiceprint.apply_lineup），审核页面标说话人也只列这几位。
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from pathlib import Path

from .session import Recording, load_json

# 长句按这些位置断开；歌词纠错后的句子没有标点、用空格分句，空格也算
_PUNCT_SPLIT = re.compile(r"(?<=[，。！？、；,.!?;…~～ ])")
# 字幕里不留这些标点，换成空格断开（B 站字幕的习惯）；数字里的小数点不动
_INNER_PUNCT = re.compile(r"[，。、；：？！,;:?!]|(?<!\d)\.(?!\d)")


def norm_text(text: str) -> str:
    """只留文字、数字、字母（小写），用于比对。"""
    return re.sub(r"[\W_]+", "", text).lower()


def is_echo(text: str, context: str) -> bool:
    """Qwen3-ASR 在唱歌、没人说话的段落会把 asr.context（热词提示）原样念出来，实测整句或半句出现。

    判定：和提示词连续重合 10 个字以上；或者重合部分占整句六成以上、至少 5 个字，且含一个三字以上的提示词
    （只念成员名的点名「嘉然贝拉乃琳」不算）。
    """
    a, ctx = norm_text(text), norm_text(context)
    if len(a) < 5 or not ctx:
        return False
    m = SequenceMatcher(None, a, ctx, autojunk=False).find_longest_match(0, len(a), 0, len(ctx))
    if m.size >= 10:
        return True
    if m.size < 5 or m.size < 0.6 * len(a):
        return False
    hit = a[m.a : m.a + m.size]
    words = (norm_text(w) for w in re.split(r"[\s，。：:、,;；]+", context))
    return any(len(w) >= 3 and w in hit for w in words)


def is_noise(seg: dict, context: str) -> bool:
    """不该上字幕的句子：复读提示词，或者一两个字却挂了 5 秒以上（唱歌前奏里的幻觉，如单独一个「我」挂 10 秒、
    提示词被拆成「虚」「拟」「偶」逐字各挂 8 秒）。3~5 秒的多是唱歌拖长音，保留。"""
    return is_echo(seg["t"], context) or (len(norm_text(seg["t"])) <= 2 and seg["e"] - seg["s"] > 5.0)


def load_segments(rec: Recording) -> list[dict]:
    return load_json(rec.p("transcript.json"))["segments"]


def load_named(rec: Recording) -> list[dict]:
    """转写句子，标了本场成员时自动认的成员只在这几位里挑（不含人工改字、人工标的说话人）。
    定位、话题、AI 修正用它；出片、审核界面用 load_edited。"""
    from .voiceprint import apply_lineup, lineup_of

    t = load_json(rec.p("transcript.json"))
    return apply_lineup(t["segments"], t.get("speakers"), lineup_of(rec), rec.cfg)


def covered(rec: Recording) -> float:
    """转写覆盖到这个文件的第几秒：跟直播时（partial）是 transcript.json 的 covered，第一块还没转写出来（还没有这个文件）是 0，
    转写完的是 inf（整个文件都有）。"""
    if not rec.has("transcript.json"):
        return 0.0
    try:
        t = load_json(rec.p("transcript.json"))
    except (OSError, ValueError):
        return 0.0
    return float(t.get("covered") or 0) if t.get("partial") else float("inf")


def edit_key(s: float, orig: str) -> tuple[float, str]:
    return round(float(s), 2), orig


def load_edit_doc(rec: Recording) -> dict:
    path = rec.work / "transcript_edits.json"
    return load_json(path) if path.exists() else {}


def load_edits(rec: Recording) -> list[dict]:
    """审核界面里人工改的字（和单句标的说话人）：transcript_edits.json 的 edits。"""
    return load_edit_doc(rec).get("edits", [])


def load_speakers(rec: Recording) -> dict[str, str]:
    """审核界面里按说话人编号整批标的成员：transcript_edits.json 的 speakers。"""
    return load_edit_doc(rec).get("speakers", {})


def _set_member(s: dict, member: str, src: str) -> None:
    if member:
        s["member"] = member
    else:
        s.pop("member", None)
    s["member_src"] = src


def _src_keys(a: dict) -> set:
    return {edit_key(s, o) for s, o in a.get("src") or []}


def line_ops(added: list[dict] | None) -> dict[str, str]:
    """替掉原句的那些句子（带 src，见 store.split_line）各是怎么来的：几句替同一句 = "split"（拆开），
    一句替几句 = "join"（合并），一句替一句 = "time"（改了起止）。键是句子编号。"""
    lines = [a for a in added or [] if a.get("src")]
    out = {}
    for a in lines:
        ks = _src_keys(a)
        if sum(1 for b in lines if _src_keys(b) & ks) > 1:
            out[a["id"]] = "split"
        else:
            out[a["id"]] = "join" if len(ks) > 1 else "time"
    return out


def added_segs(added: list[dict] | None, t0: float | None = None, t1: float | None = None) -> list[dict]:
    """人工补的句子（transcript_edits.json 的 added：转写漏掉的话）当成转写句子：带 added（编号），没有 spk、没有逐字时间；
    单独标了说话人的带 member_src「句」。给了 t0 / t1 只要和这段重叠的。
    审核页面字幕时间轴拆开 / 合并 / 改过起止的句子也存在 added 里：另带 src（替掉的原句）、op（line_ops）、
    原句的逐字时间 w、说话人编号 spk，删掉的带 deleted（只标记，不然原句又冒出来）。"""
    ops = line_ops(added)
    out = []
    for a in added or []:
        if t0 is not None and not (a["e"] > t0 and a["s"] < t1):
            continue
        s = {"s": a["s"], "e": a["e"], "t": a["text"], "added": a["id"]}
        if a.get("deleted"):  # 按 D 删的、替原句的句子删了：只标记（字还在，能恢复）
            s["deleted"] = True
        if a.get("src"):
            s.update(src=a["src"], op=ops[a["id"]])
            for k in ("w", "spk"):
                if a.get(k):
                    s[k] = a[k]
        if "member" in a:
            _set_member(s, a["member"], "句")
        out.append(s)
    return out


def apply_edits(segs: list[dict], edits: list[dict], speakers: dict[str, str] | None = None,
                added: list[dict] | None = None) -> list[dict]:
    """把人工改字、标的说话人叠加到转写句子上，不动 transcript.json。按原句的开始时间 + 原文对应，转写重跑过对不上的修改不生效
    （仍留在文件里）。改过的句子带 orig（原文）和 edited，删掉的带 deleted。
    说话人：单句标的优先，其次按编号整批标的，都没有就用声纹认的；人工标过的带 member_src（"句" / "编号"）。
    added：人工补的句子（见 added_segs），按开始时间插进去。其中带 src 的替掉了原句：被指着的原句不出，
    它们没单独标说话人的，按自己的说话人编号整批标的、再不行跟着原句声纹认的。"""
    if added:
        hidden = set().union(*(_src_keys(a) for a in added))
        auto = {edit_key(s["s"], s["t"]): s for s in segs if edit_key(s["s"], s["t"]) in hidden}
        for a in added:
            if not a.get("src") or "member_src" in a:
                continue
            if a.get("spk") in (speakers or {}):
                _set_member(a, speakers[a["spk"]], "编号")
                continue
            o = next((auto[k] for k in _src_keys(a) if k in auto), None)
            if o is not None and o.get("member"):
                a["member"] = o["member"]
        keep = [s for s in segs if edit_key(s["s"], s["t"]) not in hidden] if hidden else segs
        return sorted(apply_edits(keep, edits, speakers) + added, key=lambda s: s["s"])
    if not edits and not speakers:
        return segs
    by_key = {edit_key(e["s"], e["orig"]): e for e in edits}
    speakers = speakers or {}
    out = []
    for s in segs:
        e = by_key.get(edit_key(s["s"], s["t"]))
        spk = s.get("spk")
        if e is None and spk not in speakers:
            out.append(s)
            continue
        s = dict(s)
        if e and (e.get("text", s["t"]) != s["t"] or e.get("deleted")):
            s.update(t=e.get("text", s["t"]), orig=s["t"], edited=True)
            if e.get("deleted"):
                s["deleted"] = True
        if e and "member" in e:
            _set_member(s, e["member"], "句")
        elif spk in speakers:
            _set_member(s, speakers[spk], "编号")
        out.append(s)
    return out


def load_edited(rec: Recording) -> list[dict]:
    doc = load_edit_doc(rec)
    return apply_edits(load_named(rec), doc.get("edits", []), doc.get("speakers"), added_segs(doc.get("added")))


def in_range(segs: list[dict], t0: float, t1: float) -> list[dict]:
    return [s for s in segs if s["e"] > t0 and s["s"] < t1]


# 剪点不切进相邻句：补的余量只在句间停顿里，离相邻句至少留 GUARD 秒，
# 停顿比 2×GUARD 还短就落在停顿正中间；和相邻句重叠（抢话）没有停顿可落，就从这句开头 / 结尾切
GUARD = 0.12


def lead_in(segs: list[dict], i: int, pad: float) -> float:
    """片段从第 i 句开始时的起点：往前留 pad 秒，但不切进前面的句子（见 GUARD）。"""
    s = segs[i]["s"]
    prev = max((x["e"] for x in segs[max(0, i - 3):i]), default=None)  # 按开头排序，前面长句的结尾可能更晚，看前几句
    t = s - pad
    if prev is not None and prev > t - GUARD:
        t = s if prev >= s else max(t, prev + min(GUARD, (s - prev) / 2))
    return max(0.0, t)


def tail_out(segs: list[dict], j: int, pad: float, duration: float | None = None) -> float:
    """片段到第 j 句结束时的终点：往后留 pad 秒，但不切进后面的句子（见 GUARD）。"""
    e = segs[j]["e"]
    nxt = min((x["s"] for x in segs[j + 1:j + 4]), default=None)
    t = e + pad
    if nxt is not None and nxt < t + GUARD:
        t = e if nxt <= e else min(t, nxt - min(GUARD, (nxt - e) / 2))
    return t if duration is None else min(duration, t)


def first_at(segs: list[dict], t: float) -> int | None:
    """从 t 开始（或包含 t）的第一句的下标；t 之后没有句子返回 None。"""
    return next((i for i, x in enumerate(segs) if x["e"] > t), None)


def last_at(segs: list[dict], t: float) -> int | None:
    """到 t 为止（或包含 t）的最后一句的下标；t 之前没有句子返回 None。"""
    return next((i for i in range(len(segs) - 1, -1, -1) if segs[i]["s"] < t), None)


def heard(s: dict, t0: float, t1: float) -> bool:
    """这句在 [t0, t1] 里听得到的部分够不够上字幕：至少 0.4 秒，或者这句一半以上（短句整句都在里面也算）。
    只露出一点点的（剪点切进去的半个字）不上字幕，免得结尾闪一下下一句。"""
    got = min(s["e"], t1) - max(s["s"], t0)
    return got > 0 and got >= min(0.4, 0.5 * (s["e"] - s["s"]))


def _srt_ts(t: float) -> str:
    t = max(t, 0)
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def _ass_ts(t: float) -> str:
    t = max(t, 0)
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs % 360000 // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def display_chunks(text: str, max_chars: int) -> list[str]:
    """出片时一屏放不下的长句按标点切成几屏（合并过短的碎片，没有标点的长段均分），拼起来就是原文。"""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    for p in (p for p in _PUNCT_SPLIT.split(text) if p):
        if len(p) > max_chars:  # 没有标点的长段：均分，避免切出一两个字的尾巴
            n = -(-len(p) // max_chars)
            step = -(-len(p) // n)
            chunks += [p[i : i + step] for i in range(0, len(p), step)]
        elif chunks and len(chunks[-1]) + len(p) <= max_chars:
            chunks[-1] += p
        else:
            chunks.append(p)
    return chunks


def char_times(seg: dict) -> list[float] | None:
    """句子里每个字（去掉空白）开始念的时间，按逐字时间算（一个词几个字时在词里按字数插值）。
    人工改过字（或者认歌换成了歌词）的按原文对齐：没动的字用原来的时间，换掉 / 插进来的在原文那几个字的时间里均分。
    没有逐字时间（补的句子、本地转写）返回 None，拆屏只能按字数比例分。"""
    w = seg.get("w")
    if not w:
        return None
    times: list[float] = []
    src = ""
    for s, e, t in w:
        t = re.sub(r"\s", "", t)
        times += [s + (e - s) * k / len(t) for k in range(len(t))]
        src += t
    dst = re.sub(r"\s", "", seg["t"])
    if src == dst or not times:
        return times or None
    out: list[float] = [seg["s"]] * len(dst)
    for tag, a0, a1, b0, b1 in SequenceMatcher(None, src, dst, autojunk=False).get_opcodes():
        if tag == "equal" or (tag == "replace" and a1 - a0 == b1 - b0):
            out[b0:b1] = times[a0:a1]
        elif tag in ("replace", "insert"):
            t0 = times[a0] if a0 < len(times) else seg["e"]
            t1 = times[a1] if a1 < len(times) else seg["e"]
            out[b0:b1] = [t0 + (t1 - t0) * k / (b1 - b0) for k in range(b1 - b0)]
    return out


_SPLIT_PUNCT = set("，。！？、；：,.!?;:…~～")
PUNCT_SNAP = 0.35  # 按时间拆时，这么近的范围里有标点后面的字缝就拆在那（拆在标点后面比拆在词中间好）


def split_point(line: dict, at_char: int | None = None, at_time: float | None = None) -> tuple[int, float]:
    """一句（{s, e, text, w?}）拆成两句的位置：给 at_char（拆在文字的第几个字符前面，改字框里的光标）或 at_time
    （播放位置：挑开始念的时间离它最近的字缝，附近有标点后面的优先），返回 (文字里的位置, 第二句开始的时间)。
    有逐字时间按逐字时间（char_times，第二句从它第一个字开始念的时候开始），没有按字数比例。"""
    text = line["text"]
    vis = [i for i, ch in enumerate(text) if not ch.isspace()]
    n = len(vis)
    if n < 2:
        raise ValueError("这句只有一个字，拆不开")
    ct = char_times({"s": line["s"], "e": line["e"], "t": text, "w": line.get("w")})
    span = max(line["e"] - line["s"], 1e-6)
    when = (lambda j: ct[j]) if ct else (lambda j: line["s"] + span * j / n)
    if at_char is not None:
        j = sum(1 for i in vis if i < int(at_char))
        if not 0 < j < n:
            raise ValueError("拆开的位置要在这句中间（光标放在两个字之间）")
        return vis[j], when(j)
    if at_time is None:
        raise ValueError("要给拆开的位置")
    near = lambda j: abs(when(j) - at_time)  # noqa: E731
    j = min(range(1, n), key=near)
    punct = [k for k in range(1, n) if text[vis[k - 1]] in _SPLIT_PUNCT and near(k) <= PUNCT_SNAP]
    if punct:
        j = min(punct, key=near)
    return vis[j], (when(j) if ct else float(at_time))


def split_for_display(seg: dict, max_chars: int) -> list[dict]:
    """长句按标点切成几屏（display_chunks），保证一屏一行。每屏从它第一个字开始念的时候换上（char_times，逐字时间），
    对不上逐字时间的按字数比例分。几屏首尾相接，最后一屏到句子结尾。"""
    chunks = display_chunks(seg["t"], max_chars)
    if len(chunks) < 2:
        return [seg]
    times, starts, pos = char_times(seg), [], 0
    total = sum(len(re.sub(r"\s", "", c)) for c in chunks) or 1
    for c in chunks:
        if times is not None:
            starts.append(times[pos] if pos < len(times) else seg["e"])
        else:
            starts.append(seg["s"] + (seg["e"] - seg["s"]) * pos / total)
        pos += len(re.sub(r"\s", "", c))
    starts[0] = seg["s"]
    ends = starts[1:] + [seg["e"]]
    return [{**seg, "s": a, "e": max(a, b), "t": c} for a, b, c in zip(starts, ends, chunks)]


# 字幕多停一会儿：
# 火山给的句子结束 = 最后一个字念完（11-05 两场 1488 句全是），原来字幕跟着就没了。每行往后多停 LEAD_OUT 秒，
# 但不压到下一行（不管谁说的：烧录字幕都在底部，压上会叠成两行）、不越过这一段的结尾；多停以后离下一行不到 CHAIN_GAP 秒的
# 直接接到下一行开头（不闪一下空白）。本来就和下一行重叠的（抢话）不动。11-05 两场：和下一句空不到 0.8 秒的约四成。
LEAD_OUT = 0.8
CHAIN_GAP = 0.3


def hold(lines: list[dict], lead_out: float = LEAD_OUT, chain_gap: float = CHAIN_GAP) -> list[dict]:
    """lines: [{"s", "e", "hi"?, ...}] 同一条时间轴上的字幕行（hi = 这一行最多显示到哪：多段拼接时那一段的结尾、片尾），
    按上面的规则往后延，返回新列表（按开始时间排好）。lead_out 是 0 就原样返回（只排序）。"""
    out = sorted((dict(x) for x in lines), key=lambda x: (x["s"], x["e"]))
    if lead_out <= 0:
        return out
    for i, x in enumerate(out):
        hi = x.get("hi", float("inf"))
        nxt = out[i + 1]["s"] if i + 1 < len(out) else float("inf")
        if nxt < x["e"] or x["e"] >= hi:  # 和下一行本来就重叠 / 已经到这一段的结尾
            continue
        e = min(x["e"] + lead_out, nxt, hi)
        if nxt <= hi and nxt - e < chain_gap:
            e = nxt
        x["e"] = max(x["e"], e)
    return out


def hold_args(cfg: dict) -> tuple[float, float]:
    """[subtitle] lead_out / chain_gap（设置页第 5 步改 lead_out），限在 0～2 秒。"""
    st = cfg.get("subtitle", {})
    clip = lambda v, d: min(2.0, max(0.0, float(d if v is None else v)))  # noqa: E731
    return clip(st.get("lead_out"), LEAD_OUT), clip(st.get("chain_gap"), CHAIN_GAP)


OUTLINE = 6.0  # 字幕描边：1080p 横屏字号 90 时的像素


def sub_outline(cfg: dict) -> float:
    """[subtitle] outline（设置页第 5 步改），限在 2～16；不是数字的按默认。"""
    try:
        v = float(cfg.get("subtitle", {}).get("outline", OUTLINE))
    except (TypeError, ValueError):
        return OUTLINE
    return min(16.0, max(2.0, v))


SIZE = 90  # 字幕字号：1080p 横屏的像素；别的分辨率按短边等比缩，竖屏另按画面宽算（见 write_ass）
SIZES = (40, 160)  # [subtitle] size 能填的范围


def sub_size(cfg: dict) -> int:
    """[subtitle] size（1080p 横屏时的字号，设置页第 5 步改），限在 40～160；不是数字的按默认 90。"""
    try:
        v = float(cfg.get("subtitle", {}).get("size", SIZE))
    except (TypeError, ValueError):
        return SIZE
    return round(min(SIZES[1], max(SIZES[0], v)))


# 字幕往上抬：画面高的百分之几，0 = 原来的位置（贴着底边）。
# 全局 [subtitle] lift（设置页第 5 步），每条候选单独调的存 sub_lift（审核页面出片那一行「字幕位置」，没写 = 跟全局）
LIFTS = (0, 75)


def clean_lift(v) -> int:
    """抬高的百分比：整数、限在 0～75；不是数字的抛 ValueError。"""
    if isinstance(v, bool):
        raise ValueError("字幕往上抬多少要填数字（0～75，画面高的百分之几）")
    try:
        x = round(float(v))
    except (TypeError, ValueError):
        raise ValueError("字幕往上抬多少要填数字（0～75，画面高的百分之几）") from None
    return min(LIFTS[1], max(LIFTS[0], x))


def sub_lift(cfg: dict, c: dict | None = None) -> int:
    """这条成片字幕往上抬画面高的百分之几：候选单独调的（sub_lift）> 全局 [subtitle] lift；写错了的按 0（贴底）。"""
    for v in ((c or {}).get("sub_lift"), cfg.get("subtitle", {}).get("lift", 0)):
        if v is None:
            continue
        try:
            return clean_lift(v)
        except ValueError:
            continue
    return 0


def base_px(width: int, height: int, size: float = SIZE) -> int:
    """这个画面里字幕的字号：横屏 = 画面高 × size / 1080（1080p 字号 90 时就是 90），竖屏 = 画面宽 × 7.5% × size / 90。"""
    portrait = height > width
    return round(min(width, height) * (0.075 if portrait else 90 / 1080) * size / SIZE)


def outline_px(fs: float, outline: float = OUTLINE) -> int:
    """字号 fs 的字幕描边几像素：按 90 号时 outline 像素等比缩，最少 2。"""
    return max(2, round(fs * outline / 90))


def display_text(text: str) -> str:
    """字幕显示用的文本：句中标点换成空格，花括号换成全角（避免被 libass 当成特效标签）。"""
    text = re.sub(r"\s+", " ", _INNER_PUNCT.sub(" ", text)).strip()
    return text.replace("{", "｛").replace("}", "｝")


# 「其他」字幕："非成员说话声音都算成这个字幕，
# 规格比任意成员的小一号，颜色中性"；"待定的如果没被手动标记成成员那就是其他……NPC、唱歌这些靠人工标记成成员的，
# 如果没标记就说明不是"。所以声纹认不准的（待定）、人工标成「其他」的（member ""，带 member_src）都用它；
# 没开声纹、根本没认过人的句子照旧用片段的字幕样式（单播 = 主播色）。颜色、缩放在 [subtitle] other_color / other_scale。
OTHER = "其他"
UNSURE = "待定"  # 和 voiceprint.UNKNOWN 一样（这里不导入 voiceprint：它要 numpy）


def sub_member(seg: dict, members) -> str | None:
    """这句字幕用哪个样式：成员名（在 members 里的）/ OTHER（待定、人工标成其他的）/ None（片段的字幕样式）。
    成片字幕、审核页面的字幕预览（index.html 的 subKey 照这个写）都按它。"""
    m = seg.get("member")
    if m and m in members:
        return m
    if m in (UNSURE, OTHER) or (not m and seg.get("member_src")):
        return OTHER
    return None


def other_style(cfg: dict) -> dict:
    """「其他」字幕的描边色和字号（成员字号的几倍）：[subtitle] other_color / other_scale。"""
    st = cfg.get("subtitle", {})
    return {"color": st.get("other_color") or "#606060",
            "scale": min(1.0, max(0.5, float(st.get("other_scale") or 0.85)))}


def ass_color(rgb: str) -> str:
    """#RRGGBB → ASS 的 &H00BBGGRR。"""
    h = rgb.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def write_srt(segs: list[dict], path: Path, offset: float = 0.0) -> None:
    lines = []
    for i, s in enumerate(segs, 1):
        lines += [str(i), f"{_srt_ts(s['s'] - offset)} --> {_srt_ts(s['e'] - offset)}", s["t"].strip(), ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def screen_chars(width: int, height: int, size: float = SIZE) -> int:
    """烧录字幕一屏最多放几个字（超过就按标点拆成几屏）：横屏 1080p 18 个字；竖屏一行放不下几个字，允许一屏两行。
    size：字号（[subtitle] size，sub_size），字大了一屏放的字少（最少 4 个）。"""
    portrait = height > width
    px = base_px(width, height, size)
    line_chars = max(8 if size <= SIZE else 4, int(width * 0.88 / px))
    return line_chars * 2 if portrait else line_chars  # 竖屏 libass WrapStyle 0 会均匀折成两行


def write_ass(segs: list[dict], path: Path, width: int, height: int, font: str,
              t0: float = 0.0, t1: float | None = None, color: str = "#292929",
              member_colors: dict | None = None, lead_out: float = 0.0, chain_gap: float = CHAIN_GAP,
              other: dict | None = None, outline: float = OUTLINE, font_size: float = SIZE, bold: bool = True,
              lift: float = 0) -> None:
    """生成烧录用 ASS。只保留 [t0, t1] 内的部分，时间平移到 0 起。

    1080p 横屏下字号 90、描边 6、阴影 3、底边距 20；其他尺寸按短边等比缩放，竖屏字号略小、底边留高一些。
    唱歌的句子（seg["song"]）行首加 ♪。
    member_colors 给了时，声纹认出成员的句子（seg["member"]）用该成员的描边色；other（{color, scale}，见 other_style）
    也给了时，待定的、人工标成其他的句子用「其他」样式（小一号、中性色，sub_member），其余用 color。
    lead_out / chain_gap：每行说完后多停一会儿、离下一行很近的直接接上（hold；出片时按 [subtitle] 配置传）。
    outline：90 号字时描边几像素（[subtitle] outline，sub_outline），别的字号等比缩。
    font_size：1080p 横屏时的字号（[subtitle] size，sub_size；默认 90），底边距不跟着变（字幕底边在原来的位置）；
    font / bold：字体族名和粗不粗（fonts.sub_font，默认微软雅黑加粗）。
    lift：字幕往上抬画面高的百分之几（sub_lift；0 = 原来的位置），只加在底边距上，对齐方式不变（多行往上长）。
    """
    member_colors = {m: c for m, c in (member_colors or {}).items() if m != "通用"}
    portrait = height > width
    base = base_px(width, height)
    size = base_px(width, height, font_size)
    max_chars = screen_chars(width, height, font_size)
    margin_v = (round(height * 0.12) if portrait else round(base * 2 / 9)) + round(height * lift / 100)
    margin_lr = round(base / 6)
    b = -1 if bold else 0

    def style_line(name: str, c: str, fs: int) -> str:
        ol, shadow = outline_px(fs, outline), max(1, round(fs / 30))
        return (f"Style: {name},{font},{fs},&H00FFFFFF,&H000000FF,{ass_color(c)},&H00000000,{b},0,0,0,100,100,0,0,1,"
                f"{ol},{shadow},2,{margin_lr},{margin_lr},{margin_v},1\n")

    styles = "".join(style_line(m, c, size) for m, c in member_colors.items())
    if other and member_colors:
        styles += style_line(OTHER, other["color"], round(size * other["scale"]))
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line("Default", color, size)}{styles}
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    styled = set(member_colors) | ({OTHER} if other and member_colors else set())
    lines = []
    for x in screen_lines(segs, max_chars, t0, t1, lead_out, chain_gap):
        text = x["text"]
        if x.get("song"):
            text = "♪" + text
        style = sub_member(x["seg"], member_colors)
        style = style if style in styled else "Default"
        lines.append(f"Dialogue: 0,{_ass_ts(x['s'] - t0)},{_ass_ts(x['e'] - t0)},{style},,0,0,0,,{text}")
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8-sig")


def screen_lines(segs: list[dict], max_chars: int, t0: float = 0.0, t1: float | None = None,
                 lead_out: float = 0.0, chain_gap: float = CHAIN_GAP) -> list[dict]:
    """烧录字幕实际上屏的每一行 [{s, e, text, member?, song?, seg}]（和 write_ass 一样：长句拆屏、截到 [t0, t1] 和各段的 lo / hi、
    多停 lead_out 秒），时间还在 segs 的时间轴上。审核页面的字幕时间轴也用它画「出片时这句怎么显示」。"""
    end = t1 if t1 is not None else float("inf")
    out = []
    for seg in segs:
        for s in split_for_display(seg, max_chars):
            # lo / hi：多段拼接时这一段在成片里的显示范围（见 cut.segments）
            hi = min(end, s.get("hi", end))
            a, b = max(s["s"], t0, s.get("lo", t0)), min(s["e"], hi)
            if b - a < 0.05:
                continue
            text = display_text(s["t"])
            if text:
                out.append({"s": a, "e": b, "hi": hi, "text": text, "member": s.get("member"), "song": s.get("song"), "seg": seg})
    return [{k: v for k, v in x.items() if k != "hi"} for x in hold(out, lead_out, chain_gap)]
