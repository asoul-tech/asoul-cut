"""说明文字：成片画面上方叠一句话。

所以说明文字单独一层（和合集的章节标题一样另写一个 ASS、压在说话字幕下面一层），放画面上方（正中 / 左上 / 右上），
半透明黑底白字，不和底部的说话字幕挤。每条挂在**原片时间**上（候选的 notes：[{rid?, s, e, text, pos}]，s / e 是那个录播文件里的秒数），
出片时按剪辑（cut.layout）换算到成片时间：改了入出点、剪掉一段，说明文字跟着内容走，剪掉的部分里的不出。
字幕版、无字幕版、弹幕版、预览成片效果都压（它是剪辑的一部分，不是说话字幕）；字幕草稿（draft.ass）里也带上，样式名「说明」。
"""

from __future__ import annotations

from pathlib import Path

# 位置：名字 → (页面上的叫法, ASS 的 Alignment)
POS = {"top": ("上方正中", 8), "tl": ("左上", 7), "tr": ("右上", 9)}
MAX_NOTES = 20
MAX_LEN = 60
STYLE = "说明"


def clean(notes, rid: str = "") -> list[dict]:
    """整理页面传来的说明文字：去掉首尾空白、空字的不要；起止要对（结束晚于开始）；位置不认识的算上方正中。
    rid 是这条候选自己的文件（和它一样的不存）。不合格抛 ValueError。"""
    if not isinstance(notes, list):
        raise ValueError("说明文字要是一个列表")
    out = []
    for n in notes:
        if not isinstance(n, dict):
            raise ValueError("每条说明文字要有开始、结束和文字")
        text = " ".join(str(n.get("text") or "").split())
        if not text:
            continue
        if len(text) > MAX_LEN:
            raise ValueError(f"说明文字最多 {MAX_LEN} 个字：{text[:12]}…")
        try:
            s, e = round(float(n["s"]), 2), round(float(n["e"]), 2)
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"「{text[:12]}」的开始、结束时间不对") from None
        if s < 0 or e - s < 0.3:
            raise ValueError(f"「{text[:12]}」的结束要比开始晚（至少 0.3 秒）")
        x = {"s": s, "e": e, "text": text, "pos": n.get("pos") if n.get("pos") in POS else "top"}
        if n.get("rid") and n["rid"] != rid:
            x["rid"] = str(n["rid"])
        out.append(x)
    if len(out) > MAX_NOTES:
        raise ValueError(f"一条片段最多 {MAX_NOTES} 条说明文字")
    return sorted(out, key=lambda x: (x.get("rid", ""), x["s"]))


def events(c: dict, pieces: list) -> list[dict]:
    """说明文字换算到成片时间：[{s, e, text, pos}]。一条横跨剪掉的部分时拆成几段，剪掉的那段不出；
    多段拼接时只在这一段的显示范围里（lo～hi，转场正中间换），和字幕一样。"""
    out = []
    own = pieces[0].rec.id if pieces else ""  # 没写 rid 的是这条自己的文件（第一段一定在它里面，cut.validate）
    for n in c.get("notes") or []:
        for p in pieces:
            if p.rec.id != (n.get("rid") or own):
                continue
            d = p.out - p.s
            a, b = max(n["s"] + d, p.lo), min(n["e"] + d, p.hi)
            if b - a >= 0.2:
                out.append({"s": round(a, 3), "e": round(b, 3), "text": n["text"], "pos": n.get("pos", "top")})
    return sorted(out, key=lambda x: x["s"])


def _ts(t: float) -> str:
    cs = int(round(max(t, 0) * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _esc(s: str) -> str:
    return s.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", " ")


def style_line(size: tuple[int, int], font: str) -> str:
    """「说明」样式：白字、半透明黑底（BorderStyle 3），字号是短边的 5%（1080p 54 号），离上边短边的 4%。位置在每句里用 \\an 改。"""
    w, h = size
    fs = max(18, round(min(w, h) * 0.05))
    m = round(min(w, h) * 0.04)
    return (f"Style: {STYLE},{font},{fs},&H00FFFFFF,&H000000FF,&H60000000,&H60000000,1,0,0,0,100,100,0,0,3,"
            f"{max(4, fs // 4)},0,8,{m},{m},{m},1")


def dialogue(x: dict) -> str:
    return f"Dialogue: 1,{_ts(x['s'])},{_ts(x['e'])},{STYLE},,0,0,0,,{{\\an{POS[x['pos']][1]}\\fad(200,250)}}{_esc(x['text'])}"


def write_ass(c: dict, pieces: list, path: Path, size: tuple[int, int], font: str) -> str | None:
    """这条的说明文字写成单独一层 ASS（出片时压在说话字幕下面），返回文件名；没有说明文字（或都被剪掉了）返回 None。"""
    evs = events(c, pieces)
    if not evs:
        return None
    w, h = size
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", "WrapStyle: 0",
             "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
             "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
             "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
             style_line(size, font), "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    lines += [dialogue(x) for x in evs]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return path.name
