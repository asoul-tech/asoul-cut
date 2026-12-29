"""弹幕和画面对不上：录播中途悄悄缺了一段。量出来存工作目录的 dm_steps.json，dmtime 换算弹幕时只用它。

12-12 嘉然 2K 那个文件：B 站服务器 6 次各扔掉约 48 秒画面、时间戳却接着编，录播和 .txt 里一点痕迹都没有，弹幕（按收到的时间记）
往后每一跳多晚 48 秒，后半段晚了四分半；每场一个的弹幕偏移只能整体挪，修不了这种台阶。
量出来的 d =「到画面这里，弹幕比画面多晚几秒」：

- 联动场（refs）：几个人在各自直播间连麦，同一句话两边录播都有。拿这个文件的转写对别人那几个文件的转写（一样的句子、REF_MIN 个字以上，
  绝对时间 ±REF_WIN 秒里最近的那句），d =「别人那边这句的绝对时间 − 这边按画面算的绝对时间」（别人那边自己缺过的先按它的换算挪回来），
  每对上一句一个点。12-12 实测两次跳之间纹丝不动（±0.2 秒），台阶位置准到对上的相邻两句之间。
- 单播（vocab）：主播说过的词，观众过几秒会在弹幕里说到（不用一字不差复读，单是复读 12-12 那个文件两小时只有几十处）。
  每 VOCAB_W 秒画面算一次：这段里每句台词的「少见的双字词」（弹幕里超过 VOCAB_RARE 都有的哈哈、主播名不要），往后错开 s 秒的 VOCAB_TYPE 秒里
  有没有弹幕说到它（按词在弹幕里多少见加权），哪个 s 得分最高（比平均高 VOCAB_Z 个标准差以上才信）就是这一段的 d（含观众打字的几秒）。
  12-12 量出 34 → 84 → 132 → 180 → 230 → 275，联动对齐的是 30 → 78 → 127 → 175 → 224 → 272，差的就是打字那几秒；正常文件量出来是 0～6 秒。
  一段 8 分钟，台阶先粗定在两段之间，再按每句台词细找（refine：分界前的句子按前一个水平、后面的按后一个水平，得分最高的地方）。
- 找台阶（steps）：按画面时间排好的 (v, d)，先扔掉和前后邻居差太多的，再从头走：和当前这段的水平差超过 tol、后面连着 k 个都在新的水平上，
  就从这里分一段，相邻两段一样高的并起来。
- 零点（lag = d − 零点）：开头那段在正常范围里（离 normal 不到 NORMAL_TOL 秒）就拿它当零点，和 dmtime 一样开头算 0、正常文件不变；
  开头就已经缺了（12-12 那个文件开录 15 秒就被扔了一次）按 normal 算（联动 0：和别人的一样；单播 VOCAB_NORMAL：观众打字的那几秒），
  不然整个文件会比同一场别的文件多挪那么多。

命令行 asoul-cut dmsync：量了先列出来，--save 才存；--clear 删掉（回到按 .txt 算）。
"""

from __future__ import annotations

import math
import re
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

import numpy as np

from . import dmtime
from .config import resolve_path
from .session import Recording, load_json, save_json

REF_MIN = 6          # 联动对句子：去掉标点后至少几个字（短的「哈哈哈」到处都是）
REF_WIN = 900.0      # 绝对时间差这么多秒以内才算同一句
REF_TOL, REF_K = 5.0, 4
VOCAB_W, VOCAB_STEP = 480.0, 120.0  # 每 8 分钟画面算一次，隔 2 分钟算一次
VOCAB_MIN, VOCAB_MAX, VOCAB_RES = -30, 900, 2  # 试的错开秒数
VOCAB_TYPE = 15.0    # 说完以后这么多秒里弹幕说到这个词都算（打字要几秒）
VOCAB_RARE = 0.01    # 弹幕里超过这么多比例都有的词不要
VOCAB_Z = 4.0
VOCAB_TOL, VOCAB_K = 20.0, 3
VOCAB_NORMAL = 4.0   # 正常文件量出来的 d（观众打字的几秒；11 月以来 30 个文件中位数 0～6 秒）
NORMAL_TOL = 15.0
_NORM = re.compile(r"[\W_]+")
_HAN = re.compile(r"[^一-鿿A-Za-z0-9]+")


def open_any(cfg: dict, s: str) -> Recording:
    """录播文件路径，或者工作目录名（房间号-日期-时间）/ 工作目录路径。"""
    p = Path(s)
    if p.is_file():
        return Recording.open(cfg, p)
    for w in (p, resolve_path(cfg["paths"]["work_dir"]) / s):
        if (w / "meta.json").exists():
            return Recording.from_work(cfg, w)
    raise FileNotFoundError(f"找不到 {s}：给录播文件的路径，或者工作目录名（房间号-日期-时间）")


def _segs(rec: Recording) -> list[dict]:
    if not rec.has("transcript.json"):
        return []
    return [s for s in load_json(rec.p("transcript.json")).get("segments") or [] if s.get("t")]


def _start(rec: Recording) -> float:
    st = dmtime._start(rec)
    if not st:
        raise ValueError(f"{rec.id}：读不到开录时间")
    return st


# ---------------------------------------------------------------- 联动：对别人的转写

def ref_points(rec: Recording, refs: list[Recording]) -> list[tuple[float, float]]:
    """(这边的画面时间, d)，每对上一句一个点。"""
    by: dict[str, list[float]] = {}
    for r in refs:
        r0 = _start(r)
        m = dmtime.get(r)  # 别人那边自己缺过的：内容实际发生在 开录 + 画面时间 + 那里缺的
        for s in _segs(r):
            k = _NORM.sub("", s["t"])
            if len(k) >= REF_MIN:
                v = float(s["s"])
                by.setdefault(k, []).append(r0 + v + (m.lag_at(v) if m else 0.0))
    s0 = _start(rec)
    out = []
    for s in _segs(rec):
        k = _NORM.sub("", s["t"])
        if len(k) < REF_MIN or k not in by:
            continue
        a = s0 + float(s["s"])
        near = min(by[k], key=lambda b: abs(b - a))
        if abs(near - a) <= REF_WIN:
            out.append((float(s["s"]), near - a))
    return out


# ---------------------------------------------------------------- 单播：台词里的词和弹幕里的词

def _grams(s: str) -> set[str]:
    s = _HAN.sub("", (s or "").lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


class Vocab:
    """一个录播文件的台词和弹幕，按双字词建好索引。"""

    def __init__(self, rec: Recording):
        segs, _ = dmtime._own_segs(rec)  # 只用这台自己转的（用别人转写的 offset 没对准会把偏差也算进来，同 dmtime）
        evs = [e for e in dmtime._raw_events(rec)
               if e.get("k") == "dm" and not e.get("auto") and not e.get("emo") and "t_raw" not in e]
        self.n = len(evs)
        times: dict[str, list[float]] = defaultdict(list)
        df: Counter = Counter()
        for e in evs:
            g = _grams(e.get("x", ""))
            for x in g:
                times[x].append(float(e["t"]))
            df.update(g)
        self.dm = {x: np.array(sorted(ts)) for x, ts in times.items()}
        n = max(self.n, 1)
        rare = {x for x, c in df.items() if c < n * VOCAB_RARE}
        self.lines: list[tuple[float, list[tuple[str, float]]]] = []
        for s in sorted(segs, key=lambda s: s["s"]):
            ws = [(x, math.log(n / (1 + df[x]))) for x in _grams(s["t"]) if x in rare]
            if ws:
                self.lines.append((float(s["s"]), ws))
        self.starts = [t for t, _ in self.lines]
        self.end = max((float(s["e"]) for s in segs), default=0.0)
        self.shifts = np.arange(VOCAB_MIN, VOCAB_MAX, VOCAB_RES, dtype=float)

    def line_scores(self, i: int) -> np.ndarray:
        """第 i 句台词在每个错开秒数上的得分：错开 s 秒的 VOCAB_TYPE 秒里有弹幕说到它的词，加这个词的分量。"""
        t, ws = self.lines[i]
        sc = np.zeros(len(self.shifts))
        for x, w in ws:
            ts = self.dm[x]
            rel = ts[(ts >= t + VOCAB_MIN) & (ts < t + VOCAB_MAX + VOCAB_TYPE)] - t
            if not len(rel):
                continue
            hit = np.zeros(len(self.shifts), dtype=bool)
            for r in rel:
                hit[np.searchsorted(self.shifts, r - VOCAB_TYPE):np.searchsorted(self.shifts, r, side="right")] = True
            sc += w * hit
        return sc

    def at(self, i: int, s: float) -> float:
        """第 i 句台词在错开 s 秒时的得分（细找台阶用）。"""
        t, ws = self.lines[i]
        out = 0.0
        for x, w in ws:
            ts = self.dm[x]
            j = bisect_left(ts, t + s)
            if j < len(ts) and ts[j] <= t + s + VOCAB_TYPE:
                out += w
        return out

    def points(self) -> list[tuple[float, float]]:
        """每 VOCAB_STEP 秒一个 (这段画面的中间, d)，得分不够突出的不要。"""
        out = []
        for a in np.arange(0, max(self.end - VOCAB_W / 2, 1), VOCAB_STEP):
            i, j = bisect_left(self.starts, a), bisect_left(self.starts, a + VOCAB_W)
            if j - i < 5:
                continue
            sc = sum(self.line_scores(k) for k in range(i, j))
            if sc.max() <= 0:
                continue
            z = (sc.max() - sc.mean()) / (sc.std() + 1e-9)
            if z >= VOCAB_Z:
                out.append((float(a + VOCAB_W / 2), float(self.shifts[int(sc.argmax())])))
        return out

    def refine(self, lo: float, hi: float, a: float, b: float) -> float | None:
        """画面 lo～hi 之间水平从 a 变到 b：按每句台词细找在哪变的（前面按 a、后面按 b 得分最高的分界）。句子太少返回 None。"""
        i, j = bisect_left(self.starts, lo), bisect_left(self.starts, hi)
        if j - i < 2:
            return None
        sa = [self.at(k, a) for k in range(i, j)]
        sb = [self.at(k, b) for k in range(i, j)]
        best, cut = -1.0, i
        left, right = 0.0, sum(sb)
        for k in range(i, j + 1):
            if left + right > best:
                best, cut = left + right, k
            if k < j:
                left += sa[k - i]
                right -= sb[k - i]
        if cut <= i:
            return self.starts[i]
        if cut >= j:
            return self.starts[j - 1]
        return round((self.starts[cut - 1] + self.starts[cut]) / 2, 2)


# ---------------------------------------------------------------- 找台阶

def steps(points: list[tuple[float, float]], tol: float, k: int, how: str, normal: float = 0.0) -> list[dict]:
    """(v, d) → 分段 [{v0, v1, lag, txt, n, how}]（dmtime 的格式），lag = d − 零点（见开头）。点太少返回 []。"""
    pts = sorted(points)
    clean = []
    for i, (v, d) in enumerate(pts):  # 和前后各 4 个的中位数差太多的是对错的
        nb = [x for _, x in pts[max(0, i - 4):i + 5]]
        if abs(d - median(nb)) <= tol:
            clean.append((v, d))
    if len(clean) < k:
        return []
    groups: list[list[tuple[float, float]]] = [[clean[0]]]
    i = 1
    while i < len(clean):
        d = clean[i][1]
        cur = median(x for _, x in groups[-1][-15:])
        if abs(d - cur) > tol:
            nxt = clean[i:i + k]
            lvl = median(x for _, x in nxt)
            if len(nxt) < k or any(abs(x - lvl) > tol for _, x in nxt) or abs(lvl - cur) <= tol:
                i += 1  # 零星一个对不上的：跳过
                continue
            groups.append([])
        groups[-1].append(clean[i])
        i += 1
    merged: list[tuple[list, float]] = []
    for g in groups:  # 相邻两段其实一样高（中间零星的被跳过了）：并起来
        lv = median(x for _, x in g)
        if merged and abs(lv - merged[-1][1]) <= tol:
            g = merged[-1][0] + g
            merged[-1] = (g, median(x for _, x in g))
        else:
            merged.append((g, lv))
    first = merged[0][1]
    base = first if abs(first - normal) <= NORMAL_TOL else normal
    out = []
    for j, (g, lv) in enumerate(merged):
        v0 = 0.0 if j == 0 else round((merged[j - 1][0][-1][0] + g[0][0]) / 2, 2)  # 前一段最后一个点和这段第一个点中间
        out.append({"v0": v0, "v1": None, "lag": round(lv - base, 2), "txt": round(lv - base, 2), "n": len(g), "how": how,
                    "_lo": merged[j - 1][0][-1][0] if j else 0.0, "_hi": g[0][0], "_d": lv})
    return out


def _finish(out: list[dict]) -> list[dict]:
    for a, b in zip(out, out[1:]):
        a["v1"] = b["v0"]
    return [{k: v for k, v in p.items() if not k.startswith("_")} for p in out]


def measure(rec: Recording, refs: list[Recording] | None = None) -> tuple[list[dict], str, int]:
    """给了 refs 按联动对，没给按台词和弹幕里的词。返回（分段, 怎么量的, 用了几个点）。"""
    if refs:
        pts = ref_points(rec, refs)
        return _finish(steps(pts, REF_TOL, REF_K, "联动对齐", normal=0.0)), "联动对齐", len(pts)
    vc = Vocab(rec)
    pts = vc.points()
    out = steps(pts, VOCAB_TOL, VOCAB_K, "台词和弹幕对词", normal=VOCAB_NORMAL)
    for j in range(1, len(out)):  # 台阶粗定在两段中间，按每句台词细找
        lo = max(out[j]["_lo"] - VOCAB_W / 2, out[j - 1]["v0"])  # 还在前一个水平的最后一段、到了新水平的第一段，各往外半段
        hi = out[j]["_hi"] + VOCAB_W / 2
        if j + 1 < len(out):
            hi = min(hi, out[j + 1]["_lo"])
        got = vc.refine(lo, hi, out[j - 1]["_d"], out[j]["_d"])
        if got is not None:
            out[j]["v0"] = got
    return _finish(out), "台词和弹幕对词", len(pts)


def save(rec: Recording, pieces: list[dict], how: str, refs: list[Recording] | None = None, n: int = 0) -> Path:
    p = rec.p(dmtime.STEPS)
    save_json(p, {"how": how, "made": round(time.time()), "refs": [r.id for r in refs or []], "points": n, "pieces": pieces})
    return p


def clear(rec: Recording) -> bool:
    p = rec.work / dmtime.STEPS
    if p.exists():
        p.unlink()
        return True
    return False
