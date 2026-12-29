"""转写句子增删、挪过以后的收拾：时间段的并和减、行号换算、AI 修正和话题时间线跟着换。"""

from __future__ import annotations

from .session import Recording, load_json, save_json
from .transcript import edit_key


def merge(ranges, gap: float = 0.01) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted((float(a), float(b)) for a, b in ranges if b > a):
        if out and a <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def subtract(ranges, minus) -> list[list[float]]:
    """ranges 去掉 minus 盖住的部分。"""
    out = []
    cut = merge(minus)
    for a, b in merge(ranges):
        for c, d in cut:
            if d <= a or c >= b:
                continue
            if c > a:
                out.append([a, c])
            a = max(a, d)
            if a >= b:
                break
        if a < b:
            out.append([a, b])
    return [[round(a, 3), round(b, 3)] for a, b in out if b - a > 0.05]


def covered_sec(rec: Recording, t: dict) -> float:
    """转写盖住到这个文件的第几秒：跟直播中是 covered，转写完的是整个文件。"""
    if t.get("partial") or t.get("covered"):
        return float(t.get("covered") or 0)
    try:
        return float(rec.meta.get("duration") or 0) or max((s["e"] for s in t.get("segments", [])), default=0.0)
    except (OSError, ValueError):
        return max((s["e"] for s in t.get("segments", [])), default=0.0)


def fmt_gaps(gaps) -> str:
    from .media import fmt_ts

    return "、".join(f"{fmt_ts(a)}–{fmt_ts(b)}" for a, b in gaps[:4]) + (" 等" if len(gaps) > 4 else "") + " "


def ai_before(rec: Recording, segs: list[dict]) -> dict | None:
    """挪之前 AI 修正（transcript_ai.json）还对得上转写的，返回它的内容（挪完照着改），对不上 / 没有返回 None。"""
    from . import correct

    p = rec.work / correct.FILE
    if not p.exists():
        return None
    try:
        data = load_json(p)
    except (OSError, ValueError):
        return None
    n = data.get("covered", 0)
    return data if n <= len(segs) and data.get("fp") == correct._fp(segs, n) else None


def ai_after(rec: Recording, data: dict | None, mp: dict, segs: list[dict], remap=None) -> None:
    """remap：句子增删过时老的行号 → 新的（index_map）：修到第几句跟着换，补进来的句子不算修过、也不会再修（AI 修正只往后修）。"""
    from . import correct

    if not data:
        return
    for f in data.get("fixes", []):
        k = edit_key(f["s"], f["raw"])
        if k in mp:
            f["s"] = mp[k]
    n = data.get("covered", 0)
    if remap and n > 0:
        data["covered"] = n = min(len(segs), remap(n - 1, end=True) + 1)
    data["fp"] = correct._fp(segs, n)
    save_json(rec.p(correct.FILE), data)


def topics_before(rec: Recording, segs: list[dict]) -> dict | None:
    from . import topics

    if not rec.has("topics.json"):
        return None
    try:
        st = load_json(rec.p("topics.json"))
    except (OSError, ValueError):
        return None
    return st if topics.matches(st, segs) else None


def topics_after(rec: Recording, st: dict | None, segs: list[dict], remap=None, n_before: int | None = None) -> None:
    """remap / n_before：挪过、增删过句子时按行号把话题的起止、回扣换到新的句子上（起止时间跟着句子走），见 topics.remap。"""
    from . import topics

    if st:
        if remap:
            st = topics.remap(st, remap, segs, n_before)
        else:
            st["fp"] = topics.fingerprint(segs[:st.get("done_line", -1) + 1])
        topics.save(rec, st)


def index_map(before: list[dict], after: list[dict]):
    """转写句子挪过、增删过以后，老的第 j 句现在是第几句（按是不是同一个句子对象认）：话题时间线、AI 修正按行号记的跟着换。
    返回 f(j, end=False)：这句被去掉了时 end=False（「从这句开始」）算到它后面那句，end=True（「到这句为止」）算到它前面那句。"""
    pos = {id(s): i for i, s in enumerate(after)}
    kept = [pos[id(s)] for s in before if id(s) in pos]
    tail = (max(kept) + 1) if kept else 0  # 老的最后一句后面（新补在后面的句子算还没读）
    nxt = [len(after)] * (len(before) + 1)  # 老的第 j 句往后（含）第一句还在的，现在是第几句
    for j in range(len(before) - 1, -1, -1):
        i = pos.get(id(before[j]))
        nxt[j] = i if i is not None else nxt[j + 1]

    def f(j: int, end: bool = False) -> int:
        if j < 0:
            return j
        if j >= len(before):
            return tail - 1 if end else tail
        i = pos.get(id(before[j]))
        if i is not None:
            return i
        return nxt[j] - 1 if end else nxt[j]

    return f
