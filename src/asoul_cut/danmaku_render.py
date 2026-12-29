"""弹幕版（render.VERSIONS 里带 danmaku 的两版：弹幕版 / 弹幕无字幕版）：把这段时间观众发的弹幕按原时间做成滚动弹幕（ASS）。

- 位置：弹幕区在画面上部（render.danmaku.area，默认上面 45%），SC 卡片在弹幕区下面靠边（panel），字幕在底部，三样互不遮挡。
  压制顺序：画面 → SC 卡片（PNG overlay）→ 弹幕（<name>_dm.ass）→ 字幕（<name>.ass），字幕永远在最上面。
- 滚动弹幕：每条从右边进来、scroll_sec 秒走完（长的走得快，和 B 站播放器一样）；按轨道从上往下排，同一轨道前后两条
  不追尾，排不下的略过不画（不重叠）；max_onscreen 再限同屏条数。顶部弹幕在弹幕区顶上居中停 fixed_sec 秒；
  底部弹幕会挡字幕，改成滚动。颜色照弹幕自己的，深色字换白描边。字号（font_scale）、透明度（opacity）可调。
- 可调的几项（OPT_KEYS：弹幕区大小、滚动弹幕开关、时间偏移、滚动速度、不透明度、字号、行距、同屏条数）设置页给默认值，
  审核页面能给一条单独改（候选的 dm_opts）；时间偏移例外，是这场直播共用的。
- 压不压字幕是另一个开关：弹幕版（danmaku）压字幕，弹幕无字幕版（danmaku_nosub）不压，弹幕的画法一样。
- SC 不归这里管：和字幕版一样，贴审核页面「成片里的 SC」勾的那几张（sc.cards：回应的在开始念时贴，勾了的「这段时间发出的」在发出时贴），
  出片时「SC」开关关了就不贴；加了弹幕时卡片放在弹幕区下面的侧栏（panel，render._render 传给 sc.overlays）。
- 不画：违禁词命中的、表情弹幕（显示成图片的那种，文字只是表情名）、
  天选时刻 / 节奏风暴这类自动发的；礼物、上船不是弹幕，本来就不画。普通弹幕不画发送人名字。
- 时间：录播姬记的是收到弹幕的时间，录下来的画面比实时晚几秒（4 场实测：跟着主播刷的弹幕最早比主播开口还早 2 秒，主播念弹幕晚 11～13 秒），
  所以弹幕默认往后推 offset（4）秒再画，
  正数推后、负数提前，不设上下限。多段拼接按 cut.layout 换算到成片时间；第一段开头之前 scroll_sec 秒内的也算进来（片头就有弹幕在飘，不是空的）。
- 数据：直接读录播 XML（有颜色、模式、表情 / 自动发的标记；230 MB 的 XML 约 2 秒），没有 XML 退回 danmaku.json。

参考了 hihkm/DanmakuFactory（MIT 许可）的思路：按轨道排、不重叠时丢弃、弹幕区占画面比例、底部给字幕留白、
SC 单独一块显示；代码是自己写的，没有用它的代码。
"""

from __future__ import annotations

import heapq
import math
import re
import threading
from bisect import bisect_left
from collections import Counter
from functools import lru_cache
from pathlib import Path

from . import cut, rules, sc
from .danmaku import live_events, parse_xml, unfinished
from .session import Recording, load_json
from .transcript import _ass_ts

# 配置缺项时的默认值（和 config.DEFAULTS 的 render.danmaku 一致；测试里手搭的 cfg 可能没有这一节）
FALLBACK = {"area": 0.45, "dm": True, "offset": 4.0, "font_scale": 1.0, "line_height": 1.1, "opacity": 0.85,
            "scroll_sec": 10.0, "fixed_sec": 4.0, "max_onscreen": 0, "sc_pos": "left"}
MAX_CHARS = 30  # 一条弹幕最多画多少字，多了省略
# 审核页面能给一条单独改、设置页能改默认的几项：
# 弹幕区占画面多少、画不画滚动弹幕、时间偏移、滚动一条走几秒、不透明度、字号倍数、行距、同屏最多几条。别的（顶部弹幕停多久……）只在 config.toml 里调。
# 偏移当天又去掉了 ±30 的限制：录播中途缺了画面时要提前几十秒到一百多秒，只要求是个有限的数。
# 一条候选单独改的存在候选的 dm_opts 里，出片时叠在 [render.danmaku] 上，记进出片记录的 params（OLD_SAME 里和以前一样的不记，老记录的设置不变）。
OPT_KEYS = ("area", "dm", "offset", "scroll_sec", "opacity", "font_scale", "line_height", "max_onscreen")
BOOL_KEYS = ("dm",)
LIMITS = {"area": (0.1, 0.9), "scroll_sec": (3.0, 30.0), "opacity": (0.05, 1.0), "font_scale": (0.5, 2.0),
          "line_height": (1.0, 3.0), "max_onscreen": (0, 500)}
OLD_SAME = {"line_height": 1.1, "offset": 0.0, "scroll_sec": 8.0}


def clean_opts(d: dict | None, partial: bool = True) -> dict:
    """检查、整理弹幕设置（页面传来的、写进配置的）：只认 OPT_KEYS，开关转成 bool，数字超了范围报 ValueError（说哪一项、范围多少）。"""
    out: dict = {}
    for k, v in (d or {}).items():
        if k not in OPT_KEYS:
            raise ValueError(f"不认识的弹幕设置 {k}：只能改 {'、'.join(OPT_KEYS)}")
        if k in BOOL_KEYS:
            if not isinstance(v, bool):
                raise ValueError(f"{k} 是开关，只能是 true / false")
            out[k] = v
            continue
        lo, hi = LIMITS.get(k, (None, None))  # 时间偏移不设范围
        try:
            x = int(v) if k == "max_onscreen" else round(float(v), 3)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{NAMES[k]}要填数字：{v}") from e
        if isinstance(v, bool) or not math.isfinite(x):
            raise ValueError(f"{NAMES[k]}要填数字：{v}")
        if lo is not None and not lo <= x <= hi:
            show = (lambda y: f"{round(y * 100)}%") if k in ("area", "opacity") else (lambda y: f"{y:g}")
            raise ValueError(f"{NAMES[k]}要在 {show(lo)}～{show(hi)} 之间：{v}")
        out[k] = x
    if not partial:
        missing = [k for k in OPT_KEYS if k not in out]
        if missing:
            raise ValueError(f"缺少弹幕设置：{'、'.join(missing)}")
    return out


NAMES = {"area": "弹幕区大小", "dm": "滚动弹幕", "offset": "弹幕时间偏移（秒，正数推后）", "scroll_sec": "一条弹幕走完的秒数",
         "opacity": "不透明度", "font_scale": "字号倍数", "line_height": "行距", "max_onscreen": "同屏最多几条"}


def settings(cfg: dict, over: dict | None = None) -> dict:
    """弹幕版的设置：[render.danmaku]（缺的用 FALLBACK）叠上这一条单独改的 over（候选的 dm_opts，不合格的项不用）。"""
    st = {**FALLBACK, **(cfg.get("render", {}).get("danmaku") or {})}
    for k, v in (over or {}).items():
        try:
            st.update(clean_opts({k: v}))
        except ValueError:
            pass
    st["area"] = min(max(float(st["area"]), 0.1), 0.9)
    st["opacity"] = min(max(float(st["opacity"]), 0.05), 1.0)
    st["font_scale"] = min(max(float(st["font_scale"]), 0.5), 2.0)
    st["line_height"] = min(max(float(st["line_height"]), 1.0), 3.0)
    st["max_onscreen"] = max(int(st["max_onscreen"] or 0), 0)
    st["dm"] = bool(st["dm"])
    st["offset"] = float(st["offset"]) if math.isfinite(float(st["offset"])) else FALLBACK["offset"]
    st["scroll_sec"] = min(max(float(st["scroll_sec"]), 3.0), 30.0)
    st["fixed_sec"] = max(float(st["fixed_sec"]), 1.0)
    return st


def opts_of(cfg: dict, c: dict | None = None, rec: Recording | None = None) -> dict:
    """这一条出弹幕版会用的那几项（OPT_KEYS）：设置里的默认值叠上本场的时间偏移（给了 rec 才算）、再叠候选单独改的。"""
    st = settings(cfg, over_of(rec, c) if rec is not None else (c or {}).get("dm_opts"))
    return {k: st[k] for k in OPT_KEYS}


# ---------- 本场的时间偏移----------
# 因为每场直播的延迟都不太一样 所以应该改成每场直播用不同默认值的情况 全局值只做初始化用"。
# 偏移分三层：设置页的 [render.danmaku] offset（全局，这场还没调过时用）→ 本场的（这场直播每个录播文件的 dm_offset.json，
# 审核页面改任何一条的偏移就是改它，这场别的片段跟着变）→ 候选 dm_opts 里的 offset（11-22 以前单独填的，原样保留；页面上再改就并进本场）。
# 别的几项（弹幕区、速度、字号……）照旧：全局 + 每条单独改。
OFFSET_FILE = "dm_offset.json"


def own_offset(rec: Recording) -> float | None:
    """这个录播文件自己存的本场偏移（dm_offset.json），没存 / 读不了 = None。"""
    p = rec.p(OFFSET_FILE)
    try:
        v = load_json(p).get("offset") if p.exists() else None
        v = None if v is None or isinstance(v, bool) else float(v)
    except (OSError, ValueError, TypeError, AttributeError):  # 断电写坏了的当没存
        return None
    return v if v is not None and math.isfinite(v) else None


def stream_offset(rec: Recording) -> float | None:
    """这场直播调过的弹幕时间偏移（秒），没调过 = None（用设置页的全局值）。这个文件自己没存时跟同一场的（stream.group_of，
    和本场成员 voiceprint.lineup_of 一样）：先看前面最近存了的，没有再看后面的——调完以后录播姬才切出来的文件（断流重连、分段）也算这场。"""
    got = own_offset(rec)
    if got is not None:
        return got
    from . import stream

    try:
        g = [r for r, _ in stream.group_of(rec.cfg, rec.id, all_recs=True) or []]
    except (KeyError, OSError, ValueError):  # 不在工作目录里的录播（测试里临时建的）
        return None
    ids = [r.id for r in g]
    if rec.id not in ids:
        return None
    i = ids.index(rec.id)
    for r in [*reversed(g[:i]), *g[i + 1:]]:
        got = own_offset(r)
        if got is not None:
            return got
    return None


def over_of(rec: Recording | None, c: dict | None) -> dict:
    """出弹幕版时叠在 [render.danmaku] 上的：本场的时间偏移，再叠这一条单独改的（候选的 dm_opts，里面老的 offset 比本场的优先）。"""
    so = stream_offset(rec) if rec is not None else None
    return {**({"offset": so} if so is not None else {}), **((c or {}).get("dm_opts") or {})}


def offset_src(rec: Recording, c: dict | None) -> str:
    """这一条的时间偏移从哪来：clip = 这一条单独设的（11-22 以前的）、stream = 本场调过的、global = 设置页的全局值。"""
    if "offset" in ((c or {}).get("dm_opts") or {}):
        return "clip"
    return "stream" if stream_offset(rec) is not None else "global"


def record_opts(opts: dict) -> dict:
    """记进出片记录 params 的那份：后来加的几项（OLD_SAME）和加之前一样的不记，老的出片不算「设置变了」。"""
    return {k: v for k, v in opts.items() if not (k in OLD_SAME and v == OLD_SAME[k])}


# ---------- 取弹幕 ----------

@lru_cache(maxsize=2)
def _xml_events(path: str, mtime: float, size: int) -> tuple[list[dict], list[float]]:
    evs = parse_xml(Path(path), log=lambda s: None)
    return evs, [e["t"] for e in evs]


_xml_lock = threading.Lock()


def xml_events(x: Path) -> tuple[list[dict], list[float]] | None:
    """读一份弹幕 XML 的全部事件；读不了返回 None。录完的按修改时间、大小缓存（几个请求一起来只读一遍）；
    还在录的一直在变、这样缓存不住，改成只读新增的。"""
    try:
        if unfinished(x):
            return live_events(x)
        s = x.stat()
        with _xml_lock:
            return _xml_events(str(x), s.st_mtime, s.st_size)
    except OSError:
        return None


_fixed: dict[tuple, tuple[list[dict], list[float]]] = {}


def events(rec: Recording) -> tuple[list[dict], list[float]]:
    """这个录播文件的全部弹幕事件（按时间排好）和对应的时间列表。有 XML 读 XML（录制中的也行，按修改时间重读），
    没有就用 danmaku.json（老的没有颜色、模式，全按白色滚动画）。录播中途缺过画面的按断点换成画面时间。"""
    x = rec.xml
    got = xml_events(x) if x else None
    src = x
    if got is None:
        evs = sorted(load_json(rec.p("danmaku.json")), key=lambda e: e["t"]) if rec.has("danmaku.json") else []
        got = (evs, [e["t"] for e in evs])
        src = rec.p("danmaku.json")
    from . import dmtime

    m = dmtime.get(rec, got[0])
    if m is None:
        return got
    try:
        s = Path(src).stat()
        key = (str(src), s.st_mtime_ns, s.st_size, id(m))  # m 换了（.txt、转写变了重新量过）就重新换算
    except (OSError, TypeError):
        evs = dmtime.fix_events(rec, got[0])
        return evs, [e["t"] for e in evs]
    out = _fixed.get(key)
    if out is None:
        for k in [k for k in list(_fixed) if k[0] == key[0] or len(_fixed) > 4]:  # 同一份的旧的不留（还在录的每次都不一样）
            _fixed.pop(k, None)
        evs = dmtime.fix_events(rec, got[0])
        out = _fixed[key] = (evs, [e["t"] for e in evs])
    return out


# 夹在文字里的表情代码（「好耶[dog]」「[某某表情包_扶我下]」）：B 站显示成图，这里没有图可画，去掉。
# 录播姬没开「原始数据」时录播里没有表情标记（e["emo"]），整条都是表情的也靠这个认出来
EMOTE_CODE = re.compile(r"\[[^\[\]]{1,40}\]")


def _text(s: str) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= MAX_CHARS else s[:MAX_CHARS - 1] + "…"


def collect(rec: Recording, c: dict, st: dict | None = None) -> tuple[list[dict], Counter]:
    """这条候选成片里要画的弹幕，时间换算到成片（开头之前的是负数）、再推后 offset 秒（录播画面比弹幕晚，见开头）。
    返回（弹幕 {t, text, mode, color}, 没画的各有几条）。每一段画的是在这一段显示时（推后以后）出现的弹幕。"""
    from . import dmtime

    st = st or settings(rec.cfg, over_of(rec, c))
    off = float(st["offset"])
    # 老的偏移要加回这里晚了的秒数，出来和原来一样（之后在页面上改过偏移的记 dm_tfix，不再加）
    legacy = "offset" in (c.get("dm_opts") or {}) and not c.get("dm_tfix")
    pieces, _, _ = cut.layout(rec, c)
    hit = rules.banned_checker(rec.cfg)
    dms: list[dict] = []
    skipped: Counter = Counter()
    for n, p in enumerate(pieces):
        evs, times = events(p.rec)
        off = float(st["offset"]) + (dmtime.lag_at(p.rec, p.s) if legacy else 0.0)
        a, b = p.s + (p.lo - p.out), p.s + (p.hi - p.out)  # 这一段在成片里显示的那部分，对应录播里的时间
        lead = st["scroll_sec"] if n == 0 else 0.0
        for e in evs[bisect_left(times, a - lead - off):bisect_left(times, b - off)]:
            if e.get("k") != "dm":
                continue
            text = _text(e.get("x", ""))
            if not text:
                continue
            if e.get("emo"):
                skipped["表情弹幕"] += 1
            elif e.get("auto"):
                skipped["抽奖等自动弹幕"] += 1
            elif hit(text):
                skipped["违禁词"] += 1
            elif not (text := EMOTE_CODE.sub("", text).strip()):
                skipped["表情弹幕"] += 1
            else:
                dms.append({"t": round(e["t"] + off - p.s + p.out, 3), "text": text, "mode": e.get("m", 1), "color": e.get("col")})
    dms.sort(key=lambda d: d["t"])
    return dms, skipped



# ---------- 排弹幕 ----------

def font_size(w: int, h: int, st: dict) -> int:
    """弹幕字号：横屏 = 画面高的 4%（1080p 约 43），竖屏 = 画面宽的 5%（720 宽约 36），再乘 font_scale。"""
    base = w * 0.05 if h > w else h * 0.04
    return max(12, round(base * float(st["font_scale"])))


def lanes(w: int, h: int, st: dict) -> tuple[int, int, int]:
    """（字号, 每行高, 轨道数）：轨道从画面顶上 1.5% 往下排到弹幕区底；每行高 = 字号 × 行距（line_height，默认 1.1）。"""
    size = font_size(w, h, st)
    row = max(size, round(size * float(st.get("line_height", FALLBACK["line_height"]))))
    top = round(h * 0.015)
    return size, row, max(1, int((h * st["area"] - top) // row))


@lru_cache(maxsize=4)
def _em_k(size: int) -> float:
    """libass 把字号当成「行高」（字体的 ascent + descent），不是 em：ASS 字号 size 的字，1 em = size × 这个数（微软雅黑约 0.75）。"""
    return size / max(1, sum(sc._font(size, True).getmetrics()))


@lru_cache(maxsize=4)
def _measure(size: int):
    """量字宽：Pillow 按 em = size 量，libass 把字号当成「行高」（字体的 ascent + descent），所以要按比例缩回来。"""
    f = sc._font(size, True)
    k = _em_k(size)
    return lambda s: f.getlength(s) * k


def _outline(size: int) -> float:
    """弹幕描边粗细（ASS 的 Outline，成片像素）。"""
    return max(1.0, round(size / 22, 1))


def _x1(wd: float) -> int:
    """滚动弹幕走到哪停：整条出了左边（字宽再多 2 像素）。"""
    return -(int(wd) + 2)


def _dark(color: str | None) -> bool:
    """深色字：黑描边看不清，换白描边。"""
    if not color or len(color) != 7:
        return False
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.299 * r + 0.587 * g + 0.114 * b < 70


def layout(dms: list[dict], w: int, h: int, st: dict) -> list[dict]:
    """给弹幕排轨道。滚动的：最上面一条能放下的轨道（前一条整条进屏、留出一个字的空隙，而且到左边之前追不上它）；
    顶部的：最上面一条空着的轨道停 fixed_sec 秒。都放不下的略过。返回画得出来的，带 y、w（字宽）、end。"""
    size, row, n = lanes(w, h, st)
    top = round(h * 0.015)
    width = _measure(size)
    dur, fdur = st["scroll_sec"], st["fixed_sec"]
    gap = size * 0.8
    scroll: list[tuple | None] = [None] * n  # 每条轨道最后一条：(开始, 字宽, 速度)
    fixed = [-1e9] * n
    cap = int(st["max_onscreen"] or 0)
    ends: list[float] = []
    out = []
    for d in dms:
        t = d["t"]
        if cap:
            while ends and ends[0] <= t:
                heapq.heappop(ends)
            if len(ends) >= cap:
                continue
        span, wd = 1, width(d["text"])
        if d["mode"] == 5:
            i = next((i for i in range(n - span + 1) if all(fixed[j] <= t for j in range(i, i + span))), None)
            if i is None:
                continue
            for j in range(i, i + span):
                fixed[j] = t + fdur
            out.append({**d, "y": top + i * row, "w": wd, "end": t + fdur, "fixed": True})
        else:
            v = (w + wd) / dur
            free = lambda last: last is None or (t >= last[0] + (last[1] + gap) / last[2] and t + w / v >= last[0] + dur)  # noqa: E731
            i = next((i for i in range(n - span + 1) if all(free(scroll[j]) for j in range(i, i + span))), None)
            if i is None:
                continue
            for j in range(i, i + span):
                scroll[j] = (t, wd, v)
            out.append({**d, "y": top + i * row, "w": wd, "end": t + dur, "fixed": False})
        if cap:
            heapq.heappush(ends, out[-1]["end"])
    return out


def _esc(s: str) -> str:
    """ASS 里 { } \\ 有特殊含义，换成全角的。"""
    return s.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


def _color_tags(color: str | None) -> str:
    if not color or len(color) != 7:
        return ""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    tags = f"\\c&H{b:02X}{g:02X}{r:02X}&"
    if _dark(color):  # 深色字：黑描边看不清，换白描边
        tags += "\\3c&HFFFFFF&"
    return tags


def write_ass(placed: list[dict], path: Path, w: int, h: int, font: str, st: dict) -> None:
    """排好的弹幕写成 ASS（PlayRes = 成片尺寸）：滚动的用 \\move 从右边外面走到左边外面，顶部的 \\an8 居中定住。
    开头之前发的（t < 0）从 0 秒起、位置接着算。"""
    size, _, _ = lanes(w, h, st)
    alpha = f"{round((1 - st['opacity']) * 255):02X}"
    outline = _outline(size)
    head = f"""[Script Info]
; 弹幕版的弹幕层（asoul-cut danmaku_render.py 生成）
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: DM,{font},{size},&H{alpha}FFFFFF,&H{alpha}FFFFFF,&H{alpha}000000,&H{alpha}000000,-1,0,0,0,100,100,0,0,1,{outline:g},0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    rows = []
    for d in placed:
        a, b, y = d["t"], d["end"], d["y"]
        if b <= 0.05:
            continue
        if d.get("fixed"):
            pos = f"\\an8\\pos({w // 2},{y})"
            a = max(a, 0.0)
        else:
            x0, x1 = float(w), float(_x1(d["w"]))
            if a < 0:  # 片头之前就在飘：从 0 秒那一刻的位置接着走
                x0 += (x1 - x0) * (-a) / (b - a)
                a = 0.0
            pos = f"\\move({x0:.0f},{y},{x1:.0f},{y})"
        rows.append(f"Dialogue: 0,{_ass_ts(a)},{_ass_ts(b)},DM,,0,0,0,,{{{pos}{_color_tags(d.get('color'))}}}{_esc(d["text"])}")
    path.write_text(head + "\n".join(rows) + "\n", encoding="utf-8-sig")


# ---------- SC 卡片的位置 ----------

def panel(w: int, h: int, st: dict) -> tuple[int, int, int, int]:
    """加了弹幕时 SC 卡片排的那一列（给 sc.overlays 的 region）：（卡片宽, 左边 x, 上沿 y0, 下沿 y1）。在弹幕区下面、字幕上面：
    横屏宽 26% 到画面 86% 高，竖屏宽 60% 到 76% 高（竖屏字幕一屏两行、底边留得高）；左右看 [render.danmaku] sc_pos。"""
    portrait = h > w
    cw = max(200, int(w * (0.60 if portrait else 0.26)))
    margin = int(w * 0.02)
    x = w - cw - margin if st.get("sc_pos") == "right" else margin
    return cw, x, int(h * (st["area"] + 0.03)), int(h * (0.76 if portrait else 0.86))


# ---------- 出片时调 ----------

def prepare(rec: Recording, c: dict, out_dir: Path, name: str, size: tuple[int, int], log=print,
            opts: dict | None = None) -> dict:
    """出弹幕版前准备：写 out_dir/<name>_dm.ass。返回 {ass: 文件名或 None, stat}，stat 记在出片记录里（审核页面显示画了几条）。
    opts：这一条的弹幕设置（OPT_KEYS，None = 本场的偏移、候选的 dm_opts 叠在默认上，over_of）；关了滚动弹幕（dm）就不写弹幕层。
    SC 卡片不在这里画（sc.overlays，位置用 panel）。出错只提示、不画弹幕，不挡出片。"""
    st = settings(rec.cfg, over_of(rec, c) if opts is None else opts)
    w, h = size
    try:
        dms, skipped = collect(rec, c, st)
        placed = layout(dms, w, h, st) if st["dm"] else []
    except Exception as e:  # noqa: BLE001 — 弹幕是锦上添花，读不到也照样出片
        log(f"  弹幕没画（{e}），这一版没有弹幕")
        # 出片记录里记下没画成、为什么
        return {"ass": None, "stat": {"error": str(e)[:200]}, "overlays": []}
    ass = None
    if placed:
        ass = f"{name}_dm.ass"
        write_ass(placed, out_dir / ass, w, h, rec.cfg["render"]["font"], st)
    stat = {"dm": len(dms), "shown": len(placed), "skipped": dict(skipped)}
    if not st["dm"]:
        stat["dm_off"] = True
    why = "、".join(f"{k} {v}" for k, v in skipped.items())
    off = st["offset"]
    log(f"  弹幕版：这段 {len(dms)} 条弹幕" + (f"画了 {len(placed)} 条（排不下的略过）" if st["dm"] else "，滚动弹幕关着没画")
        + (f"，{'推后' if off > 0 else '提前'} {abs(off):g} 秒" if off else "") + (f"；没画：{why}" if why else ""))
    return {"ass": ass, "stat": stat, "overlays": []}


# ---------- 审核页面播放器上叠的弹幕----------

def overlay(rec: Recording, c: dict, size: tuple[int, int], opts: dict | None = None) -> dict:
    """审核页面播放器上叠的弹幕（播放器下面的「弹幕」开关）：和出弹幕版同一套（collect + layout，成片尺寸 size，这一条的弹幕设置），
    哪些画、排在哪一行、什么时候出来都和成片一样。开关是全局的预览、和出片加不加弹幕无关，
    所以这一条弹幕版设置里关了「画滚动弹幕」（dm）也照样画；别的几项（偏移、速度、弹幕区、行距……）照这一条的。

    页面放的是候选自己那个录播文件（rec），所以另给这个文件里的各段在成片里的位置 parts [{s, e, out}]：播放位置 t 在某段 [s, e) 里时，
    成片时间 = t - s + out，按成片时间画 items 里正在屏幕上的（跨剪辑点还在飘的、片头之前发的也和成片一样）；不在任何一段里（剪掉的、入出点外）不画。
    items 每条 {t, end, y, text, x1?, color?, dark?, fixed?}（按 t 排好）：滚动的从 x = 成片宽 匀速走到 x1（和 write_ass 的 \\move 一样），
    顶部的（fixed）居中停住；y 是这一行的上沿；dark = 深色字、描边换白色。坐标都是成片像素，页面按视频显示大小缩放；
    size 是 ASS 字号（libass 当成行高），em 是换成 CSS 的字号（见 _em_k）。"""
    st = settings(rec.cfg, over_of(rec, c) if opts is None else opts)
    w, h = size
    pieces, _, _ = cut.layout(rec, c)
    dms, skipped = collect(rec, c, st)
    placed = layout(dms, w, h, st)
    fs, _, _ = lanes(w, h, st)
    items = []
    for d in placed:
        it = {"t": round(d["t"], 3), "end": round(d["end"], 3), "y": d["y"], "text": d["text"]}
        if d.get("fixed"):
            it["fixed"] = 1
        else:
            it["x1"] = _x1(d["w"])
        if d.get("color"):
            it["color"] = d["color"]
        if _dark(d.get("color")):
            it["dark"] = 1
        items.append(it)
    return {"w": w, "h": h, "size": fs, "em": round(fs * _em_k(fs), 2), "outline": _outline(fs), "opacity": st["opacity"],
            "font": rec.cfg["render"]["font"], "offset": st["offset"],
            "span": max(float(st["scroll_sec"]), float(st["fixed_sec"])),
            "parts": [{"s": p.s, "e": p.e, "out": round(p.out, 3)} for p in pieces if p.rec.id == rec.id],
            "items": items, "total": len(dms), "shown": len(placed), "skipped": dict(skipped)}
