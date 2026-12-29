"""转写里的句子挪了时间以后，照着转写时间算出来的东西跟着挪。

用别人传的转写时字幕和声音差了 38 秒，AI 是照着没对准的字挑的片段；分段 offset 把字幕对准以后，
原来只挪转写、人工改字、AI 修正、话题，候选的起止不动，50 秒的片段里大半字幕跑到片段外面，画面也是 38 秒以前的。

挪什么（Shift：每句「老的起止 → 挪了几秒」，某个时间点挪多少看它所在 / 最近的那句）：
- 候选（candidates.json）：
  - AI 挑的、没人动过的（follow._touched 为假）：起止、多段（同一个文件里的段）、话题补齐 snap、念到的 SC / 弹幕开始念的时间都跟着挪，行号按新转写重算。
  - 人动过的（审核过、改过起止、起过标题……）：起止不动（人是对着画面定的 / 看过的），AI 原来的范围（ai_range）跟着挪，
    候选上记一笔 retime（挪了几秒、为什么），审核页面问「跟着挪 / 不挪」。没有 ai_range 的补上挪好的 AI 范围：
    跟直播重算候选时按 AI 范围认回这一条（不然挪远了认不出，又多出一条），「恢复 AI 的范围」也就是跟着字幕走的范围。
  - 并进了别的候选的（status merged，列表里看不到）：和没人动过的一样跟着挪，不问。
  - 人做出来的（手动切、新建片段、合集、直播中切的）：不动、不问（本来就是对着画面切的）。
- sc.json 的 matches、dmread.json：开始念 / 念完 / 回应完的时间跟着挪（发出时间是弹幕的时间，不动）。
- 跟直播进程手里的候选（follow 的 raw）：shift_raw，下一次重算候选时和挪好的 candidates.json 对得上。

转写整份换过（重新转写、重转已转完的部分）时句子不是同一批：by_text 按一样的原话把老句子对到新句子上量出各处挪了多少。
"""

from __future__ import annotations

import time
from bisect import bisect_right

from . import store
from .session import Recording, load_json, save_json

NOTE_MIN = 0.5      # 人动过的候选挪了不到这么多秒不问
TEXT_MIN = 4        # by_text：至少这么多个字的句子才拿来对
TEXT_FAR = 1800.0   # by_text：老句子和新句子最多差这么多秒还算同一句
TEXT_SMOOTH = 7     # by_text：前后各这么多处对上的取中位数（偶尔对错一句不跟着跳）
TEXT_SAME = 0.5     # by_text：挪了不到这么多秒算没挪


class Shift:
    """一次挪动：pairs = [(老开始, 老结束, 挪了几秒)]（按老开始排）。at(t) 是老时间 t 那里挪了几秒：落在某句里用那句的，
    在两句中间用离得近的那句的；一句都没有是 0。"""

    def __init__(self, pairs):
        self.pairs = sorted((float(s), float(e), float(d)) for s, e, d in pairs)
        self.starts = [p[0] for p in self.pairs]

    @property
    def empty(self) -> bool:
        return not any(abs(p[2]) > 1e-6 for p in self.pairs)

    def at(self, t: float) -> float:
        if not self.pairs:
            return 0.0
        i = bisect_right(self.starts, t) - 1
        a = self.pairs[i] if i >= 0 else None
        b = self.pairs[i + 1] if i + 1 < len(self.pairs) else None
        if a and t <= a[1]:
            return a[2]
        if a and b:
            return a[2] if t - a[1] <= b[0] - t else b[2]
        return (a or b)[2]

    def new(self, t: float) -> float:
        return round(t + self.at(t), 3)

    @classmethod
    def by_text(cls, before: list[dict], after: list[dict]) -> "Shift":
        """老转写 before → 新转写 after（整份重转过）：按一样的原话（去掉标点）对句子，量出各处挪了多少（前后几处取中位数）。
        对不上的句子不出 pair（at 用最近对上的那处）。"""
        from .transcript import norm_text

        idx: dict[str, list[float]] = {}
        for s in after:
            k = norm_text(s.get("t", ""))
            if len(k) >= TEXT_MIN:
                idx.setdefault(k, []).append(float(s["s"]))
        raw = []
        for s in before:
            k = norm_text(s.get("t", ""))
            got = idx.get(k) if len(k) >= TEXT_MIN else None
            if not got:
                continue
            best = min(got, key=lambda x: abs(x - s["s"]))
            if abs(best - s["s"]) <= TEXT_FAR:
                raw.append((float(s["s"]), float(s["e"]), best - float(s["s"])))
        raw.sort()
        out = []
        for i, (s, e, _) in enumerate(raw):
            ds = sorted(x[2] for x in raw[max(0, i - TEXT_SMOOTH): i + TEXT_SMOOTH + 1])
            d = ds[len(ds) // 2]
            out.append((s, e, d if abs(d) >= TEXT_SAME else 0.0))  # 两次转写的时间本来就差零点几秒：不算挪了
        return cls(out)


def of_segments(segs: list[dict], delta) -> Shift:
    """挪之前的句子 + 每句要挪几秒（delta(s)，不挪的给 0）→ Shift。"""
    return Shift([(s["s"], s["e"], delta(s)) for s in segs])


def _lines(segs: list[dict], a: float, b: float) -> tuple[int, int]:
    """[a, b] 里第一句、最后一句的行号（和选片一样按句子开头算）。"""
    starts = [s["s"] for s in segs]
    i = max(0, min(len(segs) - 1, bisect_right(starts, a + 0.05) - 1))
    if segs and segs[i]["e"] <= a and i + 1 < len(segs):
        i += 1
    j = max(i, min(len(segs) - 1, bisect_right(starts, b - 0.05) - 1))
    return i, j


def _move_items(items, sh: Shift) -> None:
    """念到的 SC / 弹幕（候选的 sc / dmread）：开始念、念完的时间跟着挪。"""
    for it in items or []:
        for k in ("read", "read_end"):
            if isinstance(it.get(k), (int, float)):
                it[k] = sh.new(it[k])


def _move_range(c: dict, sh: Shift, rid: str) -> None:
    c["start"], c["end"] = round(sh.new(c["start"]), 2), round(sh.new(c["end"]), 2)
    for p in c.get("parts") or []:
        if p.get("rid") in (None, rid):
            p["s"], p["e"] = round(sh.new(p["s"]), 3), round(sh.new(p["e"]), 3)


def shift_cand(c: dict, sh: Shift, rid: str, segs: list[dict] | None, why: str, now: float | None = None) -> str:
    """挪一条候选（原地改）。返回 "moved"（跟着挪了）/ "asked"（人动过的：没挪、记了 retime 等人定）/ ""（不用动）。"""
    from .follow import _human, _touched

    if _human(c):
        return ""
    d0, d1 = sh.at(c["start"]), sh.at(c["end"])
    parts = [p for p in c.get("parts") or [] if p.get("rid") in (None, rid)]
    dp = [(sh.at(p["s"]), sh.at(p["e"])) for p in parts]
    if max([abs(d0), abs(d1)] + [abs(x) for pair in dp for x in pair]) < 0.01:
        return ""
    if not _touched(c) or c.get("status") == "merged":  # 并进别的那几条列表里看不到，问了也没处答：跟着挪（拆开时是挪好的范围）
        _move_range(c, sh, rid)
        if isinstance(c.get("snap"), dict):
            for k in ("from", "to"):
                if isinstance(c["snap"].get(k), (int, float)):
                    c["snap"][k] = round(sh.new(c["snap"][k]), 2)
        _move_items(c.get("sc"), sh)
        _move_items(c.get("dmread"), sh)
        if segs and "start_line" in c and c.get("start_line") is not None:
            c["start_line"], c["end_line"] = _lines(segs, c["start"], c["end"])
        return "moved"
    a0, a1 = c.get("ai_range") or (c["start"], c["end"])
    c["ai_range"] = [round(sh.new(a0), 2), round(sh.new(a1), 2)]
    _move_items(c.get("sc"), sh)
    _move_items(c.get("dmread"), sh)
    if max([abs(d0), abs(d1)] + [abs(x) for pair in dp for x in pair]) < NOTE_MIN:
        return ""
    old = c.get("retime") or {}  # 上一次的还没回答：挪动量加在一起
    prev = old.get("parts") if len(old.get("parts") or []) == len(dp) else [[0.0, 0.0]] * len(dp)
    c["retime"] = {"d0": round(old.get("d0", 0.0) + d0, 2), "d1": round(old.get("d1", 0.0) + d1, 2),
                   **({"parts": [[round(a + pa, 2), round(b + pb, 2)] for (a, b), (pa, pb) in zip(dp, prev)]} if dp else {}),
                   "why": why, "at": round(now or time.time(), 1)}
    return "asked"


def answer(c: dict, act: str, rid: str) -> None:
    """审核页面回答 retime（原地改）：follow = 起止照记下的挪动量挪过去，keep = 不挪；两种都把 retime 去掉。"""
    r = c.pop("retime", None)
    if not r or act != "follow":
        return
    c["start"], c["end"] = round(c["start"] + r["d0"], 2), round(c["end"] + r["d1"], 2)
    parts = [p for p in c.get("parts") or [] if p.get("rid") in (None, rid)]
    for p, (a, b) in zip(parts, r.get("parts") or []):
        p["s"], p["e"] = round(p["s"] + a, 3), round(p["e"] + b, 3)
    if c["end"] <= c["start"]:
        c["end"] = round(c["start"] + 1.0, 2)


def _move_matches(d: dict, sh: Shift, keys=("s", "read_end", "end", "seg_s")) -> None:
    for k in keys:
        if isinstance(d.get(k), (int, float)):
            d[k] = round(sh.new(d[k]), 2)


def _relines(m: dict, segs: list[dict]) -> None:
    """念 SC / 弹幕的起止句、回应完的那句按挪好的时间重找行号。"""
    if not segs:
        return
    if "s" in m:
        m["i"], m["j"] = _lines(segs, m["s"], m.get("read_end", m["s"]))
    if "end" in m and "k" in m:
        m["k"] = _lines(segs, m["s"], m["end"])[1]


def apply(rec: Recording, sh: Shift, why: str, segs: list[dict] | None = None, log=print) -> dict:
    """转写挪完以后跟着挪：candidates.json、sc.json、dmread.json。segs 是挪好的句子（重算行号用）。返回 {moved, asked, ids}。"""
    out = {"moved": 0, "asked": 0, "ids": []}
    if sh.empty:
        return out
    now = time.time()
    with store.locked(rec):
        p = rec.p("candidates.json")
        if p.exists():
            doc = store.load(rec)
            for c in doc.get("candidates", []):
                got = shift_cand(c, sh, rec.id, segs, why, now)
                if got:
                    out[got] += 1
                    out["ids"].append(c["id"])
            if out["ids"]:
                store.save(rec, doc)
    for name, lists in (("sc.json", ("matches",)), ("dmread.json", ("reads", "echo", "flood", "sing"))):
        f = rec.work / name
        if not f.exists():
            continue
        try:
            d = load_json(f)
        except (OSError, ValueError):
            continue
        for key in lists:
            items = d.get(key)
            for m in (items.values() if isinstance(items, dict) else items or []):
                if isinstance(m, dict):
                    _move_matches(m, sh)
                    _relines(m, segs)
        save_json(f, d)
    said = []
    if out["moved"]:
        said.append(f"{out['moved']} 条候选跟着挪了")
    if out["asked"]:
        said.append(f"{out['asked']} 条人动过的没挪（审核页面上问要不要跟着挪）")
    if said:
        log(f"[{rec.id}] {why}：{'、'.join(said)}")
    return out


def shift_raw(raw: list[dict], sh: Shift, rid: str, segs: list[dict] | None = None) -> None:
    """跟直播进程手里 AI 问出来的候选（还没和人改的合到一起）：都按没人动过的挪。"""
    if sh.empty:
        return
    for c in raw:
        _move_range(c, sh, rid)
        if isinstance(c.get("snap"), dict):
            for k in ("from", "to"):
                if isinstance(c["snap"].get(k), (int, float)):
                    c["snap"][k] = round(sh.new(c["snap"][k]), 2)
        _move_items(c.get("sc"), sh)
        _move_items(c.get("dmread"), sh)
        if segs and c.get("start_line") is not None:
            c["start_line"], c["end_line"] = _lines(segs, c["start"], c["end"])
