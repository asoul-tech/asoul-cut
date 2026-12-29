"""录播姬弹幕 XML 解析 + 热度信号。

XML 格式见 https://rec.danmuji.org/user/danmaku/ ：
  <d p="时间,模式,字号,颜色,时间戳ms,弹幕池,uid,..." user="...">文本</d>
  <sc ts= user= uid= price= time=>文本</sc>
  <gift ts= user= uid= giftname= giftcount= raw="{json}"/>
  <guard ts= user= uid= level= count= raw="{json}"/>
时间都是相对录制开始的秒数。
"""

from __future__ import annotations

import json
import re
import threading
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .session import Recording, load_json, save_json

# 观众反应关键词，用来区分"刷屏打招呼"和"真的有梗"
REACTIONS = {
    # 名场面 / 警告 / 锐评 / 急了 / 红温：A-SOUL 切片常用来认「有节目效果」的弹幕
    "laugh": re.compile(r"哈哈|hhh|笑死|草|xswl|绷|233|乐死|蚌埠|笑不活|好好笑|名场面|警告|锐评|急了|红温", re.I),
    "cute": re.compile(r"可爱|awsl|kawaii|萌|好甜|贴贴", re.I),
    "surprise": re.compile(r"[？?]{2,}|卧槽|我草|wc|好家伙|牛|666|离谱|逆天|啊[？?]", re.I),
    "music": re.compile(r"好听|唱|🎵|♪|歌|安可", re.I),
    "moved": re.compile(r"呜呜|泪目|哭了|破防|感动|心疼|难过", re.I),
    # 跳舞（categories.dancing：几乎没说话 + 弹幕刷这些 → 歌舞·跳）；「帅」「好看」太泛（换装、打招呼都刷），不算
    "dance": re.compile(r"跳舞|舞蹈|舞担|会跳|跳得|跳的(好|真|太)|再跳|又跳|手势舞|宅舞|热舞|卡点|转圈|舞姿|舞步", re.I),
}

# 弹幕刷问号：整条只有问号（前面可以带一个「啊 / 哈 / 嗯…」「你是」），
# 单个「？」也算——它是最常见的一种（11-05 嘉然时装周 2.8 万条弹幕里 1400 条）；REACTIONS["surprise"] 只数两个以上问号，和这里分开数
QUESTION = re.compile(r"^(?:啊|哈|嗯|哦|噢|欸|诶|蛤|啥|你是|嗯哼)?[？?¿]+[？?!！。.…~～\s]*$")


def is_question(text: str) -> bool:
    return bool(QUESTION.match((text or "").strip()))


_REPEAT = re.compile(r"(.)\1{2,}")


def normalize_text(text: str) -> str:
    text = text.strip().lower()
    return _REPEAT.sub(r"\1\1\1", text)


# 代表弹幕
_PUNCT = re.compile(r"[\s\W_]+")
_SAME = re.compile(r"(.)\1+")
# 纯反应：笑、问号、感叹、666，和几个单字的梗（绷不住、寄了、典、急了、乐）
_REACT = re.compile(r"^[哈草笑啊呜嗷哇喔噢哦欸诶嘿呵嘻嗯w6？?！!。.~～…绷寄典急乐蚌哭麻]+$", re.I)
_STICKER = re.compile(r"^\[[^\]]+\]$")  # 表情弹幕 [xxx]


def _canon(text: str) -> str:
    """同一句的不同写法算一条：去掉标点空格、连着重复的字只留一个（哈哈哈 / 哈哈哈哈、？ / ？？？）。"""
    t = _PUNCT.sub("", text)
    return _SAME.sub(r"\1", t or text.strip())


def _reaction(text: str) -> bool:
    return bool(_STICKER.match(text.strip()) or _REACT.match(_PUNCT.sub("", text) or text.strip()))


def representative(texts: Counter, n: int = 6) -> list[list]:
    """代表弹幕：同一句的不同写法合成一条；纯反应（哈哈、？？、666、表情）最多留 3 条，其余位置按条数给有内容的
    （至少 2 条一样的；短的梗也算，比如「丸辣」「乃茶」）。返回 [[文字, 条数, "内容" / "反应"], ...]，有内容的在前，各自按条数排。"""
    merged: dict[str, list] = {}
    for text, k in texts.most_common():
        key = _canon(text)
        if key in merged:
            merged[key][1] += k
        else:
            merged[key] = [text, k]
    items = sorted(merged.values(), key=lambda x: -x[1])
    react = [x for x in items if _reaction(x[0])][:3]
    said = [x for x in items if not _reaction(x[0]) and x[1] >= 2][:max(0, n - len(react))]
    return [[t, k, "内容"] for t, k in said] + [[t, k, "反应"] for t, k in react]


def _gift_value(raw: str) -> float:
    """礼物价值（元）。银瓜子礼物算 0。"""
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):
        return 0.0
    if d.get("coin_type") != "gold":
        return 0.0
    total = d.get("total_coin") or d.get("price", 0) * d.get("num", 1)
    return total / 1000.0


_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _sc_extra(raw: str) -> dict:
    """SC 的 raw 里 B 站自带的配色（卡片按它画，sc.py）和发送人头像地址；没有 raw 或解析不了返回空。"""
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(d, dict):
        return {}
    c = {k: d.get(f) for k, f in (("bg", "background_color"), ("bottom", "background_bottom_color"),
                                  ("price", "background_price_color")) if _HEX.match(str(d.get(f) or ""))}
    face = ((d.get("user_info") or {}).get("face") or (((d.get("uinfo") or {}).get("base")) or {}).get("face") or "")
    out = {"c": c} if c else {}
    if isinstance(face, str) and face.startswith(("http://", "https://")):
        out["face"] = face
    return out


def _dm_extra(p: list[str], raw: str) -> dict:
    """弹幕版（danmaku_render.py）要的：m = 4 底部 / 5 顶部（滚动的不写），col = 颜色（白色不写），
    emo = 表情弹幕（B 站显示成图片，文字只是表情名；img = 那张图 [url, 宽, 高]），auto = 天选时刻 / 节奏风暴这类自动发的弹幕，
    ems = 文字里夹的小表情 {代码: [url, 宽, 高]}。
    p 是 XML 里 d 的 p 属性（时间,模式,字号,颜色,…），raw 是 B 站原始的 DANMU_MSG info（录播姬存的）。"""
    out: dict = {}
    if len(p) > 1 and p[1] in ("4", "5"):
        out["m"] = int(p[1])
    try:
        color = int(p[3]) & 0xFFFFFF if len(p) > 3 else 0xFFFFFF
    except ValueError:
        color = 0xFFFFFF
    if color != 0xFFFFFF:
        out["col"] = f"#{color:06X}"
    if raw:
        try:
            info = json.loads(raw)[0]
            if len(info) > 12 and info[12] == 1:
                out["emo"] = 1
                img = _img(info[13] if len(info) > 13 else None)
                if img:
                    out["img"] = img
            if len(info) > 9 and info[9] not in (0, None):
                out["auto"] = 1
            ems = _emots(info[15] if len(info) > 15 else None)
            if ems:
                out["ems"] = ems
        except (ValueError, TypeError, IndexError, KeyError, AttributeError):
            pass
    return out


def _img(d) -> list | None:
    """表情的图：B 站给的 {url, width, height} → [url, 宽, 高]；地址不是 http(s) 的不要。"""
    if not isinstance(d, dict):
        return None
    u = d.get("url")
    if not isinstance(u, str) or not u.startswith(("http://", "https://")):
        return None
    try:
        return [u, int(d.get("width") or 0), int(d.get("height") or 0)]
    except (TypeError, ValueError):
        return [u, 0, 0]


def _emots(d) -> dict | None:
    """弹幕文字里夹的小表情（「好耶[dog]」）：info[15].extra 里的 emots → {"[dog]": [url, 宽, 高]}；没有返回 None。
    弹幕版开了「画表情」时把这几个代码画成图。"""
    if not isinstance(d, dict) or not isinstance(d.get("extra"), str) or "emots" not in d["extra"]:
        return None
    ems = (json.loads(d["extra"]) or {}).get("emots")
    if not isinstance(ems, dict):
        return None
    out = {k: v for k, v in ((k, _img(v)) for k, v in ems.items() if isinstance(k, str) and k) if v}
    return out or None


def event_from(el: ET.Element) -> dict | None:
    """把一个 XML 元素转成事件，非弹幕类元素返回 None。"""
    tag = el.tag
    if tag == "d":
        p = el.get("p", "").split(",")
        # p 第 7 项是发送人 UID（人群弹幕 crowds.py 按它认名单里的人）；录播姬没登录 B 站时是 0，不写
        uid = p[6].strip() if len(p) > 6 and p[6].strip() not in ("", "0") else ""
        try:
            return {"t": float(p[0]), "k": "dm", "x": el.text or "", "u": el.get("user", ""), **({"uid": uid} if uid else {}),
                    **_dm_extra(p, el.get("raw", ""))}
        except (ValueError, IndexError):
            return None
    if tag == "sc":
        try:
            dur = int(float(el.get("time") or 0))
        except ValueError:
            dur = 0
        # uid、停留秒数（time）、配色和头像给 SC 联动用（sc.py）；
        return {
            "t": float(el.get("ts", 0)), "k": "sc", "x": el.text or "", "u": el.get("user", ""),
            "v": float(el.get("price", 0)), "uid": el.get("uid", ""), "dur": dur, **_sc_extra(el.get("raw", "")),
        }
    if tag == "gift":
        return {
            "t": float(el.get("ts", 0)), "k": "gift", "x": el.get("giftname", ""), "u": el.get("user", ""),
            "n": int(el.get("giftcount", 1)), "v": _gift_value(el.get("raw", "")),
        }
    if tag == "guard":
        try:
            v = json.loads(el.get("raw", "{}")).get("price", 0) / 1000.0
        except ValueError:
            v = 0.0
        return {
            "t": float(el.get("ts", 0)), "k": "guard", "x": f"上船 level={el.get('level')}",
            "u": el.get("user", ""), "v": v,
        }
    return None


def parse_xml(path: Path, log=print) -> list[dict]:
    """整份解析录播姬的弹幕 XML。录播姬被强退、断电时 XML 没有闭合，中间也可能坏几行：整份解析失败就退回按行读
    （和实时模式的 XmlTail 一样，跨行的 SC 会丢几条），不让一份坏弹幕挡住整条流水线。"""
    events: list[dict] = []
    try:
        for _, el in ET.iterparse(path, events=("end",)):
            if el.tag in ("d", "sc", "gift", "guard"):
                e = event_from(el)
                if e:
                    events.append(e)
                el.clear()
    except ET.ParseError as err:
        events = list(XmlTail(path).poll())
        log(f"  弹幕 XML 不完整（{err}），改成按行读：读到 {len(events)} 条")
    events.sort(key=lambda e: e["t"])
    return events


class XmlTail:
    """增量读取录播姬正在写的弹幕 XML（未闭合）：每个元素占一行，按行解析新增部分。"""

    _PREFIXES = ("<d ", "<sc ", "<gift ", "<guard ")

    def __init__(self, path: Path):
        self.path = path
        self.pos = 0
        self.rest = b""
        self.events: list[dict] = []

    def poll(self) -> list[dict]:
        if not self.path.exists():
            return self.events
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
        self.pos += len(data)
        lines = (self.rest + data).split(b"\n")
        self.rest = lines.pop()
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").strip().lstrip("﻿")
            if not line.startswith(self._PREFIXES):
                continue
            try:
                e = event_from(ET.fromstring(line))
            except ET.ParseError:
                continue
            if e:
                self.events.append(e)
        self.events.sort(key=lambda e: e["t"])
        return self.events


def unfinished(path: Path) -> bool:
    """弹幕 XML 还没写完（正在录，或者录到一半断电、被强退）：结尾没有 </i>。只看最后几十个字节。"""
    with open(path, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - 64))
        return b"</i>" not in f.read()


class _Live:
    """一份还在写的弹幕 XML 读到哪了（live_events 用）。"""

    def __init__(self, path: Path):
        self.lock = threading.Lock()
        self.tail = XmlTail(path)
        self.out: tuple[list[dict], list[float]] = ([], [])


_live: dict[str, _Live] = {}
_live_lock = threading.Lock()


def live_events(path: Path) -> tuple[list[dict], list[float]]:
    """正在写的弹幕 XML 到现在为止的全部事件（按时间排好）和对应的时间列表：同一个进程里只有第一次从头读，之后只读新增的。
    几个请求一起来时排队等同一份，不各读各的。返回的列表之后不会再变（有新弹幕时换新的列表），别改它。"""
    path = Path(path)
    with _live_lock:
        h = _live.pop(str(path), None) or _Live(path)
        _live[str(path)] = h  # 挪到最后；只留最近用过的几份
        while len(_live) > 3:
            _live.pop(next(iter(_live)))
    with h.lock:
        if path.exists() and path.stat().st_size < h.tail.pos:  # 变短了：不是原来那份了，从头读
            h.tail = XmlTail(path)
            h.out = ([], [])
        evs = h.tail.poll()
        if len(evs) != len(h.out[0]):
            h.out = (list(evs), [e["t"] for e in evs])
        return h.out


def run_parse(rec: Recording, force: bool = False, log=print) -> Path:
    out = rec.p("danmaku.json")
    if out.exists() and not force:
        return out
    if not rec.xml:
        save_json(out, [])
        return out
    events = parse_xml(rec.xml, log)
    save_json(out, events)
    return out


def _conv_same(x: np.ndarray, k: np.ndarray) -> np.ndarray:
    """同 np.convolve(mode="same")，但结果长度总是 len(x)：核比数组长时 numpy 返回核的长度，
    不到 15 秒的录播文件（断流重连切出来的小段）会和别的数组对不上。"""
    full = np.convolve(x, k)
    lo = (len(k) - 1) // 2
    return full[lo:lo + len(x)]


def _moving_avg(x: np.ndarray, w: int) -> np.ndarray:
    if w <= 1:
        return x.astype(float)
    k = np.ones(w) / w
    return _conv_same(x, k)


@dataclass
class Danmaku:
    events: list[dict]
    duration: float
    cfg: dict
    xml: Path | None = None
    rec: Recording | None = None  # load 时带上：人群弹幕回头读 XML 时一样按断点换成画面时间（dmtime.py）
    dm: np.ndarray = field(init=False)
    money: np.ndarray = field(init=False)
    reactions: dict[str, np.ndarray] = field(init=False)
    heat: np.ndarray = field(init=False)  # 相对基线的热度倍数（已校正观众延迟）
    q: np.ndarray = field(init=False)  # 每秒几条问号弹幕（is_question）
    q_win: np.ndarray = field(init=False)  # 以这一秒为中心 question_win 秒里的问号弹幕条数
    q_flood: np.ndarray = field(init=False)  # 这一秒算不算「刷问号」（见 _questions）

    def __post_init__(self):
        c = self.cfg["danmaku"]
        delay = c["delay_sec"]
        self._times = np.array([e["t"] for e in self.events])
        n = int(self.duration) + 2
        self.dm = np.zeros(n)
        self.money = np.zeros(n)
        self.q = np.zeros(n)
        self.reactions = {k: np.zeros(n) for k in REACTIONS}
        for e in self.events:
            # 比画面晚到文件结尾以后的不算；
            # 跟直播中 duration 是转写到的位置，后面的下一次再算
            if e["t"] - delay > n - 1:
                continue
            i = int(max(e["t"] - delay, 0))
            if e["k"] == "dm":
                self.dm[i] += 1
                for k, rx in REACTIONS.items():
                    if rx.search(e["x"]):
                        self.reactions[k][i] += 1
                if is_question(e["x"]):
                    self.q[i] += 1
            else:
                self.money[i] += e.get("v", 0.0)
        self._questions()

        smooth = _moving_avg(self.dm, c["smooth_sec"])
        # 基线：10 秒一格，滑动中位数，避免整场人气起落把峰值淹没
        step = 10
        coarse = smooth[: len(smooth) // step * step].reshape(-1, step).mean(axis=1)
        if not len(coarse):  # 不到 10 秒的小文件：一格都凑不满，整段算一格
            coarse = np.array([smooth.mean()])
        half = max(1, c["baseline_sec"] // step // 2)
        padded = np.pad(coarse, half, mode="edge")
        base_coarse = np.array([np.median(padded[i : i + 2 * half + 1]) for i in range(len(coarse))])
        base = np.repeat(base_coarse, step)
        base = np.pad(base, (0, n - len(base)), mode="edge") if len(base) < n else base[:n]
        floor = max(smooth.mean() * 0.3, 0.05)
        self.heat = smooth / np.maximum(base, floor)

    def _questions(self) -> None:
        """刷问号：question_win（10）秒里问号弹幕 ≥ question_min（10）条、是附近（前后 baseline_sec / 2）平常的 question_ratio（5）倍以上、
        占这几秒弹幕的 question_share（30%）以上。
        嘉然时装周 12 处里大多是换装、离谱发言（「我的天眼在后背的脊椎上」），有 2 处 AI 一条都没切到。"""
        c = self.cfg["danmaku"]
        n = len(self.q)
        k = np.ones(max(1, int(c.get("question_win", 10))))
        self.q_win = _conv_same(self.q, k)
        allw = _conv_same(self.dm, k)
        step = 10  # 基线：每 10 秒取一个点，前后各 baseline_sec / 2 的中位数（同热度）
        pts = self.q_win[::step]
        half = max(1, c["baseline_sec"] // step // 2)
        padded = np.pad(pts, half, mode="edge")
        base = np.repeat(np.array([np.median(padded[i:i + 2 * half + 1]) for i in range(len(pts))]), step)[:n]
        if len(base) < n:
            base = np.pad(base, (0, n - len(base)), mode="edge")
        self.q_flood = ((self.q_win >= c.get("question_min", 10))
                        & (self.q_win >= c.get("question_ratio", 5) * np.maximum(base, 1))
                        & (self.q_win >= c.get("question_share", 0.3) * np.maximum(allw, 1)))

    def question_floods(self, t0: float = 0, t1: float | None = None) -> list[dict]:
        """刷问号的地方 [{start, end, t（最多的那一秒）, n（那几秒几条）}]，按时间；隔不到 30 秒的算一处。时间是画面时间（已减延迟）。"""
        lo = int(max(t0, 0))
        hi = int(min(len(self.q) if t1 is None else t1, len(self.q)))
        out: list[dict] = []
        for i in np.flatnonzero(self.q_flood[lo:hi]) + lo:
            v = int(self.q_win[i])
            if out and i - out[-1]["end"] <= 30:
                f = out[-1]
                f["end"] = int(i)
                if v > f["n"]:
                    f["t"], f["n"] = int(i), v
            else:
                out.append({"start": int(i), "end": int(i), "t": int(i), "n": v})
        return out

    @classmethod
    def load(cls, rec: Recording) -> "Danmaku":
        """danmaku.json 里存的是 XML 里的原时间；录播中途缺过画面的按断点换成画面时间（dmtime.fix_events）。"""
        from .dmtime import fix_events

        return cls(fix_events(rec, load_json(rec.p("danmaku.json"))), rec.meta["duration"], rec.cfg, xml=rec.xml, rec=rec)

    def peaks(self, min_ratio: float = 1.8) -> list[tuple[int, float]]:
        """热度峰值 [(秒, 倍数)]，按倍数降序，彼此间隔至少 peak_min_gap_sec。"""
        gap = self.cfg["danmaku"]["peak_min_gap_sec"]
        h = self.heat
        idx = np.where((h[1:-1] >= h[:-2]) & (h[1:-1] >= h[2:]) & (h[1:-1] >= min_ratio))[0] + 1
        chosen: list[tuple[int, float]] = []
        for i in sorted(idx, key=lambda i: -h[i]):
            if all(abs(i - j) >= gap for j, _ in chosen):
                chosen.append((int(i), float(h[i])))
        return chosen

    def window(self, t0: float, t1: float, top_n: int = 8) -> dict:
        """一个时间窗内的弹幕概况，喂给 LLM 用。时间按画面时间（已减延迟）。"""
        delay = self.cfg["danmaku"]["delay_sec"]
        a, b = int(max(t0, 0)), int(max(min(t1, len(self.dm) - 1), 0))
        texts = Counter()
        scs = []
        lo, hi = np.searchsorted(self._times, [t0 + delay, t1 + delay])
        for e in self.events[lo:hi]:
            if e["k"] == "dm":
                texts[normalize_text(e["x"])] += 1
            elif e["k"] == "sc":
                scs.append(f"¥{e['v']:.0f} {e['x']}")
        seg = slice(a, b + 1)
        return {
            "count": int(self.dm[seg].sum()),
            "peak_heat": float(self.heat[seg].max()) if b >= a else 0.0,
            "question": int(self.q[seg].sum()),  # 问号弹幕几条
            "q_peak": int(self.q_win[seg].max()) if b >= a else 0,  # 最多的那 10 秒里几条
            "q_flood": bool(self.q_flood[seg].any()) if b >= a else False,  # 这段里有没有刷问号
            "money": float(self.money[seg].sum()),
            "reactions": {k: int(v[seg].sum()) for k, v in self.reactions.items()},
            "top": texts.most_common(top_n),
            "rep": representative(texts),  # 代表弹幕：反应和有内容的都有（起标题、审核页面用；打分照旧按 top）
            "sc": scs[:5],
        }

    def heat_line(self, t0: float, t1: float, step: int = 30) -> list[tuple[int, float, str]]:
        """每 step 秒一个点：(秒, 热度倍数, 最多的弹幕)，供 LLM 对齐用。"""
        out = []
        for s in range(int(t0), int(t1), step):
            w = self.window(s, s + step, top_n=1)
            top = w["top"][0][0] if w["top"] else ""
            out.append((s, float(self.heat[s : s + step].max()) if s < len(self.heat) else 0.0, top))
        return out
