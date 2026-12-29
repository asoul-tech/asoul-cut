"""弹幕时间 → 画面时间：录播中途缺了几段时，后面的弹幕按段往前挪。

录播姬连的直播服务器和上级断开重连（.txt 里记「收到直播服务器发送的 onMetaData」）时，那十几二十秒的画面没录到、时间戳被接平，
弹幕 XML 却按真实时间记，所以画面越往后、弹幕比画面晚得越多（11-15 乃琳场 12 处，后半场晚了一百多秒）：热度峰值、选片、回应 SC、
读弹幕、人群、弹幕版、SC 卡片全都跟着偏，最后缺的那些秒数的弹幕还被塞进文件最后一秒（假高峰）。

怎么算每段晚了几秒（L）：
- 分界：.txt 每条记录的「视频时间」（准）。
- 大约晚几秒：(记录时间 − 开录时间) − 视频时间（11-15 实测比真的大 0～15 秒，越往后越大：记录的是重连那一刻，之后服务器补发缓存又追回一点）。
- 量准：弹幕复读主播台词（弹幕原文出现在前面某句转写里）的延迟，每段取中位数，减掉第一段的（观众打字的时间）就是这段晚了几秒。
  一段里不到 ECHO_MIN 处复读的，用 .txt 的数减掉离它最近的量过的那段「.txt 比量的大多少」。只用这台自己转的句子量
  （用别人转写的、offset 还没对准的会把转写的偏差也算进来）。
- 缺的那几秒里发的弹幕（画面里没有对应的内容）：普通弹幕不要（不进热度、不画），SC / 礼物 / 上船算到断点那里。

怎么用：读弹幕的地方（Danmaku.load、跟直播 / 审核页面现搭的 Danmaku、danmaku_render.events、sc.load、crowds）
拿到事件以后过一遍 fix_events：t 换成画面时间（原来的留在 t_raw），各处原来减的常数（delay_sec、弹幕版的推后几秒）照旧。
没有 .txt、没记过断点的录播什么都不变。算好的分段存在工作目录的 dm_time.json（.txt、转写变了重算）。

开头稳住的水平写成
  「同步基准」一行，file_lags 各条减去它。

弹幕版、审核页面、看直播的弹幕偏移（每场一个 + 全局）照旧叠在这个换算后面，手动调的不受影响。
"""

from __future__ import annotations

import re
import threading
from bisect import bisect_right
from datetime import datetime
from pathlib import Path

from .session import Recording, load_json, save_json

CACHE = "dm_time.json"
ECHO_MIN = 20       # 一段至少这么多处复读才按复读量
ECHO_WIN = 240.0    # 弹幕往前这么多秒里找它复读的那句台词
ECHO_FAR = 25.0     # 量出来的和 .txt 的差太多（复读对错了）就不信
COVER_STEP = 1800.0  # 跟直播中转写每多这么多秒重新量一次
END_SEC = 2.0       # 录完的文件最后这么几秒里的记录不算断点：下播 / 换文件时服务器在最后一刻重发 onMetaData，后面没有画面了
BEGIN_SEC = 30.0    # 刚开录这么几秒里的记录也不算：录播姬刚连上时常记两三条，算出来是负几秒（开录时间和第一帧差一点），画面没缺

_BLOCK = re.compile(r"记录时间[:：]\s*(\S+)\s+视频时间[:：]\s*(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)")
# （开头服务器一下子给的那几秒缓存不算缺；录播姬写的没有这一行，照原来算）
_BASE = re.compile(r"同步基准[:：]\s*(-?\d+(?:\.\d+)?)\s*秒")
STEPS = "dm_steps.json"
_NORM = re.compile(r"[\W_]+")
_lock = threading.Lock()
_mem: dict[str, tuple] = {}


def _ts(s: str) -> float | None:
    try:  # 录播姬写 7 位小数秒，fromisoformat 只认到 6 位
        dt = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s))
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo else None


def file_lags(src: Path | str | None, start: float) -> list[tuple[float, float]]:
    """录播姬 .txt 每条记录：(视频时间, 到这里画面大约缺了几秒 = 记录时间 − 开录时间 − 视频时间)。没有 .txt 返回 []。"""
    if not src or not start:
        return []
    try:
        text = Path(src).with_suffix(".txt").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    base = _BASE.search(text)
    b = float(base[1]) if base else 0.0
    out = []
    for when, h, m, s in _BLOCK.findall(text):
        w = _ts(when)
        v = int(h) * 3600 + int(m) * 60 + float(s)
        if w is not None and v > 1.0:
            out.append((round(v, 3), round(w - start - v - b, 3)))
    return sorted(set(out))


def _end_of(rec: Recording) -> float | None:
    """录完的文件的时长；还在跟直播的是 None（录到哪还不知道，最后一刻记的也可能是真的断点）。"""
    from . import stream

    if stream.following(rec):
        return None
    try:
        return float(rec.meta.get("duration") or 0) or None
    except (OSError, ValueError):
        return None


def inner_lags(rec: Recording, start: float | None = None) -> list[tuple[float, float]]:
    """file_lags 去掉录完的文件最后 END_SEC 秒里的和刚开录 BEGIN_SEC 秒里的
    （11-13 贝拉 5～10 秒处记了三条、−5～−2.6 秒，原来整个文件的弹幕都按 −2.6 秒推后了）。"""
    start = start or _start(rec)
    lags = file_lags(rec.src, start) if start else []
    end = _end_of(rec)
    return [x for x in lags if x[0] >= BEGIN_SEC and (end is None or x[0] < end - END_SEC)]


def _norm(s: str) -> str:
    return _NORM.sub("", s or "")


def echo_delays(events: list[dict], segs: list[dict], ahead: float = 5.0) -> list[tuple[float, float]]:
    """弹幕复读主播台词：(弹幕时间, 比那句台词晚几秒)。弹幕原文（4～20 个字）出现在它前面 ECHO_WIN 秒里某句转写里，取最近的那句。
    ahead：台词最多比弹幕晚这么多秒也算（字幕整体晚了的转写要放宽，体检查「字幕从某处起对不上」用）。"""
    segs = sorted((s for s in segs if s.get("t")), key=lambda s: s["s"])
    starts = [s["s"] for s in segs]
    texts = [_norm(s["t"]) for s in segs]
    out = []
    for e in events:
        if e.get("k") != "dm":
            continue
        k = _norm(e.get("x", ""))
        if not 4 <= len(k) <= 20:
            continue
        t = float(e["t"])
        lo, hi = bisect_right(starts, t - ECHO_WIN), bisect_right(starts, t + ahead)
        best = None
        for i in range(hi - 1, lo - 1, -1):
            if k in texts[i]:
                best = t - starts[i]
                break
        if best is not None:
            out.append((t, best))
    return out


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def build(lags: list[tuple[float, float]], delays: list[tuple[float, float]]) -> list[dict]:
    """分段：[{v0, v1（画面时间，最后一段 v1 是 null）, lag（弹幕比画面多晚几秒）, txt（.txt 算的）, n（量了几处）, how}]。"""
    vs = [0.0] + [v for v, _ in lags]
    txt = [0.0] + [l for _, l in lags]
    n = len(vs)
    samp: list[list[float]] = [[] for _ in range(n)]
    for t, d in delays:  # 先按 .txt 的数把弹幕放进各段
        for i in range(n - 1, -1, -1):
            if t >= vs[i] + txt[i]:
                if i == n - 1 or t < vs[i + 1] + txt[i]:
                    samp[i].append(d)
                break
    base = _median(samp[0]) if len(samp[0]) >= ECHO_MIN else None
    meas: list[float | None] = [0.0] + [None] * (n - 1)
    for i in range(1, n):
        if base is not None and len(samp[i]) >= ECHO_MIN:
            m = _median(samp[i]) - base
            if abs(m - txt[i]) <= ECHO_FAR:
                meas[i] = m
    good = [i for i in range(1, n) if meas[i] is not None]
    out = []
    for i in range(n):
        if i == 0:
            lag, how = 0.0, "开头"
        elif meas[i] is not None:
            lag, how = meas[i], "复读"
        elif good:
            j = min(good, key=lambda g: (abs(g - i), g))
            lag, how = txt[i] - (txt[j] - meas[j]), "断点记录（按量过的段修）"
        else:
            lag, how = txt[i], "断点记录"
        out.append({"v0": vs[i], "v1": vs[i + 1] if i + 1 < n else None, "lag": round(lag, 2), "txt": round(txt[i], 2),
                    "n": len(samp[i]), "how": how})
    return out


class TMap:
    """分段表 → 换算。fix(t)：弹幕时间 → (画面时间, 落在缺的那几秒里)；lag_at(v)：画面第 v 秒那里弹幕晚了几秒。"""

    def __init__(self, pieces: list[dict]):
        self.pieces = pieces
        self.ends = [(p["v1"] + p["lag"]) if p["v1"] is not None else float("inf") for p in pieces]
        self.v0s = [p["v0"] for p in pieces]

    def fix(self, t: float) -> tuple[float, bool]:
        i = bisect_right(self.ends, t)
        if i >= len(self.pieces):
            i = len(self.pieces) - 1
        p = self.pieces[i]
        if t < p["v0"] + p["lag"]:  # 前一段画面结束了、这一段还没开始：缺的那几秒里发的
            return p["v0"], True
        return t - p["lag"], False

    def lag_at(self, v: float) -> float:
        i = max(0, bisect_right(self.v0s, v) - 1)
        return self.pieces[i]["lag"]

    @property
    def total(self) -> float:
        return self.pieces[-1]["lag"] if self.pieces else 0.0


def _start(rec: Recording) -> float | None:
    from .stream import live_start

    try:
        return live_start(rec) or None
    except (OSError, ValueError, KeyError):
        return None


def _raw_events(rec: Recording) -> list[dict]:
    if rec.has("danmaku.json"):
        try:
            return load_json(rec.p("danmaku.json"))
        except (OSError, ValueError):
            pass
    if rec.xml:
        from .danmaku import parse_xml

        return parse_xml(rec.xml, log=lambda s: None)
    return []


def _own_segs(rec: Recording) -> tuple[list[dict], float]:
    """转写的句子（量复读用）和转写到第几秒。"""
    if not rec.has("transcript.json"):
        return [], 0.0
    try:
        t = load_json(rec.p("transcript.json"))
    except (OSError, ValueError):
        return [], 0.0
    segs = list(t.get("segments") or [])
    cover = float(t.get("covered") or 0) or max((s["e"] for s in segs), default=0.0)
    return segs, cover


def _steps(rec: Recording) -> TMap | None:
    """dmsync 量好存下的分段（dm_steps.json）；没有 / 读不了返回 None。按文件修改时间缓存在 _mem。"""
    f = rec.work / STEPS
    try:
        st = f.stat()
    except OSError:
        return None
    key = ["steps", st.st_mtime_ns, st.st_size]
    with _lock:
        hit = _mem.get(str(rec.work))
        if hit and hit[0] == key:
            return hit[1]
    try:
        pieces = [{"v0": float(p["v0"]), "v1": None if p.get("v1") is None else float(p["v1"]), "lag": float(p["lag"]),
                   "txt": float(p.get("txt", p["lag"])), "n": int(p.get("n", 0)), "how": str(p.get("how", ""))}
                  for p in load_json(f)["pieces"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not pieces:
        return None
    m = TMap(pieces)
    with _lock:
        _mem[str(rec.work)] = (key, m)
    return m


def get(rec: Recording, events: list[dict] | None = None) -> TMap | None:
    """这个录播文件的换算；没有 .txt / 没记过断点返回 None（什么都不变）。events 是没换算过的弹幕（给了就不再读）。"""
    got = _steps(rec)
    if got is not None:
        return got
    if not rec.src:
        return None
    txt = Path(rec.src).with_suffix(".txt")
    try:
        st = txt.stat()
    except OSError:
        return None
    lags = inner_lags(rec)
    if not lags:
        return None
    segs, cover = _own_segs(rec)
    key = [st.st_mtime_ns, st.st_size, int(cover // COVER_STEP), _end_of(rec) is not None]
    with _lock:
        hit = _mem.get(str(rec.work))
        if hit and hit[0] == key:
            return hit[1]
    pieces = None
    try:
        d = load_json(rec.p(CACHE)) if rec.has(CACHE) else None
        if d and d.get("key") == key:
            pieces = d["pieces"]
    except (OSError, ValueError, KeyError):
        pieces = None
    if pieces is None:
        evs = [e for e in (events if events is not None else _raw_events(rec)) if "t_raw" not in e]
        pieces = build(lags, echo_delays(evs, segs) if segs else [])
        try:
            save_json(rec.p(CACHE), {"key": key, "pieces": pieces})
        except OSError:
            pass
    m = TMap(pieces)
    with _lock:
        _mem[str(rec.work)] = (key, m)
    return m


def fix_events(rec: Recording, events: list[dict], keep_gap: bool = False) -> list[dict]:
    """弹幕事件的时间换成画面时间（返回新的列表，原来的不改；t_raw 留原来的）。缺的那几秒里发的普通弹幕去掉（keep_gap 留着、放在断点），
    SC / 礼物 / 上船都留着放在断点。已经换过的（有 t_raw）不再换。没有要换的原样返回。"""
    if not events or "t_raw" in events[0]:
        return events
    m = get(rec, events)
    if m is None:
        return events
    out = []
    for e in events:
        t, gap = m.fix(float(e["t"]))
        if gap and e.get("k") == "dm" and not keep_gap:
            continue
        out.append({**e, "t": round(t, 3), "t_raw": e["t"]})
    out.sort(key=lambda e: e["t"])
    return out


def lag_at(rec: Recording, v: float) -> float:
    """画面第 v 秒那里弹幕比画面多晚几秒（没断过是 0）。"""
    m = get(rec)
    return m.lag_at(v) if m else 0.0


def lost(rec: Recording, at: float | None = None) -> tuple[float, float]:
    """到画面第 at 秒（默认文件结尾）为止画面一共缺了大约几秒、误差几秒；没断过 (0, 0)。不读弹幕（场次归组、接文件时用，要快）：
    量过分段的（内存里 / dm_time.json）用量的数，没量过用 .txt 的（偏大最多十几秒，误差放宽）。
    两个文件之间空了多久 = 后一个开录 −（前一个开录 + 画面时长 + 前一个里缺的）。"""
    try:
        v = float(rec.duration) if at is None else at
    except (OSError, ValueError, KeyError):
        v = float("inf") if at is None else at
    got = _steps(rec)
    if got is not None:
        return got.lag_at(v), 3.0
    with _lock:
        hit = _mem.get(str(rec.work))
    if hit:
        return hit[1].lag_at(v), 3.0
    if rec.has(CACHE):
        try:
            d = load_json(rec.p(CACHE))
            st = Path(rec.src).with_suffix(".txt").stat()
            if list(d["key"][:2]) == [st.st_mtime_ns, st.st_size] and d["key"][3:4] == [_end_of(rec) is not None]:  # 老版本存的、.txt 变了的不用
                return TMap(d["pieces"]).lag_at(v), 3.0
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
    lags = [x for x in inner_lags(rec) if x[0] <= v]
    return (lags[-1][1], 15.0) if lags else (0.0, 0.0)
