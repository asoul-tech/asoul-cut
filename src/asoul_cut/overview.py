"""候选在整场时间轴上的分布总览（审核页面顶上那一条、话题时间轴的候选轨道）：泳道分配、整场的弹幕热度。

"
"""

from __future__ import annotations

import math


def lanes(spans: list[tuple[float, float]], gap: float = 0.0) -> list[int]:
    """给每个时间段分一条泳道（行号从 0 起），重叠的不在同一行；按开始时间贪心地放进第一条空出来的行，
    行数就是同一时刻最多叠了几个（区间图着色，贪心是最少的）。前一个结束 + gap 之后开始的才算不重叠（首尾相接可以同一行）。
    返回的顺序和传进来的一样。"""
    order = sorted(range(len(spans)), key=lambda i: (spans[i][0], spans[i][1]))
    ends: list[float] = []  # 每条泳道最后一个的结束时间
    out = [0] * len(spans)
    for i in order:
        s, e = spans[i]
        k = next((k for k, t in enumerate(ends) if t + gap <= s), None)
        if k is None:
            k = len(ends)
            ends.append(e)
        else:
            ends[k] = e
        out[i] = k
    return out


def assign(cands: list[dict], offsets: dict[str, float]) -> None:
    """给一场直播的候选（审核接口 /api/streams 那份，带 rid / offset）标上泳道 lane。时间按开播后算，
    多段的按第一段开头到最后一段结尾（跨文件的段按它那个文件的 offset 换算）。落选的排在没落选的后面：
    不显示落选的时候，没落选的那几行不会因为它们空出洞来。"""
    def span(c):
        ps = c.get("parts") or [{"s": c["start"], "e": c["end"]}]
        ts = [(offsets.get(p.get("rid") or c["rid"], c.get("offset", 0)) + float(p["s"]),
               offsets.get(p.get("rid") or c["rid"], c.get("offset", 0)) + float(p["e"])) for p in ps]
        return min(a for a, _ in ts), max(b for _, b in ts)

    main = [c for c in cands if not c.get("dropped")]
    rest = [c for c in cands if c.get("dropped")]
    for c, k in zip(main, lanes([span(c) for c in main], gap=0.5)):
        c["lane"] = k
    # 落选的接着往下放：先试没落选的那几行里空着的地方，放不下再开新行
    used = {}
    for c in main:
        used.setdefault(c["lane"], []).append(span(c))
    n = max(used, default=-1) + 1
    for c in sorted(rest, key=span):
        s, e = span(c)
        k = next((k for k in range(n) if all(e + 0.5 <= a or b + 0.5 <= s for a, b in used.get(k, []))), None)
        if k is None:
            k = n
            n += 1
        used.setdefault(k, []).append((s, e))
        c["lane"] = k


def stream_heat(group: list[tuple], load_dm, points: int = 1500) -> dict:
    """整场的弹幕热度（几个录播文件按开播后的时间接起来），每 step 秒取最大值，最多 points 个点；没录到的地方是 None。
    group 是 stream.group_of 的 [(录播, 开始时间)]，load_dm(录播) 返回 Danmaku（没有弹幕返回 None）。"""
    t0 = group[0][1]
    last, tl = group[-1]
    total = max(tl - t0 + last.duration, 1.0)
    step = max(1, math.ceil(total / points))
    out: list[float | None] = [None] * math.ceil(total / step)
    for r, t in group:
        dm = load_dm(r)
        if dm is None:
            continue
        off = t - t0
        h = dm.heat
        for i in range(len(out)):
            a, b = int(i * step - off), int((i + 1) * step - off)
            if b <= 0 or a >= len(h):
                continue
            seg = h[max(a, 0):min(b, len(h))]
            if len(seg):
                v = float(seg.max())
                out[i] = round(v if out[i] is None else max(out[i], v), 2)
    return {"step": step, "duration": round(total, 2), "heat": out}
