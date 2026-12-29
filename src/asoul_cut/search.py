"""按字幕 / 弹幕找直播里的时间点：审核页面顶栏「搜索」、看直播页面的搜索框共用这里的找法。

- 字幕：转写的句子（审核页面给的是叠了人工改字、补的句、标的说话人的，transcript.load_edited），一句命中一条。
- 弹幕：普通弹幕命中的按时间扎堆（前后隔不到 DM_GAP 秒的算一堆），一堆一条：几条、最多的几种说法、最密的那 10 秒在哪，
  「大家刷『草』的地方」一眼看出来，不会几百条一样的把列表刷满；SC 命中的一条一条列（少、而且每条都有用）。
- 跳到哪（at）：字幕往前退 TX_BACK 秒（从这句开头听）；弹幕的时间是收到的时间（已按断点换成画面时间，dmtime），比画面晚
  （观众看到、打字、发出来），往前退 delay_sec + DM_LEAD 秒，看得到让大家刷屏的那一下。
一场几万条弹幕也是几十毫秒。
- 几个词用空格隔开 = 都要有；不分大小写、全角半角（NFKC）。

按拼音找：每处命中有个档次 lv，
列表按档次排（同一档里按时间），页面按档次分开显示：
- 0 原字：字一模一样。
- 1 拼音相同：读音一样、字不一样（转写常把「乃」写成「奶」）；打的全拼对上也算这一档（jiaran → 嘉然 / 佳然）。
- 2 拼音缩写：打的拼音字母里有首字母（jran / jiar → 嘉然，zsan → 张三），要打够 ABBR_MIN 个字母；只打了一半的读音不认。
- 3 读音相近：平翘舌、前后鼻音不分（琳 / 玲、是 / 四），和 SC 比对（sc._syl）一样的规则。
读音按字查（多音字算最常用的读法 + 词组里用到过的：「行」xing / hang 都对得上，「是」的冷门读音 ti 不算），数字按中文读；按读音找的词要有 PY_MIN 个以上汉字（一个字的同音字太多，只按原字找）。
同一句 / 同一条弹幕几个词都要有，档次按最差的那个词算；标出来的位置（hl）由这里算好给页面（页面算不了拼音）。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import lru_cache

DM_GAP = 20.0      # 命中的弹幕前后隔不到这么多秒算一堆
DM_PEAK = 10.0     # 一堆里找最密的这么长一段，跳到它开头
DM_LEAD = 3.0      # 弹幕跳过去时比「最密那段的开头 − 观众延迟」再早几秒
TX_BACK = 1.0      # 字幕跳到这句开头前 1 秒
MAX_TERMS = 6
LIMITS = {"tx": 300, "dm": 150, "sc": 60}  # 每种最多给页面多少条（多了说「只列了前 N 条」）
PY_MIN = 2         # 按读音找：要找的词至少有几个汉字（一个字的同音字太多）
ABBR_MIN = 3       # 拼音字母按首字母 / 打了一半的找：至少几个字母（jr 两个字母时到处是今日、进入、加入……，只按原字找）
LEVELS = ("原字", "拼音相同", "拼音缩写", "读音相近")

_SPACE = re.compile(r"\s+")
_LETTERS = re.compile(r"[a-z]+")
_NUM = "零一二三四五六七八九"


def norm(s: str) -> str:
    """比对用：全角换半角、大写换小写、去掉空白。"""
    return _SPACE.sub("", unicodedata.normalize("NFKC", s or "").lower())


def terms_of(q: str) -> list[str]:
    """搜索框里的字 → 要都出现的几个词（空格隔开；重复的、空的去掉，最多 MAX_TERMS 个）。"""
    out: list[str] = []
    for w in _SPACE.split(unicodedata.normalize("NFKC", q or "").lower()):
        if w and w not in out:
            out.append(w)
    return out[:MAX_TERMS]


# ---------- 读音 ----------

def _is_han(ch: str) -> bool:
    return "㐀" <= ch <= "鿿" or "豈" <= ch <= "﫿" or ch == "〇"


def _toneless(p: str) -> str:
    """带声调的拼音 → 不带声调，ü 写成 v（和 pypinyin 的 Style.NORMAL 一样）。"""
    s = unicodedata.normalize("NFD", p).replace("ü", "v")
    return "".join(c for c in s if not unicodedata.combining(c))


@lru_cache(maxsize=1)
def _in_phrases() -> dict:
    """pypinyin 词组库里每个字真用到过的读音（不带声调）：多音字的冷门读音（「是」ti、「她」jie、「乃」ai、「聊」liu）
    一律算上的话「666」会对上「聊聊聊」、「乃琳」会对上「爱琳」；词组里用到过的（「行」hang、「了」liao、「还」huan）才算。第一次用 0.2 秒。"""
    from pypinyin.phrases_dict import phrases_dict

    used: dict[str, set] = {}
    for ph, pys in phrases_dict.items():
        if len(ph) != len(pys):
            continue
        for ch, rs in zip(ph, pys):
            used.setdefault(ch, set()).update(_toneless(r) for r in rs)
    return used


@lru_cache(maxsize=None)
def _rd(ch: str) -> frozenset:
    """一个字（已经 NFKC、小写）的读音：不带声调；多音字算最常用的那个 + 词组里用到过的；数字按中文读。
    没有读音的字（字母、标点）给 {"\\0" + 这个字}：按读音比的时候只和自己一样的字对得上。"""
    c = _NUM[int(ch)] if "0" <= ch <= "9" else ch
    if _is_han(c):
        from pypinyin import Style, pinyin

        r = pinyin(c, style=Style.NORMAL, heteronym=True, errors="ignore")
        full = [p for p in (r[0] if r else []) if p.isascii() and p.isalpha()]
        used = _in_phrases().get(c, ())
        got = frozenset(p for i, p in enumerate(full) if i == 0 or p in used)
        if got:
            return got
    return frozenset(("\0" + ch,))


def _fuzzy(p: str) -> str:
    """读音相近：平翘舌、前后鼻音不分（zhi → zi、ling → lin）。"""
    if p[:1] == "\0":
        return p
    if p[:2] in ("zh", "ch", "sh"):
        p = p[0] + p[2:]
    if p.endswith("ng") and len(p) > 2:
        p = p[:-1]
    return p


@lru_cache(maxsize=None)
def _fz(ch: str) -> frozenset:
    return frozenset(_fuzzy(p) for p in _rd(ch))


@lru_cache(maxsize=None)
def _heads(ch: str) -> frozenset:
    """这个字的读音的头一个字母（打拼音字母时从哪些字开始试）。"""
    return frozenset(p[0] for p in _rd(ch) if p[:1] != "\0")


def _spoken(ch: str) -> bool:
    return next(iter(_rd(ch)))[:1] != "\0"


class _Term:
    """一个要找的词：原字；够 PY_MIN 个汉字的再按读音（q 每个字的读音、qf 相近的读音）；全是字母的按拼音字母（abc）。"""

    def __init__(self, w: str):
        self.w = w
        self.abc = len(w) >= 2 and bool(_LETTERS.fullmatch(w))
        self.py = not self.abc and sum(_spoken(c) for c in w) >= PY_MIN
        self.q = [_rd(c) for c in w] if self.py else []
        self.qf = [_fz(c) for c in w] if self.py else []


class _Text:
    """一句字幕 / 一条弹幕：比对用的字（NFKC、小写、去掉空白）和它们在原文里第几个字；读音用到了才算。"""

    def __init__(self, text: str):
        ns: list[str] = []
        self.pos: list[int] = []
        for k, c in enumerate(text):
            for d in unicodedata.normalize("NFKC", c).lower():
                if not d.isspace():
                    ns.append(d)
                    self.pos.append(k)
        self.ns = "".join(ns)
        self._rs: list | None = None
        self._fs: list | None = None

    @property
    def rs(self) -> list:
        if self._rs is None:
            self._rs = [_rd(c) for c in self.ns]
        return self._rs

    @property
    def fs(self) -> list:
        if self._fs is None:
            self._fs = [_fz(c) for c in self.ns]
        return self._fs

    def spans(self, hits: list[tuple[int, int]]) -> list[list[int]]:
        """比对用的字的范围 → 原文里第几个字到第几个字（左闭右开，按字算，和页面 [...text] 一样）。"""
        return [[self.pos[s], self.pos[e - 1] + 1] for s, e in hits]


def _scan(sets: list, q: list) -> list[tuple[int, int]]:
    """按读音找：每个字的读音集合都和要找的那个字有交集。命中不重叠。"""
    m, n, out, i = len(q), len(sets), [], 0
    q0 = q[0]
    while i <= n - m:
        if not q0.isdisjoint(sets[i]) and all(not q[j].isdisjoint(sets[i + j]) for j in range(1, m)):
            out.append((i, i + m))
            i += m
        else:
            i += 1
    return out


def _abc_at(w: str, rs: list, i: int, abbr: bool) -> tuple[int, int] | None:
    """拼音字母 w 从第 i 个字开始对：每个字吃掉它的整个读音，或者（abbr）首字母（zh / ch / sh 打一个或两个字母都行）。
    不认只打了一半的读音：jiaran 会对上「江然」（jia 是 jiang 的开头）、jran 会对上「就让」（ran 是 rang 的开头）。至少两个字。
    返回（档次：1 全是整个读音 / 2 有首字母，到第几个字），对不上 None。"""
    n, L = len(rs), len(w)
    best = None
    stack, seen = [(i, 0, False)], set()
    while stack:
        j, p, cut = stack.pop()
        if p == L:
            if j - i >= 2:
                if not cut:
                    return 1, j
                best = best or (2, j)
            continue
        if j >= n or (j, p, cut) in seen:
            continue
        seen.add((j, p, cut))
        rest = w[p:]
        for r in rs[j]:
            if r[:1] == "\0":
                continue
            if rest.startswith(r):
                stack.append((j + 1, p + len(r), cut))
            if not abbr:
                continue
            for k in {1, 2 if r[:2] in ("zh", "ch", "sh") else 1}:  # 首字母
                if k < len(r) and rest.startswith(r[:k]):
                    stack.append((j + 1, p + k, True))
    return best


def _abc(w: str, tx: _Text) -> list[tuple[int, int, int]]:
    """拼音字母在这句里对上的地方：[(档次, 从, 到)]，不重叠。"""
    rs, ns, out, i = tx.rs, tx.ns, [], 0
    abbr = len(w) >= ABBR_MIN
    while i < len(rs) - 1:
        hit = _abc_at(w, rs, i, abbr) if w[0] in _heads(ns[i]) else None
        if hit:
            out.append((hit[0], i, hit[1]))
            i = hit[1]
        else:
            i += 1
    return out


def _find_term(t: _Term, tx: _Text) -> tuple[int, list[tuple[int, int]]] | None:
    """一个词在这句里最好的档次和那一档命中的位置（比对用的字的下标）。"""
    ns, w, hits, i = tx.ns, t.w, [], tx.ns.find(t.w)
    while i >= 0:
        hits.append((i, i + len(w)))
        i = ns.find(w, i + len(w))
    if hits:
        return 0, hits
    if t.py and len(ns) >= len(t.q):
        hits = _scan(tx.rs, t.q)
        if hits:
            return 1, hits
        hits = _scan(tx.fs, t.qf)
        if hits:
            return 3, hits
    elif t.abc and len(ns) >= 2:
        got = _abc(w, tx)
        if got:
            lv = min(x[0] for x in got)
            return lv, [(s, e) for v, s, e in got if v == lv]
    return None


class Query:
    """搜索框里的字：几个词都要有。find(原文) → (档次, 原文里要标出来的位置 [[从, 到], …])，没命中 None。"""

    def __init__(self, q: str | list[str]):
        self.terms = terms_of(q) if isinstance(q, str) else list(q)
        self._ts = [_Term(w) for w in self.terms]

    def __bool__(self) -> bool:
        return bool(self.terms)

    def find(self, text: str) -> tuple[int, list[list[int]]] | None:
        if not self._ts or not text:
            return None
        tx, lv, hits = _Text(text), 0, []
        for t in self._ts:
            got = _find_term(t, tx)
            if got is None:
                return None
            lv = max(lv, got[0])
            hits += got[1]
        hits.sort()
        merged: list[list[int]] = []
        for s, e in tx.spans(hits):
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return lv, merged


def match(text: str, terms: list[str]) -> bool:
    """只按原字：几个词都在这句里。"""
    if not terms:
        return False
    t = norm(text)
    return all(w in t for w in terms)


def _q(q: Query | list[str]) -> Query:
    return q if isinstance(q, Query) else Query(q)


def tx_hits(segs: list[dict], q: Query | list[str]) -> list[dict]:
    """转写里命中的句子：{k: tx, lv（档次）, t（这句开始，文件里的秒）, e, at（跳到哪）, x（原文）, hl（标哪几段）, who（成员 / 空）}。删掉的句子不算。"""
    q = _q(q)
    out = []
    for s in segs:
        x = s.get("t") or ""
        if s.get("deleted") or not x:
            continue
        got = q.find(x)
        if got is None:
            continue
        out.append({"k": "tx", "lv": got[0], "t": round(float(s["s"]), 2), "e": round(float(s["e"]), 2),
                    "at": round(max(0.0, float(s["s"]) - TX_BACK), 2), "x": x, "hl": got[1], "who": s.get("member") or ""})
    return out


def _peak(ts: list[float]) -> float:
    """排好的时间里最密的 DM_PEAK 秒从哪开始（双指针）。"""
    best, k, j = 0, 0, 0
    for i in range(len(ts)):
        while ts[i] - ts[j] > DM_PEAK:
            j += 1
        if i - j + 1 > best:
            best, k = i - j + 1, j
    return ts[k]


def dm_hits(events: list[dict], q: Query | list[str], delay: float = 6.0) -> list[dict]:
    """弹幕里命中的：普通弹幕按堆 {k: dm, lv, t（第一条）, t1（最后一条）, peak, at, n（几条）, xs（最多的几种说法 [[原文, 条数, 标哪几段]]）, who（只有一条时是谁发的）}；
    SC 一条一条 {k: sc, lv, t, at, x, hl, who, v（元）}。events 是 danmaku.event_from 那种（t 已换成画面时间、按 t 排好）。
    不同档次的分开扎堆（原字的一堆、同音的另一堆），页面按档次分开列。
    抽奖这类自动发的弹幕不算（几百条一模一样，搜什么都先冒出来）；表情弹幕也不算：字只是表情名（「[鸣潮·…表情包_哇哦~]」），
    12-11 嘉然鸣潮场搜「鸣潮」62 处里大半是它。"""
    q = _q(q)
    back = max(0.0, float(delay)) + DM_LEAD
    out: list[dict] = []
    piles: dict[int, list[dict]] = {}
    seen: dict[str, tuple | None] = {}  # 一样的弹幕很多：同一句只比一次

    def flush(lv: int) -> None:
        pile = piles.pop(lv, None)
        if not pile:
            return
        ts = [float(e["t"]) for e in pile]
        peak = _peak(ts)
        cnt = Counter(e.get("x", "") for e in pile)
        out.append({"k": "dm", "lv": lv, "t": round(ts[0], 2), "t1": round(ts[-1], 2), "peak": round(peak, 2),
                    "at": round(max(0.0, peak - back), 2), "n": len(pile),
                    "xs": [[x, n, (seen.get(x) or (0, []))[1]] for x, n in cnt.most_common(3)],
                    "who": pile[0].get("u", "") if len(pile) == 1 else ""})

    for e in events:
        k = e.get("k")
        if k not in ("dm", "sc") or e.get("auto") or e.get("emo"):
            continue
        x = e.get("x", "")
        if x not in seen:
            seen[x] = q.find(x)
        got = seen[x]
        if got is None:
            continue
        lv, t = got[0], float(e["t"])
        if k == "sc":
            out.append({"k": "sc", "lv": lv, "t": round(t, 2), "at": round(max(0.0, t - back), 2), "x": x, "hl": got[1],
                        "who": e.get("u", ""), "v": e.get("v", 0)})
            continue
        pile = piles.get(lv)
        if pile and t - float(pile[-1]["t"]) > DM_GAP:
            flush(lv)
        piles.setdefault(lv, []).append(e)
    for lv in list(piles):
        flush(lv)
    out.sort(key=lambda x: (x["lv"], x["t"]))
    return out


def trim(items: list[dict]) -> tuple[list[dict], dict, dict]:
    """按档次、再按时间排好，每种最多 LIMITS 条（先留档次高的；弹幕堆多的时候同一档留条数多的）；
    返回（留下的，每种一共几条，每档一共几处 {档次: 几处}）。"""
    total = Counter(x["k"] for x in items)
    lvn = Counter(x.get("lv", 0) for x in items)
    when = lambda x: (x.get("lv", 0), x.get("off", 0) + x["at"], x["k"])  # noqa: E731
    keep: list[dict] = []
    for k, lim in LIMITS.items():
        xs = sorted((x for x in items if x["k"] == k), key=when)
        if len(xs) > lim:
            xs = sorted(xs, key=lambda x: (x.get("lv", 0), -x.get("n", 1)))[:lim] if k == "dm" else xs[:lim]
        keep += xs
    keep.sort(key=when)
    return keep, dict(total), {str(k): v for k, v in sorted(lvn.items())}
