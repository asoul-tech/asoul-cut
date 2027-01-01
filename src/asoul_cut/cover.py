"""封面生成：抽帧 → 清晰度/亮度打分 → （可选）看图模型挑图（llm.cover）→ 按封面样式（大字 / 摞原话）排成图层叠上去。
封面 = 背景 + 图层，封面编辑器（review/cover_edit.html）改的图层存在候选的 cover.edit，画法和自动排版是同一套；
背景可以换成自己传的整张图（cover.bg，见「自己的背景图」）。"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import re
import shutil
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import coverfx, cut, fonts, media, runtime, stickers, usage
from .config import resolve_path
from .llm import LLMError, make_llm
from .session import Recording

FALLBACK_FONTS = fonts.FALLBACK
_warned_fonts: set[str] = set()


def _font(cfg: dict, size: int, key: str | None = None) -> ImageFont.FreeTypeFont:
    """封面用的字体。key：fonts.py 的字体编号（封面字选的字体），None / "" = 默认的 [cover] font_file；
    那个字体这台电脑上没有了（卸载了、字体文件夹里删了）用默认的，提示一次。"""
    if key:
        f = fonts.load(cfg, key, size)
        if f is not None:
            return f
        if key not in _warned_fonts:
            _warned_fonts.add(key)
            print(f"  封面字体 {key} 这台电脑上没有了，先用默认字体")
    for f in [cfg["cover"]["font_file"], *FALLBACK_FONTS]:
        if f and Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


def sample_frames(rec: Recording, c: dict) -> list[tuple[Path, float]]:
    """在候选的各段里均匀抽帧（每段按时长分配张数，掐掉首尾 5%）。返回 [(图, 成片里的时间)]。"""
    cfg = rec.cfg
    n = cfg["cover"]["sample_count"]
    d = rec.p("clips", c["id"], "frames", "x").parent
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    pieces, _, _ = cut.layout(rec, c)
    whole = sum(p.dur for p in pieces)
    portrait = rec.meta["height"] > rec.meta["width"]
    out = []
    for i, p in enumerate(pieces):
        k = max(1, round(n * p.dur / whole))
        a, b = p.s + p.dur * 0.05, p.e - p.dur * 0.05
        fps = k / max(b - a, 1)
        media.run([
            media.ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{a:.3f}", "-i", str(p.rec.src),
            "-t", f"{b - a:.3f}", "-vf", f"fps={fps:.5f},scale={'720:-2' if portrait else '-2:720'}",
            "-q:v", "2", str(d / f"f{i}_%03d.jpg"),
        ])
        frames = sorted(d.glob(f"f{i}_*.jpg"))
        out += [(f, p.out + (a - p.s) + (j + 0.5) / fps) for j, f in enumerate(frames)]
    return out


def frame_score(path: Path) -> float:
    g = np.asarray(Image.open(path).convert("L").resize((320, 320)), dtype=np.float32)
    lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    sharp = math.log1p(lap.var())
    mean, std = g.mean(), g.std()
    bright = 1.0 if 60 <= mean <= 200 else 0.6
    return sharp * bright * min(std / 40, 1.2)


CHOICES = 6  # 留几张候选画面（给看图模型挑，也给人在审核页面换）


def top_frames(frames: list[tuple[Path, float]], n: int = CHOICES) -> list[tuple[Path, float]]:
    """得分高、时间上又分散的 n 张（按得分从高到低）。"""
    scored = sorted(frames, key=lambda f: -frame_score(f[0]))
    top: list[tuple[Path, float]] = []
    gap = (max(t for _, t in frames) - min(t for _, t in frames)) / 11 if frames else 0
    for f in scored:
        if all(abs(f[1] - t[1]) >= gap for t in top):
            top.append(f)
        if len(top) == n:
            break
    return top


def pick_frame(rec: Recording, c: dict, frames: list[tuple[Path, float]]) -> tuple[Path, str]:
    top = top_frames(frames)
    i, why = pick_index(rec, c, top)
    return top[i][0], why


def pick_index(rec: Recording, c: dict, top: list[tuple[Path, float]]) -> tuple[int, str]:
    """从候选画面里挑一张做封面：开了看图模型就让它挑，否则（或者它出错）用清晰度最高的第一张。返回 (第几张, 理由)。"""
    if not top:
        raise RuntimeError("没有抽到帧")
    from .modules import llm_ready

    if not rec.cfg["cover"]["use_vlm"] or len(top) == 1 or not llm_ready(rec.cfg, "cover"):
        return 0, "清晰度最高"

    # 拼一张带编号的联系表给 VLM 选
    thumbs = [Image.open(p).convert("RGB") for p, _ in top]
    tw = 480
    th = int(thumbs[0].height * tw / thumbs[0].width)
    cols = 3
    rows = math.ceil(len(thumbs) / cols)
    sheet = Image.new("RGB", (cols * tw, rows * th), "black")
    draw = ImageDraw.Draw(sheet)
    font = _font(rec.cfg, 56)
    for i, im in enumerate(thumbs):
        x, y = (i % cols) * tw, (i // cols) * th
        sheet.paste(im.resize((tw, th)), (x, y))
        draw.text((x + 12, y + 6), str(i + 1), font=font, fill="#FFE14D", stroke_width=4, stroke_fill="black")
    sheet_path = rec.p("clips", c["id"], "frames", "sheet.jpg")
    sheet.save(sheet_path, quality=88)
    schema = {
        "type": "object",
        "properties": {"best": {"type": "integer", "minimum": 1, "maximum": len(top)}, "reason": {"type": "string"}},
        "required": ["best", "reason"],
    }
    prompt = (
        f"这是一个直播切片视频里抽出的 {len(top)} 张候选画面（左上角有编号）。切片内容：{c.get('summary', '')}\n"
        "请选出最适合做 B 站视频封面的一张：主播表情生动、画面清晰、构图完整、没有被遮挡或处在转场中。"
    )
    try:
        res = make_llm(rec.cfg, "cover").chat_json(
            "你是视频封面编辑。只输出 JSON。", prompt, schema, images=[sheet_path], temperature=0.2,
            keep_alive=0,  # 本地 Ollama 用完立刻释放显存，别和主 LLM 抢
        )
        i = min(max(int(res["best"]), 1), len(top)) - 1
        return i, f"VLM: {res.get('reason', '')}"
    except (LLMError, KeyError, ValueError) as e:
        return 0, f"VLM 失败，按清晰度选：{e}"


_BREAK_AFTER = set("，。！？、；：,.!?;:… ")


def split_lines(text: str, n: int) -> list[str]:
    """把文本均匀分成 n 行，断点优先落在标点后面。text 里有 "/" 时按 "/" 分（LLM 给的语义断行）。"""
    if "/" in text:
        return [p.strip() for p in text.split("/") if p.strip()]
    text = text.strip()
    if n <= 1 or len(text) <= 1:
        return [text]
    lines, rest = [], text
    for k in range(n, 1, -1):
        ideal = len(rest) / k
        best, best_cost = round(ideal), 1e9
        for i in range(1, len(rest)):
            cost = abs(i - ideal) - (1.5 if rest[i - 1] in _BREAK_AFTER else 0)
            if cost < best_cost:
                best, best_cost = i, cost
        lines.append(rest[:best])
        rest = rest[best:]
    lines.append(rest)
    return [l for l in lines if l]


LINE_H = 1.18  # 行高 = 字号 × 这个


# 用 "/" 自己分好的行：照分好的行缩字号，缩到原字号的 WRAP_FLOOR 还放不下（照搬的长原话、一行二十多个字），
# 就把太长的那几行拆开——拆了以后的字号要比一直缩下去的大 WRAP_GAIN 倍以上才拆，人分好的、只长一点的行照旧缩一点，不给拆散
WRAP_FLOOR = 0.75
WRAP_GAIN = 1.3


def _wrap_nospace(line: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str] | None:
    for k in range(2, 8):
        parts = split_lines(line, k)
        if all(font.getlength(p) <= max_w for p in parts):
            return parts
    return None


def _wrap_line(line: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str] | None:
    """一行太长时拆成几行：有空格（原话的标点换成的空格）先在空格处断，一段本身就太长的再均匀拆；拆不下返回 None。"""
    if font.getlength(line) <= max_w:
        return [line]
    words = [w for w in line.split(" ") if w]
    if len(words) <= 1:
        return _wrap_nospace(line, font, max_w)
    out, cur = [], ""
    for w in words:
        t = f"{cur} {w}" if cur else w
        if cur and font.getlength(t) > max_w:
            out.append(cur)
            cur = w
        else:
            cur = t
    out.append(cur)
    res: list[str] = []
    for x in out:
        r = [x] if font.getlength(x) <= max_w else _wrap_nospace(x, font, max_w)
        if r is None:
            return None
        res += r
    return res


def _layout(text: str, cfg: dict, max_w: int, max_lines: int, size: int, min_size: int, max_h: int | None = None,
            font: str | None = None):
    """找一个字号，使文本在 max_lines 行内放下（每行不超 max_w；给了 max_h 时几行加起来也不超过它）。
    用 "/" 自己分了行的按它分（行数不限，太多就缩字号；缩得太小时把太长的行拆开，见 WRAP_FLOOR）。font：用哪个字体（fonts.py 的编号，None = 默认的）。"""
    key = font
    if "/" in text:
        given = split_lines(text, 1)

        def fits(ls: list[str], f, s: int) -> bool:
            return all(f.getlength(x) <= max_w for x in ls) and (not max_h or len(ls) * int(s * LINE_H) <= max_h)

        s1 = size  # 照分好的行一直缩（原来的做法）
        while True:
            f1 = _font(cfg, s1, key)
            if fits(given, f1, s1) or s1 <= min_size:
                break
            s1 = int(s1 * 0.92)
        if fits(given, f1, s1) and s1 >= size * WRAP_FLOOR:
            return f1, given
        s2 = size
        while s2 > s1 * WRAP_GAIN:
            f2 = _font(cfg, s2, key)
            parts = [_wrap_line(x, f2, max_w) for x in given]
            if all(parts):
                lines = [y for p in parts for y in p]
                if fits(lines, f2, s2):
                    return f2, lines
            s2 = int(s2 * 0.92)
        return f1, given
    while True:
        font = _font(cfg, size, key)
        for n in range(1, max_lines + 1):
            lines = split_lines(text, n)
            if all(font.getlength(l) <= max_w for l in lines) and (not max_h or len(lines) * int(size * LINE_H) <= max_h):
                return font, lines
            if "/" in text:
                break
        if size <= min_size:
            return font, lines
        size = int(size * 0.92)


_warned: set[str] = set()


def _overlays(cfg: dict, canvas: Image.Image) -> None:
    """[cover] overlays：叠在画面上、封面字下面的图（速度线、表情贴纸这类，PNG 带透明），素材自己准备。
    每项 {file, x, y, w, opacity}：x / y 是图中心在封面上的位置（0～1，默认正中），w 是宽占封面宽的比例（默认 1 = 铺满宽），
    opacity 0～1。文件不在的提示一次、跳过。"""
    for im, x, y in _overlay_items(cfg, *canvas.size):
        canvas.paste(im, (x, y), im)


def _overlay_items(cfg: dict, W: int, H: int):
    """[cover] overlays 里能用的每一张：(RGBA 图, 左上角 x, y)。"""
    for o in cfg["cover"].get("overlays") or []:
        f = resolve_path(str(o.get("file") or ""))
        if not f.is_file():
            if str(f) not in _warned:
                _warned.add(str(f))
                print(f"  封面叠加图不存在，跳过：{f}")
            continue
        try:
            im = Image.open(f).convert("RGBA")
            w = max(1, int(W * float(o.get("w", 1.0))))
            im = im.resize((w, max(1, round(im.height * w / im.width))), Image.LANCZOS)
            a = min(max(float(o.get("opacity", 1.0)), 0.0), 1.0)
            if a < 1:
                im.putalpha(im.getchannel("A").point(lambda v: int(v * a)))
            x = round(W * float(o.get("x", 0.5)) - im.width / 2)
            y = round(H * float(o.get("y", 0.5)) - im.height / 2)
        except (OSError, ValueError) as e:
            print(f"  封面叠加图 {f.name} 用不了：{e}")
            continue
        yield im, x, y


# ---------- 封面样式 ----------
# 「大字」：原来的排法，黄白两色大字在下面；「摞原话」：几句原话一句一行摞在画面上方，白字 + 成员色粗描边 + 深色投影，
# 起标题时几种写法的封面字都要（title.COVER_FORMS：概括、关键原话、
# 原话复述 cover_quote、简短 cover_text，titles 的 covers），换样式只是重画封面，不调模型。
QUOTE = "quote"
LAYOUTS = {"": "大字", QUOTE: "摞原话"}
LAYOUT_TIPS = {"": "黄白两色大字放在下面（AI 写的封面字）", QUOTE: "几句原话一句一行摞在上面，白字 + 成员色描边，右下角贴成员表情（表情库里有的话）"}
SHADES = {"bottom": "下面压暗", "top": "上面压暗", "none": "不压暗"}
# 压暗的全局默认（[cover] shade，设置页「出片默认」）：SHADES 三种 + auto。
# 默认不压暗。每条在封面编辑器「压暗」里单独选，
# 选「全局」（cover.edit 里 shade 存 ""）就跟这里
GLOBAL_SHADES = {"none": "不压暗", "bottom": "下面压暗", "top": "上面压暗", "auto": "按封面样式（大字压下面、摞原话压上面）"}


def layout_of(rec: Recording, c: dict) -> str:
    """这条封面用哪种样式：候选里选过的（cover_layout）> 设置里的默认（[cover] layout）。
    兼容：有这一项之前用「详细预览」风格起过标题的（titles 有 cover_lines、没有 cover_quote）当成摞原话。"""
    v = c.get("cover_layout")
    if v in LAYOUTS:
        return v
    T = c.get("titles") or {}
    if T.get("cover_lines") and "cover_quote" not in T:
        return QUOTE
    d = rec.cfg["cover"].get("layout") or ""
    return d if d in LAYOUTS else ""


# 封面字默认用哪种写法。
# 大字样式默认「概括」；摞原话样式默认照旧用原话复述
TEXT_FORM_DEFAULT = "summary"


def text_form(cfg: dict) -> str:
    from .title import COVER_FORMS

    v = cfg.get("cover", {}).get("text_form") or TEXT_FORM_DEFAULT
    return v if v in COVER_FORMS else TEXT_FORM_DEFAULT


def default_form(rec: Recording, c: dict) -> str:
    """这条封面现在默认用哪种写法的字：摞原话用原话复述（retell），大字看 [cover] text_form。"""
    return "retell" if layout_of(rec, c) == QUOTE else text_form(rec.cfg)


def default_text(c: dict, layout: str, cfg: dict | None = None) -> str:
    """这种样式默认的封面字：摞原话用起标题时照搬的原话（唱歌等没挑行的用 AI 写的），
    大字用 [cover] text_form 那种写法的（cfg 不给、那种没起出来、老标题没分写法时用 AI 写的简短大字 cover_text）。"""
    T = c.get("titles") or {}
    if layout == QUOTE:
        q = T.get("cover_quote") if "cover_quote" in T else (T.get("cover_text") if T.get("cover_lines") else "")
        if q:
            return q
    elif cfg is not None and T.get("covers"):
        f = text_form(cfg)
        t = next((x.get("text") for x in T["covers"] if isinstance(x, dict) and x.get("form") == f), "")
        if t:
            return t
    return T.get("cover_text") or c.get("title", "")


def text_of(rec: Recording, c: dict) -> str:
    """封面上写什么：人在审核页面改过的（cover_text）> 这种样式默认的。
    cover_text 是空的 = 人把封面字删光了，封面上不带字；没有这一项才用默认的。"""
    v = c.get("cover_text")
    if isinstance(v, str):
        return clean_text(v)
    return default_text(c, layout_of(rec, c), rec.cfg)


def clean_text(text: str) -> str:
    """封面字去掉首尾空白；只剩分行的 "/" 也算删光了，返回 ""。"""
    text = text.strip()
    return text if text.replace("/", "").strip() else ""


def _who(rec: Recording, c: dict) -> tuple[str, str]:
    """封面上是谁、用谁的颜色：(成员, 颜色)。封面那几句是谁说的（title.quote_cover 记的），没记就用这条的字幕样式（单播 = 主播、团播 = 通用）。"""
    from .render import sub_style

    T = c.get("titles") or {}
    colors = rec.cfg["subtitle"]["colors"]
    # 封面上现在是哪一种照搬的原话（关键原话 / 原话复述，点选换上的），就用那几句里说得最多的人的颜色
    cur = text_of(rec, c)
    hit = next((x.get("who") for x in T.get("covers") or [] if isinstance(x, dict) and x.get("text") == cur
                and x.get("who") in colors), None)
    who = hit or (T.get("cover_who") if T.get("cover_who") in colors else sub_style(rec, c))
    return who, colors.get(who) or "#292929"


def look_of(rec: Recording, c: dict) -> dict | None:
    """摞原话的封面返回 {mode, who, color, sticker}，大字返回 None。who / color 见 _who；[cover] auto_sticker 关了不自动贴表情。"""
    if layout_of(rec, c) != QUOTE:
        return None
    who, color = _who(rec, c)
    sticker = sticker_for(rec.cfg, who, f"{rec.id}/{c.get('id', '')}") if rec.cfg["cover"].get("auto_sticker", True) else None
    return {"mode": QUOTE, "who": who, "color": color, "sticker": sticker}


def sticker_for(cfg: dict, who: str, key: str = "") -> Path | None:
    """表情库（[cover] stickers，见 stickers.py）里这位成员的 Q 版表情（PNG 带透明）：<目录>/<成员>/*.png 或 <目录>/<成员>*.png，
    团播（通用）找 A-SOUL 的。有几张时按 key 固定挑一张（同一条每次一样，不同的条换着用）；没有返回 None。"""
    d = stickers.root(cfg)
    if not d or not d.is_dir():
        return None
    name = "A-SOUL" if who in ("", "通用") else who
    files = sorted({*((d / name).glob("*.png") if (d / name).is_dir() else ()), *d.glob(f"{name}*.png")})
    if not files:
        return None
    return files[int(hashlib.md5(key.encode()).hexdigest(), 16) % len(files)]


def _luma(rgb: tuple[int, int, int]) -> float:
    def ch(v):
        v /= 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def deepen(color: str, contrast: float = 3.0) -> tuple[int, int, int]:
    """描边色：和白字的对比度不到 contrast 就按比例压暗（色相不变）。嘉然的 #E799B0 太浅，白字描上去糊成一片。"""
    h = color.lstrip("#")
    rgb = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) if len(h) == 6 else (41, 41, 41)
    k = 1.0
    while 1.05 / (_luma(tuple(int(v * k) for v in rgb)) + 0.05) < contrast and k > 0.05:
        k -= 0.03
    return tuple(int(v * k) for v in rgb)


def _hex(rgb) -> str:
    return "#%02X%02X%02X" % tuple(rgb[:3])


def _wrap(seg: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    """一句放不下就均匀拆成几行（断点优先落在空格、标点后面）。"""
    if font.getlength(seg) <= max_w:
        return [seg]
    for n in range(2, len(seg) + 1):
        lines = [x.strip() for x in split_lines(seg, n) if x.strip()]
        if all(font.getlength(x) <= max_w for x in lines):
            return lines
    return [seg]


def quote_layout(text: str, cfg: dict, max_w: int, max_h: int, size: int, min_size: int, font: str | None = None):
    """原话封面的字号和行：每句（"/" 分开）一行，放不下的拆开；几行加起来不超过 max_h，不够就缩字号。font 同 _layout。"""
    segs = [s.strip() for s in text.split("/") if s.strip()] or [""]
    key = font
    while True:
        font = _font(cfg, size, key)
        lines = [x for s in segs for x in _wrap(s, font, max_w)]
        if len(lines) * int(size * LINE_H) <= max_h or size <= min_size:
            return font, lines
        size = max(min_size, int(size * 0.92))


# ---------- 封面字的字体、字号、配色 ----------
# 每条候选的 cover_typo = {font: 字体编号（fonts.py）, scale: 字号倍数, palette: 配色}，没有的项 = 默认（默认字体、1 倍、这种封面样式原来的配色）。
# 自动排的封面（大字 / 摞原话）按它排：换了字体照样按字宽排行、缩字号；字号倍数乘在起始字号上，还是要放得下（字多的放大不了多少）。
# 编辑器改过的封面：审核页面那排只改「封面字」那一层（字体、按倍数缩放、套配色），别的层不动；编辑器里每一层都能单独选字体、套配色。
# 配色 PALETTES：fills 字色（几行轮着用）、stroke 描边色、sw 描边粗细、shadow 投影 {off 错开, color, grow 投影比描边粗多少}；
# 粗细写 [k, 最少] = max(最少, 字号 // k)，"sw" = 和描边一样，grow 不写 = 投影不加粗（0）；颜色写 "m" = 这条的成员色（按 deepen 压暗，白字描边看得清）、
# "m0" = 成员原色、"mshade" = 成员色的深色投影。页面（review/coverstyle.js 的 CoverStyle.style）按同样的规则算，这份配色表由接口给页面，改了这里两边都跟着变。
PALETTES = {
    "yw": {"name": "黄白", "tip": "黄白两色一行一换，黑边（原来大字封面的）",
           "fills": ["#FFE14D", "#FFFFFF"], "stroke": "#000000", "sw": [12, 4], "shadow": {"off": "sw", "color": "#000000"}},
    "wm": {"name": "白字成员色边", "tip": "白字 + 成员色粗描边 + 同色系深色投影（原来摞原话封面的）",
           "fills": ["#FFFFFF"], "stroke": "m", "sw": [9, 4], "shadow": {"off": [18, 3], "color": "mshade", "grow": 2}},
    "w": {"name": "白字黑边", "fills": ["#FFFFFF"], "stroke": "#000000", "sw": [12, 4], "shadow": {"off": "sw", "color": "#000000"}},
    "y": {"name": "黄字黑边", "fills": ["#FFE14D"], "stroke": "#000000", "sw": [12, 4], "shadow": {"off": "sw", "color": "#000000"}},
    "mw": {"name": "成员色字白边", "fills": ["m0"], "stroke": "#FFFFFF", "sw": [12, 4], "shadow": {"off": [18, 3], "color": "mshade", "grow": 2}},
    "rw": {"name": "红字白边", "fills": ["#FF3B3B"], "stroke": "#FFFFFF", "sw": [12, 4], "shadow": {"off": [18, 3], "color": "#5C0A0A", "grow": 2}},
    "pw": {"name": "粉字白边", "fills": ["#FF6FA8"], "stroke": "#FFFFFF", "sw": [12, 4], "shadow": {"off": [18, 3], "color": "#6B1E3D", "grow": 2}},
    "bw": {"name": "蓝字白边", "fills": ["#3D8BFF"], "stroke": "#FFFFFF", "sw": [12, 4], "shadow": {"off": [18, 3], "color": "#0B2A5C", "grow": 2}},
    "kw": {"name": "黑字白边", "fills": ["#1A1A1A"], "stroke": "#FFFFFF", "sw": [10, 4], "shadow": {"off": [18, 3], "color": "#000000", "grow": 2}},
    "zy": {"name": "综艺", "tip": "黄字、细黑边，外面再一圈白边（综艺花字那种）",
           "fills": ["#FFE14D"], "stroke": "#000000", "sw": [14, 3], "shadow": {"off": 0, "color": "#FFFFFF", "grow": [12, 4]}},
}
LAYOUT_PALETTE = {"": "yw", "quote": "wm"}  # 每种封面样式原来的配色（QUOTE 在下面定义，这里直接写 "quote"）
SCALES = (0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.35, 1.5, 1.7, 2.0)  # 审核页面字号「−」「+」一档一档走
SCALE_RANGE = (0.5, 2.5)
TYPO_KEYS = ("font", "scale", "palette")


def _amount(spec, size: int, sw: int = 0) -> int:
    if spec == "sw":
        return sw
    if isinstance(spec, (list, tuple)):
        return max(int(spec[1]), int(size) // int(spec[0]))
    return int(spec or 0)


def palette_style(key: str, size: int, member: str | None = None) -> dict:
    """配色 key 在字号 size 时的 {fills, stroke, sw, shadow}（图层那几项）；member 是这条的成员色（"m" 那几种颜色用）。"""
    p = PALETTES.get(key) or PALETTES["yw"]
    m = member if isinstance(member, str) and re.match(r"^#[0-9A-Fa-f]{6}$", member) else "#292929"
    edge = deepen(m)
    sub = {"m": _hex(edge), "m0": m.upper(), "mshade": _hex(tuple(int(v * 0.35) for v in edge))}
    sw = _amount(p["sw"], size)
    sh, shadow = p.get("shadow"), None
    if sh:
        off = _amount(sh.get("off"), size, sw)
        shadow = {"dx": off, "dy": off, "color": sub.get(sh["color"], sh["color"]),
                  "sw": sw + _amount(sh["grow"], size) if sh.get("grow") is not None else 0}
    return {"fills": [sub.get(x, x) for x in p["fills"]], "stroke": sub.get(p["stroke"], p["stroke"]), "sw": sw, "shadow": shadow}


def _clamp_scale(v) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 1.0
    return min(max(v, SCALE_RANGE[0]), SCALE_RANGE[1]) if math.isfinite(v) else 1.0


def typo_of(rec: Recording, c: dict) -> dict:
    """这条封面字的字体、字号、配色：{font, scale, palette, member}（候选的 cover_typo，没有的项是默认；member 是配色要的成员色）。"""
    t = c.get("cover_typo") or {}
    return {"font": str(t.get("font") or ""), "scale": _clamp_scale(t.get("scale", 1.0)),
            "palette": t.get("palette") if t.get("palette") in PALETTES else "", "member": _who(rec, c)[1]}


def _resize_text(L: dict, k: float, H: int) -> None:
    """文字层按倍数 k 缩放（描边、投影跟着）：左右按对齐那一边不动；在画面下半部分的按底边不动（大字在底下，放大了不出画面），上半部分按顶边不动。"""
    n = max(1, len(L.get("lines") or []))
    lh = float(L.get("lh") or LINE_H)
    old_h = int(L["size"] * lh) * n
    L["size"] = max(8, min(int(H), round(L["size"] * k)))
    L["sw"] = max(0, round((L.get("sw") or 0) * k))
    if L.get("shadow"):
        sh = L["shadow"]
        L["shadow"] = {**sh, "dx": round(sh.get("dx", 0) * k), "dy": round(sh.get("dy", 0) * k), "sw": max(0, round((sh.get("sw") or 0) * k))}
    if L["y"] + old_h / 2 > H / 2:
        L["y"] = L["y"] + old_h - int(L["size"] * lh) * n


def _typo_main(layers: list[dict], old: dict, new: dict, changes: dict, layout: str, H: int) -> tuple[list[dict], bool]:
    """编辑器改过的封面：只改「封面字」那一层（这次给了字体就换字体、字号倍数变了按倍数缩放、给了配色就套上），返回 (新的图层, 有没有那一层)。
    配色、字体按「这次点了什么」改（不看和原来一不一样：编辑器里自己调过颜色的，点一下默认配色也要套回去）。"""
    out, hit = [], False
    for L in layers:
        if L.get("role") == "main" and L.get("type") == "text":
            hit = True
            L = copy.deepcopy(L)
            if "font" in changes:
                if new["font"]:
                    L["font"] = new["font"]
                else:
                    L.pop("font", None)
            if new["scale"] != old["scale"]:
                _resize_text(L, new["scale"] / old["scale"], H)
            if "palette" in changes:
                L.update(palette_style(new["palette"] or LAYOUT_PALETTE.get(layout, "yw"), int(L["size"]), new["member"]))
        out.append(L)
    return out, hit


def _colors(st: dict) -> tuple:
    return tuple(st.get("fills") or ()), st.get("stroke"), (st.get("shadow") or {}).get("color")


def palette_of(L: dict, member: str | None) -> str:
    """这一层字是哪种配色（字色、描边色、投影色对得上就算；粗细不比，放大缩小过也认得出），对不上（编辑器里自己调过颜色）返回 ""。"""
    have = _colors(L)
    return next((k for k in PALETTES if _colors(palette_style(k, int(L.get("size") or 0), member)) == have), "")


def _main_layer(c: dict) -> dict | None:
    edit = (c.get("cover") or {}).get("edit")
    return next((L for L in (edit or {}).get("layers") or [] if L.get("role") == "main" and L.get("type") == "text"), None)


def _main_size(rec: Recording, c: dict, typo: dict) -> int | None:
    """封面字那一层现在多大（自动排的按 typo 排一次；编辑器改过的看存下的那层）。"""
    cv = c.get("cover") or {}
    edit = cv.get("edit")
    if edit:
        L = next((x for x in edit["layers"] if x.get("role") == "main" and x.get("type") == "text"), None)
        return int(L["size"]) if L else None
    try:
        _, _, _, portrait, b = _frame(rec, c)
    except ValueError:
        return None
    L = next((x for x in auto_layers(rec.cfg, cv.get("text") or text_of(rec, c), look_of(rec, c), portrait, typo)
              if x.get("role") == "main"), None)
    return int(L["size"]) if L else None


def set_typo(rec: Recording, c: dict, changes: dict) -> dict:
    """改这条封面字的字体 / 字号倍数 / 配色（changes 里给了哪项改哪项，None 或 "" = 恢复默认）：存进候选的 cover_typo，
    有封面就只重画封面（不调模型、不重新出片；编辑器改过的只改「封面字」那一层）。c 原地改，返回 {note}（字号没变大之类的提示）。"""
    old = typo_of(rec, c)
    t = {k: v for k, v in (c.get("cover_typo") or {}).items() if k in TYPO_KEYS}
    for k, v in changes.items():
        if k not in TYPO_KEYS:
            continue
        if v is None or v == "":
            t.pop(k, None)
        elif k == "font":
            if not isinstance(v, str) or len(v) > 300 or not fonts.resolve(rec.cfg, v):
                raise ValueError("这台电脑上没有这个字体了：刷新一下字体列表再选")
            t["font"] = v
        elif k == "scale":
            try:
                s = round(float(v), 2)
            except (TypeError, ValueError):
                raise ValueError("字号倍数要是数字") from None
            if not SCALE_RANGE[0] <= s <= SCALE_RANGE[1]:
                raise ValueError(f"字号倍数要在 {SCALE_RANGE[0]:g}～{SCALE_RANGE[1]:g} 之间")
            if s == 1.0:
                t.pop("scale", None)
            else:
                t["scale"] = s
        elif k == "palette":
            if v not in PALETTES:
                raise ValueError(f"配色只有：{'、'.join(p['name'] for p in PALETTES.values())}")
            t["palette"] = v
    if t:
        c["cover_typo"] = t
    else:
        c.pop("cover_typo", None)
    new = typo_of(rec, c)
    cv = c.get("cover")
    note = ""
    if not cv or not cv.get("file"):
        return {"note": note}
    before = _main_size(rec, c, old) if new["scale"] > old["scale"] else None
    if cv.get("edit"):
        layers, hit = _typo_main(cv["edit"]["layers"], old, new, changes, layout_of(rec, c), rec.cfg["cover"]["height"])
        if not hit:
            note = "这张封面在编辑器里改过、没有「封面字」那一层：字体、字号、配色到「编辑封面」里给那层字改"
        cv["edit"] = {**cv["edit"], "layers": layers}
    repick(rec, c)
    after = _main_size(rec, c, new) if before is not None else None
    if before and after is not None and after <= before * 1.04:  # 缩字号是一档档试的，放不下时前后差一两个像素
        note = "字比较多，已经是放得下的最大字号了（少几个字、或者用 / 多分一行能再大）"
    return {"note": note}


def typo_view(rec: Recording, c: dict) -> dict:
    """审核页面封面下面「字体 / 字号 / 配色」那排要的：现在的设置、各配色、这种封面样式默认的配色、字号一档档的倍数；
    shown_font / font_name：封面上现在用的字体（编辑器改过的看「封面字」那层），palette_on：现在是哪种配色（编辑器里自己调过颜色的是 ""）。"""
    t = typo_of(rec, c)
    edit = (c.get("cover") or {}).get("edit")
    main = _main_layer(c)
    lp = LAYOUT_PALETTE.get(layout_of(rec, c), "yw")
    shown = (main.get("font") or "") if main else t["font"]
    return {**t, "shown_font": shown, "font_name": fonts.name_of(rec.cfg, shown) or ("（这台电脑上没有了）" if shown else ""),
            "font_ok": not shown or fonts.resolve(rec.cfg, shown) is not None,
            "palette_on": palette_of(main, t["member"]) if main else (t["palette"] or lp),
            "layout_palette": lp, "edited": bool(edit), "has_main": main is not None or not edit,
            "palettes": [{"key": k, **p} for k, p in PALETTES.items()], "scales": list(SCALES)}


# ---------- 图层：自动排版和编辑器画的是同一套 ----------
# 封面 = 背景（候选画面铺满裁切 + 压暗 + [cover] overlays）+ 一层层往上画的图层：
#   文字 {type: "text", lines, x, y, size, lh, align: left/center/right, fills: [颜色…]（几行轮着用）, stroke, sw, shadow: {dx, dy, color, sw} | null}
#        x 是 align 那一边（居中时是中线）、y 是第一行的顶（Pillow 默认的 "la"）
#        rot：绕字的外框中心顺时针转几度，没有 = 不转（不转的和原来逐像素一样）
#   图片 {type: "image", src: "lib:组/文件名", x, y, w, h（左上角和大小）, rot（顺时针度数）, opacity, flip}
#   特效 {type: "fx", kind: 集中线 / 速度线 / 放射光 / 暗角, …参数}
#   都可以有 role（main = 封面字、sticker = 自动贴的表情；人加的没有）、hidden。
# 背景也能调（cover.edit 的 bgt 大小位置旋转、bgfx 背景滤镜，见 coverfx.py），不算图层。
# 编辑器（review/cover_edit.html）在浏览器里按同样的规则画、存下来的图层在候选的 cover.edit 里，出片 / 换画面时照着它画。

def default_shade(layout: str, portrait: bool) -> str:
    """原来的压暗（全局选 auto 时用）：竖屏素材背景已经模糊压暗了，不再加；横屏大字压下面、摞原话压上面。"""
    return "none" if portrait else "top" if layout == QUOTE else "bottom"


def global_shade(cfg: dict) -> str:
    """[cover] shade：全局默认的压暗（GLOBAL_SHADES 的键），写错了当不压暗。"""
    v = str(cfg["cover"].get("shade") or "none")
    return v if v in GLOBAL_SHADES else "none"


def shade_for(cfg: dict, shade: str | None, layout: str, portrait: bool, own_bg: bool) -> str:
    """真正用哪种压暗：这条单独选过的（SHADES 里的）> 全局（global_shade；auto = 原来那套，自己的图不压）。"""
    if shade in SHADES:
        return shade
    g = global_shade(cfg)
    if g == "auto":
        return "none" if own_bg else default_shade(layout, portrait)
    return g


def norm_edit(edit: dict | None, portrait: bool, own_bg: bool) -> dict | None:
    """等于当时默认的（自己的图 = 不压暗，画面 = default_shade）当成没选过 = 跟全局（shade ""），别的当成特意选的。"""
    if not edit or edit.get("sv"):
        return edit
    s = edit.get("shade")
    old = "none" if own_bg else default_shade(edit.get("layout") or "", portrait)
    return {**edit, "shade": "" if s == old or s not in SHADES else s, "sv": 2}


def _fill(im: Image.Image, W: int, H: int) -> Image.Image:
    """铺满裁切：等比放大到盖住 W×H，裁掉两边（上下）多出来的。"""
    scale = max(W / im.width, H / im.height)
    bg = im.resize((math.ceil(im.width * scale), math.ceil(im.height * scale)), Image.LANCZOS)
    bx, by = (bg.width - W) // 2, (bg.height - H) // 2
    return bg.crop((bx, by, bx + W, by + H))


def _blurred(canvas: Image.Image) -> Image.Image:
    return Image.blend(canvas.filter(ImageFilter.GaussianBlur(28)), Image.new("RGB", canvas.size, "black"), 0.35)


def background(cfg: dict, im: Image.Image, shade: str, fit: str | None = None,
               bgt: dict | None = None, bgfx: dict | None = None) -> Image.Image:
    """背景：候选画面铺满裁切成封面大小，竖屏素材背景模糊压暗、人放右边；fit 给了 = 自己传的图（见「自己的背景图」），
    fill 铺满裁切、contain 整张放进去（空的地方用这张图模糊垫底），不做竖屏那套。
    bgt 给了 = 编辑器里调过背景的大小、位置、旋转（coverfx.place，垫底照样是这张图的模糊版），不管 fit 和竖屏那套；
    bgfx = 背景滤镜（coverfx.apply_bgfx，只改画面这一层）。再按 shade 压暗，叠上 [cover] overlays。"""
    canvas = base_layer(cfg, im, fit, bgt, bgfx)
    mask = _shade_mask(*canvas.size, shade)
    if mask:
        canvas = Image.composite(Image.new("RGB", canvas.size, "black"), canvas, mask)
    _overlays(cfg, canvas)
    return canvas


def base_layer(cfg: dict, im: Image.Image, fit: str | None = None, bgt: dict | None = None, bgfx: dict | None = None) -> Image.Image:
    """背景里压暗以前的那一层：画面（铺好的）+ 背景滤镜。"""
    W, H = cfg["cover"]["width"], cfg["cover"]["height"]
    im = im.convert("RGB")
    canvas = _fill(im, W, H)
    if bgt:
        canvas = coverfx.place(_blurred(canvas), im, bgt)
    elif fit == "contain":
        k = min(W / im.width, H / im.height)
        fg = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
        if fg.size != (W, H):
            canvas = _blurred(canvas)
            canvas.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
        else:
            canvas = fg
    elif fit is None and im.height > im.width:
        canvas = _blurred(canvas)
        fg = im.resize((int(im.width * H / im.height), H), Image.LANCZOS)
        canvas.paste(fg, (int(W * 0.70 - fg.width / 2), 0))
    return coverfx.apply_bgfx(canvas, bgfx)


def _shade_mask(W: int, H: int, shade: str) -> Image.Image | None:
    """压暗用的渐变（L，越大越黑）；不压暗返回 None。"""
    if shade not in ("bottom", "top"):
        return None
    grad = Image.new("L", (1, H))
    for y in range(H):
        if shade == "bottom":  # 底部渐变压暗，保证大字可读
            grad.putpixel((0, y), int(200 * max(0, (y - H * 0.45) / (H * 0.55)) ** 1.4))
        else:  # 字在上面：上半部分轻轻压暗一点（描边够粗，不用压太多）
            grad.putpixel((0, y), int(110 * max(0.0, 1 - y / (H * 0.8)) ** 1.2))
    return grad.resize((W, H))


def top_layer(cfg: dict, shade: str) -> Image.Image:
    """背景里压在画面上面的那一层（透明 PNG 给编辑器）：压暗的黑色渐变 + [cover] overlays。编辑器自己画画面（能拖动、缩放），
    再盖上这一张，和 background 画出来的一样。"""
    W, H = cfg["cover"]["width"], cfg["cover"]["height"]
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    mask = _shade_mask(W, H, shade)
    if mask:
        out.putalpha(mask)
    for im, x, y in _overlay_items(cfg, W, H):
        lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        lay.paste(im, (x, y))
        out = Image.alpha_composite(out, lay)
    return out


def auto_layers(cfg: dict, text: str, look: dict | None, portrait: bool, typo: dict | None = None) -> list[dict]:
    """自动排版：大字（look 是 None）或摞原话，排成图层。typo：这条封面字的字体 / 字号倍数 / 配色（typo_of），不给 = 默认的，"""
    W, H = cfg["cover"]["width"], cfg["cover"]["height"]
    t = typo or {}
    if look and look.get("mode") == QUOTE:
        return _quote_layers(cfg, W, H, text, look, portrait, t)
    key, scale = t.get("font") or None, float(t.get("scale") or 1.0)
    text_box = (int(W * 0.05), int(W * 0.48)) if portrait else (int(W * 0.05), int(W * 0.95))  # 竖屏：左侧文字区
    # 横屏最多 3 行，
    # 几行加起来不超过画面高的 85%（从底边 93% 往上排）
    min_size = int(H * 0.06)
    font, lines = _layout(text, cfg, text_box[1] - text_box[0], max_lines=4 if portrait else 3,
                          size=max(min_size, int(H * (0.15 if portrait else 0.14) * scale)), min_size=min_size, max_h=int(H * 0.85), font=key)
    size = font.size
    total_h = int(size * LINE_H) * len(lines)
    # 左上角不贴成员名字
    L = {"type": "text", "role": "main", "lines": lines, "x": text_box[0] if portrait else W / 2,
         "y": (H - total_h) // 2 if portrait else int(H * 0.93) - total_h, "size": size, "lh": LINE_H,
         "align": "left" if portrait else "center", **palette_style(t.get("palette") or "yw", size, t.get("member"))}
    if key:
        L["font"] = key
    g = line_groups(text, lines)
    if g:
        L["groups"] = g
    return [L]


def line_groups(text: str, lines: list[str]) -> list[int] | None:
    """「/」分好的句子被拆成了几行（_layout 拆长句）时，每行是第几句：画的时候同一句用同一种字色（黄白隔行换色按句轮，
    不按拆出来的行轮，不然一句话半截黄半截白）。没拆、对不上返回 None。"""
    if "/" not in text:
        return None
    given = [x.replace(" ", "") for x in split_lines(text, 1)]
    if len(lines) <= len(given):
        return None
    out, j, acc = [], 0, ""
    for x in lines:
        if j >= len(given):
            return None
        out.append(j)
        acc += x.replace(" ", "")
        if acc == given[j]:
            j, acc = j + 1, ""
        elif not given[j].startswith(acc):
            return None
    return out if j == len(given) else None


def _quote_layers(cfg: dict, W: int, H: int, text: str, look: dict, portrait: bool, t: dict | None = None) -> list[dict]:
    t = t or {}
    key, scale = t.get("font") or None, float(t.get("scale") or 1.0)
    out, sw_ = [], None
    if look.get("sticker"):
        try:
            with Image.open(look["sticker"]) as im:
                k = min(H * 0.46 / im.height, W * 0.30 / im.width)
                w, h = max(1, int(im.width * k)), max(1, int(im.height * k))
            out.append({"type": "image", "role": "sticker", "src": stickers.src_of(cfg, look["sticker"]),
                        "x": W - w - int(W * 0.02), "y": H - h, "w": w, "h": h, "rot": 0, "opacity": 1, "flip": False})
            sw_ = w
        except (OSError, ValueError) as e:
            print(f"  封面表情 {Path(look['sticker']).name} 用不了：{e}")
    left = int(W * 0.05) if portrait else int(W * 0.04)
    if portrait:
        max_w, align = int(W * 0.43), "left"
    elif sw_:
        max_w, align = int(W * 0.92 - sw_ * 0.55), "left"
    else:
        max_w, align = int(W * 0.92), "center"
    min_size = int(H * 0.045)
    font, lines = quote_layout(text, cfg, max_w, max_h=int(H * 0.88), size=max(min_size, int(H * 0.12 * scale)), min_size=min_size, font=key)
    size = font.size
    line_h = int(size * LINE_H)
    L = {"type": "text", "role": "main", "lines": lines, "x": left if align == "left" else W / 2,
         "y": (H - line_h * len(lines)) // 2 if portrait else int(H * 0.05), "size": size, "lh": LINE_H,
         "align": align, **palette_style(t.get("palette") or "wm", size, look.get("color") or "#292929")}
    if key:
        L["font"] = key
    out.append(L)
    return out


def _draw_text(draw: ImageDraw.ImageDraw, cfg: dict, L: dict) -> None:
    size = int(L["size"])
    font = _font(cfg, size, L.get("font"))
    line_h = int(size * float(L.get("lh") or LINE_H))
    fills = L.get("fills") or ["#FFFFFF"]
    sw, stroke, sh = int(L.get("sw") or 0), L.get("stroke") or "#000000", L.get("shadow")
    groups = L.get("groups") if isinstance(L.get("groups"), list) and len(L["groups"]) == len(L.get("lines") or []) else None
    for i, line in enumerate(L.get("lines") or []):
        w = font.getlength(line)
        x = L["x"] - w / 2 if L.get("align") == "center" else L["x"] - w if L.get("align") == "right" else L["x"]
        y = L["y"] + i * line_h
        if sh:
            draw.text((x + sh.get("dx", 0), y + sh.get("dy", 0)), line, font=font, fill=sh["color"],
                      stroke_width=int(sh.get("sw") or 0), stroke_fill=sh["color"])
        draw.text((x, y), line, font=font, fill=fills[(groups[i] if groups else i) % len(fills)], stroke_width=sw, stroke_fill=stroke)


def text_box(cfg: dict, L: dict) -> tuple[float, float, float, float]:
    """一层字的外框（不算描边）：(左, 上, 宽, 高)。宽是最长那行，高 = (行数 − 1) × 行高 + 字体的上下高度（和编辑器的 textBox 一样）。"""
    size = int(L["size"])
    font = _font(cfg, size, L.get("font"))
    lines = L.get("lines") or [""]
    w = max([font.getlength(x) for x in lines] + [1.0])
    asc, desc = font.getmetrics()
    h = (len(lines) - 1) * int(size * float(L.get("lh") or LINE_H)) + asc + desc
    x0 = L["x"] - w / 2 if L.get("align") == "center" else L["x"] - w if L.get("align") == "right" else L["x"]
    return x0, L["y"], w, h


def _draw_text_rot(canvas: Image.Image, cfg: dict, L: dict) -> None:
    """转过的字：先画在一张透明的小图上（外框 + 描边、投影留的边），绕外框中心转，再贴上去。"""
    x0, y0, w, h = text_box(cfg, L)
    sh = L.get("shadow") or {}
    pad = int(L.get("sw") or 0) + int(abs(sh.get("dx", 0)) + abs(sh.get("dy", 0)) + int(sh.get("sw") or 0)) + int(L["size"]) // 2 + 4
    layer = Image.new("RGBA", (math.ceil(w) + 2 * pad, math.ceil(h) + 2 * pad), (0, 0, 0, 0))
    _draw_text(ImageDraw.Draw(layer), cfg, {**L, "x": L["x"] - x0 + pad, "y": pad})
    cx, cy = x0 + layer.width / 2 - pad, y0 + layer.height / 2 - pad  # 小图的中心 = 外框中心（宽高取整多出来的零头不到一个像素）
    r = layer.rotate(-float(L["rot"]), resample=Image.BICUBIC, expand=True)
    canvas.paste(r, (round(cx - r.width / 2), round(cy - r.height / 2)), r)


def _draw_image(canvas: Image.Image, cfg: dict, L: dict) -> None:
    f = stickers.path_of(cfg, L.get("src"))
    if not f:
        print(f"  封面上的图不在表情库里了，跳过：{L.get('src')}")
        return
    try:
        with Image.open(f) as src:
            src.seek(0)
            im = src.convert("RGBA")
    except (OSError, ValueError) as e:
        print(f"  封面上的图 {f.name} 用不了：{e}")
        return
    w, h = max(1, round(L["w"])), max(1, round(L["h"]))
    im = im.resize((w, h), Image.LANCZOS)
    if L.get("flip"):
        im = ImageOps.mirror(im)
    a = min(max(float(L.get("opacity", 1)), 0.0), 1.0)
    if a < 1:
        im.putalpha(im.getchannel("A").point(lambda v: int(v * a)))
    x, y, rot = L["x"], L["y"], float(L.get("rot") or 0) % 360
    if rot:  # 绕中心转，转完的图比原来大，左上角跟着挪
        cx, cy = x + w / 2, y + h / 2
        im = im.rotate(-rot, resample=Image.BICUBIC, expand=True)
        x, y = cx - im.width / 2, cy - im.height / 2
    canvas.paste(im, (round(x), round(y)), im)


def draw_layers(cfg: dict, canvas: Image.Image, layers: list[dict]) -> None:
    draw = ImageDraw.Draw(canvas)
    for L in layers:
        if L.get("hidden"):
            continue
        if L.get("type") == "text" and float(L.get("rot") or 0) % 360:
            _draw_text_rot(canvas, cfg, L)
            draw = ImageDraw.Draw(canvas)
        elif L.get("type") == "text":
            _draw_text(draw, cfg, L)
        elif L.get("type") == "image":
            _draw_image(canvas, cfg, L)
            draw = ImageDraw.Draw(canvas)
        elif L.get("type") == "fx" and L.get("kind") in coverfx.FX_KINDS:
            try:
                coverfx.draw_fx(canvas, coverfx.clean_fx(L, 1))
            except ValueError as e:
                print(f"  封面特效画不了，跳过：{e}")
            draw = ImageDraw.Draw(canvas)


def compose(rec: Recording, frame: Path, text: str, out: Path, look: dict | None = None, edit: dict | None = None,
            fit: str | None = None, typo: dict | None = None) -> None:
    """叠字出封面。look：look_of 的结果（摞原话），None = 大字；edit：封面编辑器存下的（cover.edit），有就照它画；
    fit 给了 = frame 是自己传的背景图（按横屏排）；压暗看 shade_for（编辑器里这条选过的 > 全局 [cover] shade）；
    typo：封面字的字体 / 字号 / 配色（typo_of，自动排的时候用）。"""
    cfg = rec.cfg
    im = Image.open(frame).convert("RGB")
    portrait = fit is None and im.height > im.width
    mode = (look or {}).get("mode") or ""
    edit = norm_edit(edit, portrait, bool(fit))
    canvas = background(cfg, im, shade_for(cfg, (edit or {}).get("shade"), mode, portrait, bool(fit)), fit,
                        (edit or {}).get("bgt"), (edit or {}).get("bgfx"))
    draw_layers(cfg, canvas, edit["layers"] if edit else auto_layers(cfg, text, look, portrait, typo))
    canvas.save(out, quality=92)


# ---------- 封面编辑器存的东西（cover.edit = {layers, shade（"" = 跟全局）, sv, layout, at}） ----------
MAX_LAYERS = 80
_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _num(v, lo: float, hi: float, what: str) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what}要是数字") from None
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"{what}要在 {lo:g}～{hi:g} 之间")
    return v


def _color(v, what: str) -> str:
    if not isinstance(v, str) or not _COLOR.match(v):
        raise ValueError(f"{what}要写成 #RRGGBB")
    return v.upper()


def clean_layers(cfg: dict, layers) -> list[dict]:
    """检查、整理编辑器发来的图层（只留认识的字段）；不合格抛 ValueError（说明哪一层哪里不对）。图片只认表情库和内置表情包里的。"""
    W, H = cfg["cover"]["width"], cfg["cover"]["height"]
    if not isinstance(layers, list) or len(layers) > MAX_LAYERS:
        raise ValueError(f"图层要是一个列表，最多 {MAX_LAYERS} 层")
    out = []
    for i, L in enumerate(layers, 1):
        if not isinstance(L, dict):
            raise ValueError(f"第 {i} 层格式不对")
        base = {"role": L.get("role") if L.get("role") in ("main", "sticker") else ""}
        if L.get("hidden"):
            base["hidden"] = True
        if L.get("type") == "text":
            lines = L.get("lines")
            if not isinstance(lines, list) or len(lines) > 30 or not all(isinstance(x, str) for x in lines):
                raise ValueError(f"第 {i} 层（文字）的字要是最多 30 行的列表")
            lines = [re.sub(r"[\r\n\t]+", " ", x)[:120] for x in lines]
            size = int(_num(L.get("size"), 8, H, f"第 {i} 层的字号"))
            sh = L.get("shadow")
            shadow = None
            if sh:
                if not isinstance(sh, dict):
                    raise ValueError(f"第 {i} 层的投影格式不对")
                shadow = {"dx": _num(sh.get("dx", 0), -300, 300, "投影的位置"), "dy": _num(sh.get("dy", 0), -300, 300, "投影的位置"),
                          "color": _color(sh.get("color"), "投影颜色"), "sw": int(_num(sh.get("sw", 0), 0, 300, "投影的粗细"))}
            fills = L.get("fills") or ["#FFFFFF"]
            if not isinstance(fills, list) or not 1 <= len(fills) <= 4:
                raise ValueError(f"第 {i} 层的字色要 1～4 个")
            fk = L.get("font") or ""
            if fk and (not isinstance(fk, str) or len(fk) > 300 or not fonts.resolve(cfg, fk)):
                raise ValueError(f"第 {i} 层用的字体这台电脑上没有（{str(fk)[:80]}）：换一个字体再保存")
            out.append({"type": "text", **base, "lines": lines, "x": _num(L.get("x"), -W, 2 * W, "位置"), "y": _num(L.get("y"), -H, 2 * H, "位置"),
                        "size": size, "lh": _num(L.get("lh", LINE_H), 0.5, 4, "行距"),
                        "align": L.get("align") if L.get("align") in ("left", "center", "right") else "left",
                        "fills": [_color(x, "字色") for x in fills], "stroke": _color(L.get("stroke") or "#000000", "描边颜色"),
                        "sw": int(_num(L.get("sw", 0), 0, 300, "描边粗细")), "shadow": shadow, **({"font": fk} if fk else {})})
            rot = round(_num(L.get("rot", 0) or 0, -3600, 3600, f"第 {i} 层的旋转"), 1)
            if rot % 360:  # 不转的不写这一项
                out[-1]["rot"] = rot
            g = L.get("groups")  # 拆开的长句每行是第几句（line_groups）；行数对不上（编辑器里改过字）就不要了
            if isinstance(g, list) and len(g) == len(lines) and all(isinstance(x, int) and 0 <= x < len(lines) for x in g):
                out[-1]["groups"] = g
        elif L.get("type") == "image":
            src = str(L.get("src") or "")
            if not stickers.path_of(cfg, src, allow_file=False):
                if not (src.startswith("file:") and L.get("role") == "sticker" and stickers.path_of(cfg, src)):
                    raise ValueError(f"第 {i} 层的图不在表情库里（先在「表情库」里导入）")
            out.append({"type": "image", **base, "src": src, "x": _num(L.get("x"), -4 * W, 4 * W, "位置"), "y": _num(L.get("y"), -4 * H, 4 * H, "位置"),
                        "w": _num(L.get("w"), 1, 4 * W, "宽"), "h": _num(L.get("h"), 1, 4 * H, "高"),
                        "rot": _num(L.get("rot", 0), -3600, 3600, "旋转"), "opacity": _num(L.get("opacity", 1), 0, 1, "不透明度"),
                        "flip": bool(L.get("flip"))})
        elif L.get("type") == "fx":
            out.append({**coverfx.clean_fx(L, i), **base, "role": ""})
        else:
            raise ValueError(f"第 {i} 层不认识（只有文字、图片和特效）")
    return out


def main_text(layers: list[dict]) -> str | None:
    """编辑过的封面上「封面字」那一层的字（"/" 连起来），没有这一层返回 None。"""
    for L in layers:
        if L.get("role") == "main" and L.get("type") == "text":
            return "/".join(x.strip() for x in L.get("lines") or [] if x.strip())
    return None


def retext(edit: dict, text: str) -> dict:
    """审核页面改了封面字、封面编辑过：把「封面字」那一层的字换掉（位置、字号、颜色不动；"/" 分行），别的层不动。"""
    if main_text(edit["layers"]) == "/".join(x.strip() for x in text.split("/") if x.strip()):
        return edit
    layers = [{**{k: v for k, v in L.items() if k != "groups"}, "lines": [x.strip() for x in text.split("/") if x.strip()]}
              if L.get("role") == "main" and L.get("type") == "text" else L for L in edit["layers"]]
    return {**edit, "layers": layers}


def _refill(rec: Recording, c: dict, edit: dict, text: str, frame: Path, custom: bool) -> dict:
    """封面字删光以后又写了字，但编辑过的封面里「封面字」那一层已经没了（空着的时候在编辑器里删掉了）：按自动排版补一层，
    不然字写了封面上不出来。上次画的时候就有字的不补：那是人在编辑器里特意删掉那层的，照旧不往里填。"""
    if not text or (c.get("cover") or {}).get("text") or main_text(edit["layers"]) is not None:
        return edit
    with Image.open(frame) as im:
        portrait = not custom and im.height > im.width
    main = [L for L in auto_layers(rec.cfg, text, look_of(rec, c), portrait, typo_of(rec, c)) if L.get("role") == "main"]
    return {**edit, "layers": edit["layers"] + main}


def relayout(rec: Recording, c: dict, edit: dict, text: str, portrait: bool, custom: bool = False) -> dict:
    """换了封面样式、封面编辑过：自动排的那几层（封面字、自动贴的表情）按新样式重排，人加的图片、文字留着；
    压暗这条特意选过的留着，跟全局的接着跟（全局是 auto 时自己按新样式换；custom：用的是自己的背景图）。"""
    layout = layout_of(rec, c)
    edit = norm_edit(edit, portrait, custom)
    keep = [L for L in edit["layers"] if L.get("role") not in ("main", "sticker")]
    return {**edit, "layers": auto_layers(rec.cfg, text, look_of(rec, c), portrait, typo_of(rec, c)) + keep, "layout": layout}


def font_path(cfg: dict) -> Path | None:
    return fonts.default_path(cfg)


def font_info(cfg: dict, key: str = "") -> dict:
    """给编辑器的字体信息：浏览器按同一个字体文件画字（字体集拆出那一个给它，见 fonts.face_bytes）；ascent 是字号的几倍
    （Pillow 的 y 是字顶，浏览器按基线画，要换算）。key 是字体编号，"" = 默认的封面字体；这台电脑上没有了的给默认的、带 missing。"""
    e = fonts.entry(cfg, key)
    if e:
        return e
    f = font_path(cfg)
    a, d = _font(cfg, 1000).getmetrics()
    out = {"key": "", "url": fonts.file_url("", f), "name": fonts.name_of(cfg, "") or (f.name if f else ""), "src": "default",
           "file": f.name if f else "", "ascent": a / 1000, "descent": d / 1000}
    return {**out, "key": key, "missing": True} if key else out


# ---------- 自己的背景图：整张图放缩到封面大小，换掉从直播里抽的候选画面 ----------
# 只换最底下那张画面：图层（封面字、表情、贴的图）照旧画在上面、位置不变，压暗照旧能选，[cover] overlays 照旧叠。
# 传过的图存在 clips/<id>/cover_bg/<内容 sha1 前 12 位>.jpg，记在 cover.uploads（最多 BG_KEEP 张，多了删最早的、不删正在用的）；
# cover.bg = {file, name, fit} 是现在用的那张，没有就是候选画面（cover.pick）。fit：fill 铺满（多出来的裁掉，和候选画面一样）/
# contain 整张放进去（空的地方用这张图模糊垫底）。自己的图不做竖屏素材那套（模糊 + 人放右边），按横屏排、默认不压暗；
# 换画面（pick）就回到候选画面，传过的图留着还能再换回来。出片、改封面字、恢复自动排版、换封面样式都接着用自己的图。
# 表情库里的「本地图片」是贴在上面的一层（最长边缩到 1024），不适合当整张背景，所以单独做。
FITS = {"fill": "铺满（多出来的裁掉）", "contain": "整张放进去（空的地方模糊垫底）"}
BG_KEEP = 12
BG_MAX_FILE = 40 << 20


def normalize_bg(cfg: dict, data: bytes) -> tuple[bytes, int, int]:
    """传上来的背景图 → JPEG（动图取第一帧、按 EXIF 转正、透明的地方垫黑、最长边超过封面两倍的缩小）。认不出抛 ValueError。"""
    import io

    if len(data) > BG_MAX_FILE:
        raise ValueError(f"太大了（{len(data) >> 20} MB，最多 {BG_MAX_FILE >> 20} MB）")
    try:
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
            flat = Image.new("RGB", im.size, "black")
            flat.paste(im, mask=im.getchannel("A"))
            im = flat
        else:
            im = im.convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise ValueError("不是能用的图片") from e
    lim = 2 * max(cfg["cover"]["width"], cfg["cover"]["height"])
    if max(im.size) > lim:
        k = lim / max(im.size)
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95)
    return buf.getvalue(), im.width, im.height


def _bg_dir(c: dict) -> str:
    return f"clips/{c['id']}/cover_bg/"


def _unlink(f: Path) -> bool:
    """删文件；Windows 上刚写的文件常被杀毒软件扫描、或者页面正在读它，一时删不掉：等一会儿再试，还不行就留着（同一张图再传还用它）。"""
    import time

    for k in range(6):
        try:
            f.unlink(missing_ok=True)
            return True
        except PermissionError:
            time.sleep(0.15 * (k + 1))
        except OSError:
            break
    print(f"  背景图 {f.name} 一时删不掉（被别的程序占着），先留着")
    return False


def uploads_of(rec: Recording, c: dict) -> list[dict]:
    """这条传过的背景图（文件还在的），按传的先后。"""
    d = _bg_dir(c)
    return [u for u in (c.get("cover") or {}).get("uploads") or []
            if str(u.get("file", "")).startswith(d) and rec.p(u["file"]).is_file()]


def add_upload(rec: Recording, c: dict, jpg: bytes, w: int, h: int, name: str = "") -> dict:
    """存一张传上来的背景图（normalize_bg 处理过的），只存不换上；同一张图传两次只存一份（挪到最后）。
    c 原地改，返回 {file, name, w, h, at}。"""
    import time

    cv = c.get("cover")
    if not cv:
        raise ValueError("这条还没有封面：先点「只出封面」或者出一次片")
    rel = _bg_dir(c) + hashlib.sha1(jpg).hexdigest()[:12] + ".jpg"
    f = rec.p(rel)
    if not f.is_file():
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_bytes(jpg)
        tmp.replace(f)
    nm = re.sub(r"[\x00-\x1f]", "", Path(str(name or "").replace("\\", "/")).name)[:60] or "自己的图"
    item = {"file": rel, "name": nm, "w": int(w), "h": int(h), "at": round(time.time(), 1)}
    ups = [u for u in uploads_of(rec, c) if u["file"] != rel] + [item]
    using = (cv.get("bg") or {}).get("file")
    while len(ups) > BG_KEEP:
        old = next((u for u in ups if u["file"] not in (using, rel)), None)
        if not old:
            break
        ups.remove(old)
        _unlink(rec.p(old["file"]))
    cv["uploads"] = ups
    return item


def drop_upload(rec: Recording, c: dict, file: str) -> None:
    """删掉一张传过的背景图（文件一起删）；封面正在用的不让删。c 原地改。"""
    cv = c.get("cover") or {}
    if (cv.get("bg") or {}).get("file") == file:
        raise ValueError("封面正在用这张：先换成别的画面再删")
    ups = uploads_of(rec, c)
    if not any(u["file"] == file for u in ups):
        raise ValueError("这条没有传过这张图")
    cv["uploads"] = [u for u in ups if u["file"] != file]
    _unlink(rec.p(file))


def bg_now(rec: Recording, c: dict) -> dict | None:
    """这条封面现在用的自己的背景图 {file, name, fit}；没用、或者文件没了（退回候选画面）返回 None。"""
    b = (c.get("cover") or {}).get("bg")
    if b and any(u["file"] == b.get("file") for u in uploads_of(rec, c)):
        return {**b, "fit": b.get("fit") if b.get("fit") in FITS else "fill"}
    return None


def _choose_bg(rec: Recording, c: dict, pick: int | None, bg: str | None, fit: str | None) -> dict | None:
    """这次用哪张自己的图：bg 给了文件名 = 换成传过的那张；bg == "" 或者给了 pick = 用候选画面（返回 None）；都没给照现在的。
    fit 给了就换铺法，没给沿用这张原来的（新换上的默认铺满）。"""
    cur = bg_now(rec, c)
    if bg:
        u = next((x for x in uploads_of(rec, c) if x["file"] == bg), None)
        if not u:
            raise ValueError("这张图不在这条传过的背景图里了：重新传一次")
        keep = cur["fit"] if cur and cur["file"] == bg else "fill"
        return {"file": u["file"], "name": u.get("name", ""), "fit": fit if fit in FITS else keep}
    if bg == "" or pick is not None or not cur:
        return None
    return {**cur, "fit": fit} if fit in FITS else cur


def _frame(rec: Recording, c: dict, pick: int | None = None, bg: str | None = None,
           fit: str | None = None) -> tuple[list[dict], int, Path, bool, dict | None]:
    """封面底下用哪张：返回 (候选画面, 第几张, 图片文件, 是不是竖屏素材, 自己的背景图 | None)。用自己的图时图片文件是它、不算竖屏。"""
    old = c.get("cover") or {}
    if not old:
        raise ValueError("这条还没有封面：先点「只出封面」或者出一次片")
    b = _choose_bg(rec, c, pick, bg, fit)
    choices = choices_of(rec, c)
    if not choices and not b:
        raise ValueError("没有候选画面了：重新出一次片会重新抽")
    i = old.get("pick", 0) if pick is None else pick
    if b:
        return choices, i if 0 <= i < len(choices) else 0, rec.p(b["file"]), False, b
    if not 0 <= i < len(choices):
        raise ValueError(f"候选画面只有 {len(choices)} 张")
    f = rec.p(choices[i]["file"])
    with Image.open(f) as im:
        portrait = im.height > im.width
    return choices, i, f, portrait, None


def _why_bg(b: dict) -> str:
    return f"自己传的图（{b.get('name') or '背景图'}，{'整张放进去' if b.get('fit') == 'contain' else '铺满'}）"


def _put_bg(cv: dict, b: dict | None) -> None:
    if b:
        cv["bg"] = {"file": b["file"], "name": b.get("name", ""), "fit": b["fit"]}
    else:
        cv.pop("bg", None)


def editor_state(rec: Recording, c: dict) -> dict:
    """封面编辑器打开时要的：画布大小、候选画面、传过的背景图和现在用的哪张、现在的图层（编辑过的用存下的，没有就是自动排的）、
    自动排的图层、字体、成员颜色。"""
    choices, i, _, portrait, b = _frame(rec, c)
    cv = c["cover"]
    layout = layout_of(rec, c)
    text = cv.get("text") or text_of(rec, c)
    look = look_of(rec, c)
    typo = typo_of(rec, c)
    auto = auto_layers(rec.cfg, text, look, portrait, typo)
    edit = norm_edit(cv.get("edit"), portrait, bool(b))
    colors = {k: v for k, v in rec.cfg["subtitle"]["colors"].items()}
    layers = edit["layers"] if edit else auto
    used = {L["font"] for L in layers + auto if L.get("type") == "text" and L.get("font")} | ({typo["font"]} if typo["font"] else set())
    return {"W": rec.cfg["cover"]["width"], "H": rec.cfg["cover"]["height"], "portrait": portrait,
            "layout": layout, "layouts": LAYOUTS, "shades": SHADES, "pick": i, "choices": choices,
            # 压暗：shade "" = 跟全局（[cover] shade，设置页「出片默认」改），shade_global 是全局那项的名字
            "shade_global": GLOBAL_SHADES[global_shade(rec.cfg)],
            "bg": b, "uploads": uploads_of(rec, c), "fits": FITS, "bg_max": BG_MAX_FILE, "bg_keep": BG_KEEP,
            "shade": (edit or {}).get("shade") or "",
            "layers": layers, "auto": auto, "edited": bool(edit), "at": (edit or {}).get("at"),
            "text": text, "font": font_info(rec.cfg), "fonts_used": {k: font_info(rec.cfg, k) for k in sorted(used)},
            "typo": typo, "palettes": [{"key": k, **p} for k, p in PALETTES.items()], "layout_palette": LAYOUT_PALETTE.get(layout, "yw"),
            "colors": colors, "who": (look or {}).get("who") or "",
            "stale": bool(edit) and edit.get("layout", layout) != layout,
            # bgv 告诉页面服务器认这些（没重启的老服务没有，页面就不显示）
            "bgv": 2, "bgt": (edit or {}).get("bgt"), "bgfx": (edit or {}).get("bgfx"), "catalog": coverfx.catalog()}


def bg_jpeg(rec: Recording, c: dict, pick: int | None, shade: str, bg: str | None = None, fit: str | None = None,
            part: str = "") -> bytes:
    """编辑器底下那张：候选画面（或者自己传的图，bg / fit 同 _choose_bg）+ 压暗 + [cover] overlays，不带字和图层（JPEG）。
    part："base" = 这张图铺满后的模糊垫底（JPEG），"top" = 压暗 + overlays（透明 PNG）。"""
    import io

    _, _, f, portrait, b = _frame(rec, c, pick, bg, fit)
    sh = shade_for(rec.cfg, shade, layout_of(rec, c), portrait, bool(b))
    buf = io.BytesIO()
    if part == "top":
        top_layer(rec.cfg, sh).save(buf, "PNG", compress_level=1)
        return buf.getvalue()
    with Image.open(f) as im:
        if part == "base":
            W, H = rec.cfg["cover"]["width"], rec.cfg["cover"]["height"]
            canvas = _blurred(_fill(im.convert("RGB"), W, H))
        else:
            canvas = background(rec.cfg, im, sh, b["fit"] if b else None)
    canvas.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def save_edit(rec: Recording, c: dict, layers, shade: str | None = None, pick: int | None = None,
              bg: str | None = None, fit: str | None = None, bgt: dict | None = None, bgfx: dict | None = None) -> dict:
    """存封面编辑器改的：检查图层、按它重画 cover.jpg（不调模型、不重新出片）。「封面字」那一层的字同步成 cover_text
    （审核页面封面字框里显示的、出片时用的）；那一层删光了字就不再算封面字。背景：bg 给了文件名用传过的那张自己的图、
    bg == "" 用第 pick 张候选画面，都不给照现在的（见 _choose_bg）。c 原地改，返回新的 c["cover"]。"""
    import time

    layers = clean_layers(rec.cfg, layers)
    W, H = rec.cfg["cover"]["width"], rec.cfg["cover"]["height"]
    bgt, bgfx = coverfx.clean_bgt(bgt, W, H), coverfx.clean_bgfx(bgfx)  # 背景调过的大小位置、背景滤镜（None = 没调）
    none = c.get("cover_text") == ""  # 审核页面就把封面字删光了：空着的那层留着当封面字，之后填回去还在原来的位置
    for L in layers:  # 在编辑器里把封面字那层的字删光了：当成人加的空文字层，之后改封面字也不往里填
        if not none and L.get("role") == "main" and L.get("type") == "text" and not any(x.strip() for x in L["lines"]):
            L["role"] = ""
    choices, i, f, portrait, b = _frame(rec, c, pick, bg, fit)
    old = c["cover"]
    layout = layout_of(rec, c)
    # 压暗：SHADES 里的 = 这条特意选的；别的（""）= 跟全局（shade_for）。sv = 2：这之后存的，norm_edit 不再猜
    edit = {"layers": layers, "shade": shade if shade in SHADES else "", "sv": 2, "layout": layout, "at": time.time(),
            **({"bgt": bgt} if bgt else {}), **({"bgfx": bgfx} if bgfx else {})}
    mt = main_text(layers)
    if mt:
        c["cover_text"] = mt
    main = next((L for L in layers if L.get("role") == "main" and L.get("type") == "text"), None)
    if main:  # 「封面字」那层的字体、配色同步成这条的 cover_typo：审核页面那排显示对、恢复自动排版也用编辑器里选的
        t = {k: v for k, v in (c.get("cover_typo") or {}).items() if k in TYPO_KEYS}
        if main.get("font"):
            t["font"] = main["font"]
        else:
            t.pop("font", None)
        pal = palette_of(main, _who(rec, c)[1])
        if pal:
            if pal == LAYOUT_PALETTE.get(layout, "yw"):
                t.pop("palette", None)
            else:
                t["palette"] = pal
        if t:
            c["cover_typo"] = t
        else:
            c.pop("cover_typo", None)
    text = mt or old.get("text") or text_of(rec, c)
    compose(rec, f, text, rec.p("clips", c["id"], "cover.jpg"), look_of(rec, c), edit, fit=b["fit"] if b else None, typo=typo_of(rec, c))
    c["cover"] = {**old, "file": f"clips/{c['id']}/cover.jpg", "frame": Path(choices[i]["file"]).name if choices else old.get("frame"),
                  "text": text, "choices": choices, "pick": i, "range": old.get("range") or range_key(c), "edit": edit,
                  "manual": True, "why": "在封面编辑器里改过" + (f"，背景是{_why_bg(b)}" if b else "")}
    _put_bg(c["cover"], b)
    return c["cover"]


def reset_edit(rec: Recording, c: dict) -> dict:
    """封面编辑器「恢复自动排版」：去掉存下的图层，按现在的封面字和样式重排（用的自己的背景图不变）。"""
    c["cover"] = {k: v for k, v in (c.get("cover") or {}).items() if k != "edit"}
    return repick(rec, c, text=text_of(rec, c))


def set_layout(rec: Recording, c: dict, layout: str | None) -> dict:
    """换这条的封面样式（None = 跟随设置里的默认）。封面字没自己改过的跟着换成新样式默认的那份；
    有封面就重画（编辑过的：自动排的那几层按新样式重排，人加的留着）。c 原地改，返回 c。"""
    if layout is not None and layout not in LAYOUTS:
        raise ValueError(f"封面样式只有：{'、'.join(LAYOUTS.values())}")
    before = default_text(c, layout_of(rec, c), rec.cfg)
    if layout is None:
        c.pop("cover_layout", None)
    else:
        c["cover_layout"] = layout
    if c.get("cover_text") and c["cover_text"] == before:  # 删光了的（""）不算：换了样式照样不带字
        c.pop("cover_text")
    cv = c.get("cover")
    if cv and cv.get("file"):
        text = text_of(rec, c)
        if cv.get("edit"):
            _, _, _, portrait, b = _frame(rec, c)
            cv["edit"] = relayout(rec, c, cv["edit"], text, portrait, custom=bool(b))
        repick(rec, c, text=text)
    return c


def range_key(c: dict) -> str:
    """候选的范围（起止 + 多段）。变了的话以前抽的候选画面就不是这一段的了。"""
    return json.dumps([c.get("start"), c.get("end"), c.get("parts")], ensure_ascii=False, sort_keys=True)


def _save_choices(rec: Recording, c: dict, top: list[tuple[Path, float]]) -> list[dict]:
    """候选画面另存到 clips/<id>/cover_frames/（frames/ 每次抽帧会清空），返回 [{file, t}]（t 是成片里第几秒）。"""
    d = rec.p("clips", c["id"], "cover_frames")
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    out = []
    for i, (f, t) in enumerate(top, 1):
        shutil.copyfile(f, d / f"k{i}.jpg")
        out.append({"file": f"clips/{c['id']}/cover_frames/k{i}.jpg", "t": round(float(t), 2), "src": f.name})
    return out


def _usable(rec: Recording, cv: dict) -> bool:
    ch = cv.get("choices") or []
    return bool(ch) and 0 <= cv.get("pick", 0) < len(ch) and all(rec.p(x["file"]).exists() for x in ch)


def choices_of(rec: Recording, c: dict) -> list[dict]:
    """这条候选封面的候选画面。
    抽的帧也没了就是空的（重新出片才有）。"""
    cv = c.get("cover") or {}
    if _usable(rec, cv):
        return cv["choices"]
    d = rec.p("clips", c["id"], "frames")
    frames = sorted(d.glob("f*_*.jpg"))
    if not frames:
        return []
    top = top_frames([(f, float(i)) for i, f in enumerate(frames)])
    cur = d / cv.get("frame", "") if cv.get("frame") else None
    if cur and cur.exists() and all(f != cur for f, _ in top):  # 原来封面用的那张排在最前面，只重画字时画面不变
        top = [(cur, float(frames.index(cur)))] + top[:CHOICES - 1]
    return _save_choices(rec, c, top)


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def make_cover(rec: Recording, c: dict, text: str | None = None, force: bool = False, resample: bool = False) -> Path:
    """出封面。force：已经有也重画；范围没变、候选画面还在时不重新抽帧、不再问看图模型（只是封面字变了），
    resample = True（出片时点了「重新渲染」）才重新抽，但人在审核页面挑过画面的（manual）不重新挑。"""
    out = rec.p("clips", c["id"], "cover.jpg")
    if out.exists() and not force:
        return out
    text = text_of(rec, c) if text is None else clean_text(text)  # "" = 不带封面字
    old = c.get("cover") or {}
    custom = bg_now(rec, c) if old else None  # 用的自己的背景图：接着用；范围变了照样重抽候选画面（换回画面时用），但不问看图模型
    keep = _usable(rec, old) and old.get("range") == range_key(c) and (not resample or old.get("manual") or custom)
    if keep:
        choices, pick, why = old["choices"], old.get("pick", 0), old.get("why", "")
    else:
        runtime.progress("封面：抽画面")
        top = top_frames(sample_frames(rec, c))
        if not (custom and top):
            runtime.progress("封面：看图模型挑画面")
        pick, why = (0, "清晰度最高") if custom and top else pick_index(rec, c, top)
        choices = _save_choices(rec, c, top)
    # 封面编辑过（cover.edit）：照编辑器存的图层画，换了画面也留着；封面字变了只换「封面字」那一层的字
    f = rec.p(custom["file"]) if custom else rec.p(choices[pick]["file"])
    edit = _refill(rec, c, retext(old["edit"], text), text, f, bool(custom)) if old.get("edit") else None
    runtime.progress("封面：画封面")
    compose(rec, f, text, out, look_of(rec, c), edit, fit=custom["fit"] if custom else None, typo=typo_of(rec, c))
    manual = custom or (keep and old.get("manual"))
    c["cover"] = {"file": f"clips/{c['id']}/cover.jpg", "frame": Path(choices[pick]["file"]).name, "text": text,
                  "why": (old.get("why") or _why_bg(custom)) if custom else why,
                  "choices": choices, "pick": pick, "range": range_key(c), **({"manual": True} if manual else {}),
                  **({"edit": edit} if edit else {}), **({"uploads": uploads_of(rec, c)} if old.get("uploads") else {})}
    _put_bg(c["cover"], custom)
    return out


def repick(rec: Recording, c: dict, pick: int | None = None, text: str | None = None,
           bg: str | None = None, fit: str | None = None) -> dict:
    """审核页面换封面画面（pick：第几张，从 0 数）/ 换成传过的自己的背景图（bg：文件名，fit：铺法）/ 按现在的封面字重画（text）：
    不调模型、不重新出片，只重画 cover.jpg。都没给照现在的画面（自己的图接着用）。c 原地改，返回新的 c["cover"]。"""
    old = c.get("cover") or {}
    if not old:
        raise ValueError("这条还没出过封面：先出一次片")
    b = _choose_bg(rec, c, pick, bg, fit)
    choices = choices_of(rec, c)
    if not choices and not b:
        raise ValueError("没有候选画面了：重新出一次片会重新抽")
    if pick is not None and not 0 <= pick < len(choices):
        raise ValueError(f"候选画面只有 {len(choices)} 张")
    if pick is not None:
        i = pick
    elif _usable(rec, old):
        i = old.get("pick", 0)
    else:  # 老封面：找原来用的那张
        i = next((k for k, x in enumerate(choices) if x.get("src") == old.get("frame")), 0)
    edit = old.get("edit")
    if edit and edit.get("bgt"):
        # 编辑器里调过的背景大小位置（coverfx.py）：审核页面点了铺法、或者换成了别的自己的图 / 从自己的图换回画面，就不要了（比例可能不一样），
        # 照铺法放；画面换画面留着（同一场比例一样，人多半想照同样的裁）
        now_f, new_f = (bg_now(rec, c) or {}).get("file"), (b or {}).get("file")
        if fit in FITS or now_f != new_f:
            edit = {k: v for k, v in edit.items() if k != "bgt"}
    retyped = text is not None
    text = clean_text(text) if retyped else old.get("text") or text_of(rec, c)
    if retyped and edit:  # 审核页面改了封面字：编辑过的封面只换「封面字」那一层的字（删光了 = 那一层空着）
        edit = retext(edit, text)
    if edit and not edit.get("sv") and choices:
        # 老的 cover.edit：按换之前的画面 / 图认压暗是不是当时的默认（是就改成跟全局），再换背景（见 norm_edit）
        cur = bg_now(rec, c)
        if cur:
            edit = norm_edit(edit, False, True)
        else:
            with Image.open(rec.p(choices[old.get("pick", 0) if 0 <= old.get("pick", 0) < len(choices) else 0]["file"])) as im:
                edit = norm_edit(edit, im.height > im.width, False)
    f = rec.p(b["file"]) if b else rec.p(choices[i]["file"])
    if retyped and edit:
        edit = _refill(rec, c, edit, text, f, bool(b))
    compose(rec, f, text, rec.p("clips", c["id"], "cover.jpg"), look_of(rec, c), edit, fit=b["fit"] if b else None, typo=typo_of(rec, c))
    manual = pick is not None or bool(b) or bool(old.get("manual"))
    why = (_why_bg(b) if bg is not None or fit else old.get("why", "")) if b else \
        f"人工挑的第 {i + 1} 张" if pick is not None or bg == "" else old.get("why", "")
    c["cover"] = {**old, "file": f"clips/{c['id']}/cover.jpg", "frame": Path(choices[i]["file"]).name if choices else old.get("frame"),
                  "text": text, "choices": choices, "pick": i, "range": old.get("range") or range_key(c), "why": why}
    _put_bg(c["cover"], b)
    if edit:
        c["cover"]["edit"] = edit
    if manual:
        c["cover"]["manual"] = True
    return c["cover"]


def use_image(rec: Recording, c: dict, jpg: bytes, w: int, h: int, name: str = "") -> dict:
    """一张图（播放器截的一帧）当封面背景：存进这条的封面素材（和「自己的图」同一个地方，编辑器里也有）并换上，封面字、样式、编辑过的图层都不动。
    还没有封面的直接用它出一张：不抽帧、不问看图模型，候选画面等出片时才抽。jpg 是 normalize_bg 处理过的。
    c 原地改，返回 c["cover"]。"""
    if c.get("cover"):
        return repick(rec, c, bg=add_upload(rec, c, jpg, w, h, name)["file"])
    text = text_of(rec, c)
    c["cover"] = {"file": f"clips/{c['id']}/cover.jpg", "text": text, "why": "", "choices": [], "pick": 0,
                  "range": range_key(c), "manual": True, "pre": True}
    item = add_upload(rec, c, jpg, w, h, name)
    b = {"file": item["file"], "name": item["name"], "fit": "fill"}
    _put_bg(c["cover"], b)
    c["cover"]["why"] = _why_bg(b)
    compose(rec, rec.p(b["file"]), text, rec.p("clips", c["id"], "cover.jpg"), look_of(rec, c), None, fit="fill", typo=typo_of(rec, c))
    return c["cover"]


# ---------- 封面历史 ----------
# 我也可以同时编辑好封面，然后渲染好了即使给封面刷新了，我也可以回退到之前的某个版本"。
# 封面图每变一次（出片、换画面、改封面字、换样式、编辑器、自己的图、恢复自动排版）记一版：clips/<id>/cover_hist/<版本>.jpg 是那张封面，
# <版本>_bg.jpg 是底下那张图的原图（重新出片会清空 cover_frames/ 重抽，换回时靠它），怎么画的（cover 那一份、封面字、样式）记在候选的 cover_hist。

HIST_KEEP = 5  # 留最近用过的几版
HIST_KEYS = ("cover_text", "cover_layout", "cover_typo")  # 每一版连同这几项一起记、一起换回（封面字、封面样式、字体字号配色）
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


@contextlib.contextmanager
def locked(rec: Recording, cid: str):
    """同一条候选的封面同一时间只让一处画、写（出片最后一步出封面时，审核页面也能改封面）。本进程里的锁，同一线程能嵌套。"""
    key = f"{rec.work}/{cid}"
    with _locks_guard:
        lk = _locks.setdefault(key, threading.RLock())
    with lk:
        yield


def _hist_file(rec: Recording, cid: str, name: str) -> Path:
    return rec.p("clips", cid, "cover_hist", name)


def _sha(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()[:16]


def _drop_quiet(f: Path) -> None:
    try:
        f.unlink(missing_ok=True)
    except OSError:  # 一时删不掉（正被页面读着）：留着也不碍事
        pass


def _base_of(rec: Recording, cv: dict) -> Path | None:
    """这张封面底下那张图的原图（没压暗、没裁）：自己传的背景图 / 第 pick 张候选画面。"""
    b = cv.get("bg")
    if b and rec.p(b["file"]).is_file():
        return rec.p(b["file"])
    ch = cv.get("choices") or []
    i = cv.get("pick", 0)
    if isinstance(i, int) and 0 <= i < len(ch) and rec.p(ch[i]["file"]).is_file():
        return rec.p(ch[i]["file"])
    return None


def remember(rec: Recording, c: dict, why: str, at: float | None = None) -> bool:
    """把现在的 cover.jpg 记成一版（候选的 cover_hist，最近用过的在前，最多 HIST_KEEP 版，挤掉最久没用的）。
    和记着的哪一版一模一样（换回去的、画出来和以前一样的）不另记，只把那一版挪到最前面。at：这张图是什么时候画的（默认现在）。
    c 原地改，返回另记了没有。"""
    cv = c.get("cover") or {}
    out = rec.p("clips", c["id"], "cover.jpg")
    if not cv or not out.is_file():
        return False
    sha, now = _sha(out), round(time.time(), 3)
    hist = [dict(h) for h in c.get("cover_hist") or []]
    same = next((h for h in hist if h.get("sha") == sha), None)
    if same:  # 挪到最前面（同一毫秒里的几次也按先后排，所以不按时间排序、一律插在最前）
        same["used"] = now
        hist.remove(same)
        hist.insert(0, same)
    else:
        t = now if at is None else round(at, 3)
        vid = f"v{int(t * 1000)}"
        while any(h.get("id") == vid for h in hist):
            vid = f"v{int(vid[1:]) + 1}"
        dst = _hist_file(rec, c["id"], f"{vid}.jpg")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out, dst)
        base = _base_of(rec, cv)
        if base:
            shutil.copyfile(base, _hist_file(rec, c["id"], f"{vid}_bg.jpg"))
        state = {"cover": {k: v for k, v in copy.deepcopy(cv).items() if k != "uploads"},  # 传过的图是这条的图库，不算哪一版的
                 **{k: copy.deepcopy(c[k]) for k in HIST_KEYS if k in c}}
        hist.insert(0, {"id": vid, "at": t, "used": now, "why": why, "sha": sha, "state": state})
    for h in hist[HIST_KEEP:]:
        _drop_quiet(_hist_file(rec, c["id"], f"{h['id']}.jpg"))
        _drop_quiet(_hist_file(rec, c["id"], f"{h['id']}_bg.jpg"))
    c["cover_hist"] = hist[:HIST_KEEP]
    return not same


def changing(rec: Recording, c: dict, why: str, fn):
    """改封面：现在这张还没记过的先记上，fn() 改完再把新画的记成一版。返回 fn() 的结果。"""
    out = rec.p("clips", c["id"], "cover.jpg")
    if c.get("cover") and out.is_file():
        remember(rec, c, "之前的", at=out.stat().st_mtime)
    res = fn()
    remember(rec, c, why)
    return res


def history(rec: Recording, c: dict) -> list[dict]:
    """封面历史（给审核页面）：[{id, at, used, why, file, current}]，最近用过的在前；图不在了的不列。"""
    out = rec.p("clips", c["id"], "cover.jpg")
    now = _sha(out) if out.is_file() else ""
    return [{"id": h["id"], "at": h.get("at"), "used": h.get("used", h.get("at")), "why": h.get("why", ""),
             "file": f"clips/{c['id']}/cover_hist/{h['id']}.jpg", "current": h.get("sha") == now}
            for h in c.get("cover_hist") or [] if _hist_file(rec, c["id"], f"{h['id']}.jpg").is_file()]


def restore(rec: Recording, c: dict, vid: str) -> dict:
    """换回 cover_hist 里的某一版：封面图一模一样；怎么画的（画面 / 自己的图、编辑器的图层、封面字、样式）也换回去，
    之后改封面字、换画面都接着按它来。标成人挑过的（重新出片不重抽画面）、范围算现在的（之后出片不因为改过起止又重抽）。
    c 原地改，返回新的 c["cover"]。"""
    h = next((x for x in c.get("cover_hist") or [] if x.get("id") == vid), None)
    if not h:
        raise ValueError(f"封面历史里没有这一版了（只留最近 {HIST_KEEP} 版）")
    jpg = _hist_file(rec, c["id"], f"{vid}.jpg")
    if not jpg.is_file():
        raise ValueError("这一版的封面图不在了")
    cur = c.get("cover") or {}
    st = copy.deepcopy(h["state"])
    cv = st["cover"]
    base = _hist_file(rec, c["id"], f"{vid}_bg.jpg")
    ups = [dict(u) for u in cur.get("uploads") or []]
    choices, pick = [dict(x) for x in cur.get("choices") or []], cur.get("pick", 0)
    if cv.get("bg"):  # 自己传的背景图：被删了就把这一版存的那份放回去，再记回传过的图里
        f = rec.p(cv["bg"]["file"])
        if not f.is_file() and base.is_file():
            f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(base, f)
        if f.is_file() and not any(u.get("file") == cv["bg"]["file"] for u in ups):
            with Image.open(f) as im:
                w, hh = im.size
            ups.append({"file": cv["bg"]["file"], "name": cv["bg"].get("name", ""), "w": w, "h": hh, "at": round(time.time(), 3)})
    elif base.is_file():  # 候选画面：重新出片清掉重抽过的，把这一版底下那张放回 cover_frames 当一张候选画面
        want = _sha(base)
        i = next((k for k, x in enumerate(choices) if rec.p(x["file"]).is_file() and _sha(rec.p(x["file"])) == want), None)
        if i is None:
            rel = f"clips/{c['id']}/cover_frames/h{vid}.jpg"
            rec.p(rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(base, rec.p(rel))
            old = cv.get("choices") or []
            j = cv.get("pick", 0)
            meta = old[j] if isinstance(j, int) and 0 <= j < len(old) else {}
            choices.append({**{k: v for k, v in meta.items() if k != "file"}, "file": rel})
            i = len(choices) - 1
        pick = i
    elif not choices:  # 老封面（没有候选画面）：照这一版记的
        choices, pick = cv.get("choices") or [], cv.get("pick", 0)
    cv.update(file=f"clips/{c['id']}/cover.jpg", choices=choices, pick=pick, range=range_key(c), manual=True)
    if choices and 0 <= pick < len(choices):
        cv["frame"] = Path(choices[pick]["file"]).name
    if ups:
        cv["uploads"] = ups
    if cur.get("pre"):  # 还没出片时只出的封面：换回哪一版都还是「还没出片」
        cv["pre"] = True
    else:
        cv.pop("pre", None)
    c["cover"] = cv
    for k in HIST_KEYS:
        if k in st:
            c[k] = st[k]
        else:
            c.pop(k, None)
    out = rec.p("clips", c["id"], "cover.jpg")
    tmp = out.with_name("cover.restore.jpg")
    shutil.copyfile(jpg, tmp)
    tmp.replace(out)
    return cv
