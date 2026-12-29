"""说话占比：一段里各成员说了多少秒。

"我要是一个个看等于又把直播看了一遍了"。所以审核页面左边每条候选一个环形图（谁说了多少）、中间一条按成员分行的说话覆盖轴，
列表能按选的一位 / 几位成员的占比排序、筛「这几个人都说了」的。

谁说的照字幕的规则（transcript.sub_member，审核页面 subKey / spkWho 照抄）：人工标的 > 按编号整批标的 > 声纹认的；
声纹认不准的「待定」、人工标成其他的算「其他」；没认过人的算「未认出」——本场成员只标了一位时算她（单播，字幕也是她的配色）。
没开声纹的电脑只有人工标过的句子有名字，其余都是「未认出」。

占比的分母是这段里说话的总秒数（几个人同时说各算各的），不是片段时长：唱歌、玩游戏没人说话的地方不算。
"""

from __future__ import annotations

from bisect import bisect_left

from .transcript import sub_member

UNKNOWN = "未认出"
LONGEST = 60.0  # 一句最长按这么多秒找（找和一段重叠的句子时往前多看这么多）


def members_of(cfg: dict) -> set[str]:
    """认得的成员：字幕样式里的名字（和 sub_member 用的同一份），「通用」不算。"""
    return {k for k in cfg["subtitle"]["colors"] if k != "通用"}


def who(seg: dict, members, solo: str | None = None) -> str:
    """这句算谁说的：成员名 / 其他 / 未认出（solo：本场成员只有一位时，没认过人的算她）。"""
    return sub_member(seg, members) or solo or UNKNOWN


class Index:
    """一个录播文件里每句是谁说的，按开始时间排好（只留没删、有字、起止对的句子）。"""

    def __init__(self, segs: list[dict], members, solo: str | None = None):
        rows = sorted((float(s["s"]), float(s["e"]), who(s, members, solo)) for s in segs
                      if not s.get("deleted") and float(s["e"]) > float(s["s"]) and str(s.get("t") or "").strip())
        self.rows = rows
        self.starts = [r[0] for r in rows]

    def spans(self, t0: float, t1: float):
        """和 [t0, t1] 重叠的句子：(开始, 结束, 谁)，已经截到这段里。"""
        i = bisect_left(self.starts, t0 - LONGEST)
        j = bisect_left(self.starts, t1)
        for s, e, w in self.rows[i:j]:
            a, b = max(s, t0), min(e, t1)
            if b > a:
                yield a, b, w


def share(index_of, parts: list[dict]) -> dict:
    """一条候选里各人说了几秒：parts = [{rid, s, e}]（剪掉的段不算，跨文件的段按各自文件的转写），
    index_of(rid) 给那个文件的 Index（没有转写返回 None）。返回 {"sec": 说话总秒数, "by": {谁: 秒}}，by 按说得多的排。"""
    by: dict[str, float] = {}
    for p in parts:
        ix = index_of(p["rid"])
        if ix is None:
            continue
        for a, b, w in ix.spans(float(p["s"]), float(p["e"])):
            by[w] = by.get(w, 0.0) + b - a
    out = {k: round(v, 1) for k, v in sorted(by.items(), key=lambda x: -x[1]) if round(v, 1) > 0}
    return {"sec": round(sum(out.values()), 1), "by": out}


def parts_of(c: dict, rid: str) -> list[dict]:
    """候选的各段 [{rid, s, e}]（和审核页面 partsOf 一样：没有 parts 就是 start ~ end）。"""
    ps = c.get("parts") or [{"s": c["start"], "e": c["end"]}]
    return [{"rid": p.get("rid") or rid, "s": p["s"], "e": p["e"]} for p in ps]
