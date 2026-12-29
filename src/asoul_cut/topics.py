"""话题时间线：按时间把转写分成一个个话题（标题、摘要、类型），记下后面回扣（callback）了前面哪个话题。

离线和实时是同一个做法，离线就是按 topics.block_sec 一块块往后读：
- 已结束的话题定住不再改，只给模型看标题和摘要；还没结束的那段（最后一个未结束话题的起点到最新一行）每次连同新读到的
  转写一起重新分
- 模型返回这一段里的几个话题（起始行号 + 标题、摘要、类型、回扣）。除最后一个外都算结束；最后一个开始还不到
  confirm_sec 秒时前一个也先不算结束（新话题可能只是岔开两句，聊着又绕回去）
- 读到直播结束（final）时全部结束
- 和定位一样只让模型给行号，不给时间

产物 topics.json（closed 已结束、open 还没定的、读到第几行，实时模式断点续跑用）和 topics.txt（时间轴，给人看）。

定位（highlight）和起标题用 Index 读：每个窗口附上这段的话题和回扣，候选起止对齐话题边界，标题简介交代回扣了前面什么梗。
"""

from __future__ import annotations

import bisect
import time
from difflib import SequenceMatcher

from . import correct, cut, lore, media, prompts, speakers, usage
from .llm import make_llm
from .session import Recording, load_json, save_json
from .transcript import is_echo, load_named

KINDS = ["开场", "杂谈", "游戏", "唱歌", "互动", "念SC礼物", "下播", "其他"]

SYSTEM = "你是 A-SOUL 虚拟偶像直播的场记，负责给直播录像整理话题时间轴。只输出 JSON。"

SCHEMA = {
    "type": "object",
    "properties": {"topics": {"type": "array", "minItems": 1, "items": {
        "type": "object",
        "properties": {
            "start_line": {"type": "integer"}, "title": {"type": "string"}, "summary": {"type": "string"},
            "kind": {"type": "string", "enum": KINDS},
            "refs": {"type": "array", "items": {
                "type": "object",
                "properties": {"topic": {"type": "integer"}, "title": {"type": "string"}, "line": {"type": "integer"},
                               "note": {"type": "string"}},
                "required": ["topic", "title", "line", "note"],
            }},
        },
        "required": ["start_line", "title", "summary", "kind", "refs"],
    }}},
    "required": ["topics"],
}


def fingerprint(segs: list[dict]) -> str:
    """转写变了（重新转写过）话题时间线就对不上了：句数 + 最后一句的结束时间。"""
    return f"{len(segs)}:{segs[-1]['e']:.2f}" if segs else "0"


def remap(st: dict, f, segs: list[dict], n_before: int | None = None) -> dict:
    """转写句子挪过、增删过以后，话题时间线按行号记的换到新的句子上：
话题的起止时间、回扣的时间按新句子重算（句子挪了，话题跟着挪）。
    n_before = 原来有几句：原来整场读完了的（done_line 是最后一句、没有还没定的），现在也算读完（多出来的句子归最后一个话题）。返回新的 st。"""
    import copy

    st = copy.deepcopy(st)
    n = len(segs)
    done = st.get("done_line", -1)
    whole = n_before is not None and done == n_before - 1 and not st.get("open")
    clamp = lambda i: min(max(i, 0), n - 1)  # noqa: E731
    if n:
        ts = [t for t in st.get("closed", []) + st.get("open", []) if "start_line" in t]
        old = [(t["start_line"], t.get("end_line", t["start_line"])) for t in ts]
        for i, t in enumerate(ts):
            # 话题一个接一个：原来从第 0 句开始的还从 0 开始、原来紧接着上一个的还紧接着（补在开头、补在两个话题之间的句子有归属）
            t["start_line"] = 0 if old[i][0] == 0 else clamp(f(old[i][0]))
            if "end_line" in t:
                t["end_line"] = clamp(f(old[i][1], end=True))
            if i and old[i][0] == old[i - 1][1] + 1 and "end_line" in ts[i - 1]:
                ts[i - 1]["end_line"] = max(t["start_line"] - 1, ts[i - 1]["start_line"])
        for t in ts:
            t["end_line"] = max(t.get("end_line", t["start_line"]), t["start_line"])
            t["start"], t["end"] = round(segs[t["start_line"]]["s"], 2), round(segs[t["end_line"]]["e"], 2)
            for r in t.get("refs") or []:
                if isinstance(r.get("line"), int):
                    r["line"] = clamp(f(r["line"]))
                    r["t"] = round(segs[r["line"]]["s"], 2)
    st["done_line"] = min(f(done, end=True), n - 1) if done >= 0 else -1
    if "open_start" in st:
        st["open_start"] = min(max(f(st["open_start"]), 0), n)
    if whole and n:
        st["done_line"] = n - 1
        st["open_start"] = n
        if st.get("closed"):
            last = st["closed"][-1]
            last["end_line"], last["end"] = n - 1, round(segs[-1]["e"], 2)
    st["fp"] = fingerprint(segs[:st["done_line"] + 1])
    return st


def matches(st: dict, segs: list[dict]) -> bool:
    """topics.json 是不是按这份转写分的（读到的那部分对得上）。老版本没存指纹的只看句数。"""
    done = st.get("done_line", -1)
    if done >= len(segs):
        return False
    return st.get("fp", fingerprint(segs[:done + 1])) == fingerprint(segs[:done + 1])


class Timeline:
    def __init__(self, rec: Recording, segs: list[dict] | None = None, log=print):
        from .highlight import header_for  # 定位模块也要读话题时间线，放顶上会循环导入

        self.rec, self.cfg, self.log = rec, rec.cfg, log
        self.segs = segs if segs is not None else load_named(rec)
        self.llm = make_llm(self.cfg, "topics")
        self.guide = prompts.get(self.cfg, "topics", log=log)
        self.header = header_for(rec)
        self.closed: list[dict] = []
        self.open: list[dict] = []  # 最近一次分出来、还没定的
        self.open_start = 0         # 还没定的那段从第几行开始
        self.done_line = -1         # 读到第几行
        self.calls = 0

    # ---------- 断点续跑 ----------

    def state(self) -> dict:
        return {"model": self.llm.label, "prompt": prompts.label(self.cfg, "topics"),
                "block_sec": self.cfg["topics"]["block_sec"], "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                "done_line": self.done_line, "fp": fingerprint(self.segs[:self.done_line + 1]),
                "open_start": self.open_start, "closed": self.closed, "open": self.open,
                "calls": self.calls, "usage": getattr(self.llm, "usage", None)}

    def restore(self, st: dict) -> None:
        self.closed, self.open = st.get("closed", []), st.get("open", [])
        self.open_start, self.done_line, self.calls = st.get("open_start", 0), st.get("done_line", -1), st.get("calls", 0)

    # ---------- 分话题 ----------

    def _line(self, i: int, fixes: dict, who=None) -> str:
        """一行转写；who 是 speakers.Labeler（认出的成员写名字，没认出的写代号），不给只写认出的成员。"""
        s = self.segs[i]
        if who is None:
            m = s.get("member")
            tag = f"{m}：" if m and m != "待定" else ""
        else:
            tag = who(s)
        return f"#{i} [{media.fmt_ts(s['s'])}] {tag}{correct.ai_text(s, fixes) or s['t']}"

    def _closed_text(self) -> str:
        return "\n".join(f"T{t['id']} [{media.fmt_ts(t['start'])}–{media.fmt_ts(t['end'])}] {t['kind']}｜{t['title']}：{t['summary']}"
                         for t in self.closed) or "（还没有）"

    def feed(self, upto: int, final: bool = False) -> None:
        """把 [open_start, upto] 这段重新分一次。"""
        lo = self.open_start
        upto = min(upto, len(self.segs) - 1)
        if upto < lo:
            return
        context = self.cfg["asr"].get("context", "")
        idx = [i for i in range(lo, upto + 1) if not (context and is_echo(self.segs[i]["t"], context))]
        if not idx:
            self.done_line = upto
            return
        fixes = correct.load(self.rec) if self.cfg["correct"]["enabled"] else {}
        keep = self.cfg["topics"]["max_open_lines"]
        who = speakers.Labeler()
        if len(idx) > keep:  # 很长还没结束的话题：留开头和最近的
            body = [self._line(i, fixes, who) for i in idx[:50]] + [f"……（中间省略 {len(idx) - keep} 行）"] \
                + [self._line(i, fixes, who) for i in idx[-(keep - 50):]]
        else:
            body = [self._line(i, fixes, who) for i in idx]
        from .highlight import header_for  # 每次现读：直播中改了本场成员，下一次分话题就用新的
        from .voiceprint import lineup_of

        lineup = lineup_of(self.rec)
        prompt = f"""{header_for(self.rec)}

{lore.block(self.cfg)}已经结束的话题（编号 [起止时间] 类型｜标题：摘要）：
{self._closed_text()}

下面是从第 {lo} 行开始、还没分完的转写（"#行号 [时间] 说话人：文本"，有错别字和同音字，理解意思即可；认出的成员写名字，没认出的写代号，没有说话人信息的不写）{"，直播到这里结束了" if final else "，直播还在继续"}：
{chr(10).join(body)}
{speakers.note(speakers.short_name(self.rec), lineup, who.coded)}

{self.guide}

请把上面这段转写分成一个或几个话题，按时间顺序输出，第一个话题从第 {lo} 行开始。每个话题给出：
- start_line：这个话题从哪一行开始
- title、summary、kind（{"、".join(KINDS)} 之一）
- refs：回扣了前面哪个已结束的话题（topic 填 T 后面的数字，title 照抄那个话题的标题，line 填回扣发生在哪一行，
  note 说清回扣了什么）；没有就是 []。紧挨着的上一个话题不算回扣——接着上一个话题聊，说明是同一个话题，应该分在一起
{"" if final else "最后一个话题可能还没聊完，照样输出，按目前聊到的写。"}
输出格式：{{"topics": [{{"start_line": 行号, "title": "...", "summary": "...", "kind": "...", "refs": [{{"topic": 编号, "title": "被回扣话题的标题", "line": 行号, "note": "..."}}]}}]}}"""
        res = self.llm.chat_json(SYSTEM, prompt, SCHEMA, temperature=0)
        self.calls += 1
        got: list[dict] = []
        for t in sorted((t for t in res.get("topics", []) if isinstance(t, dict)), key=lambda t: _int(t.get("start_line"), lo)):
            a = _int(t.get("start_line"), -1)
            if not lo <= a <= upto or (got and a <= got[-1]["start_line"]):
                continue
            got.append({"start_line": a, "title": str(t.get("title") or "").strip() or "（没写标题）",
                        "summary": str(t.get("summary") or "").strip(),
                        "kind": t.get("kind") if t.get("kind") in KINDS else "其他",
                        "refs": [r for r in t.get("refs", []) if isinstance(r, dict)]})
        if not got:
            got = [{"start_line": lo, "title": "（没分出话题）", "summary": "", "kind": "其他", "refs": []}]
        got[0]["start_line"] = lo

        n_close = len(got) if final else len(got) - 1
        if not final and n_close and self.segs[upto]["e"] - self.segs[got[-1]["start_line"]]["s"] < self.cfg["topics"]["confirm_sec"]:
            n_close -= 1  # 新话题才开始没多久，前一个先不算结束
        ends = [g["start_line"] - 1 for g in got[1:]] + [upto]
        for t, end in zip(got[:n_close], ends[:n_close]):
            self._close(t, end)
        self.open = [self._finish(t, end, refs_ok=False) for t, end in zip(got[n_close:], ends[n_close:])]
        self.open_start = got[n_close]["start_line"] if n_close < len(got) else upto + 1
        self.done_line = upto

    def _finish(self, t: dict, end: int, refs_ok: bool = True) -> dict:
        out = {**t, "end_line": end, "start": round(self.segs[t["start_line"]]["s"], 2), "end": round(self.segs[end]["e"], 2)}
        if refs_ok:
            refs = []
            for r in t["refs"]:
                k, line = self._ref_id(r), _int(r.get("line"), -1)
                # 紧挨着的上一个话题不算回扣（是同一个话题被切开了）；同一个话题回扣两次只记第一次
                if 1 <= k < len(self.closed) and all(x["topic"] != k for x in refs):
                    line = line if t["start_line"] <= line <= end else t["start_line"]
                    refs.append({"topic": k, "line": line, "t": round(self.segs[line]["s"], 2),
                                 "note": str(r.get("note") or "").strip()})
            out["refs"] = refs
        return out

    def _ref_id(self, r: dict) -> int:
        """回扣的是哪个话题：按模型抄的标题找（编号常错一位，01-09 实测说的是 T5 的梗、编号写成 T4），找不到再用编号。"""
        name = str(r.get("title") or "").strip()
        if name:
            best = max(self.closed, key=lambda t: SequenceMatcher(None, name, t["title"]).ratio(), default=None)
            if best and SequenceMatcher(None, name, best["title"]).ratio() >= 0.6:
                return best["id"]
        return _int(r.get("topic"), 0)

    def _close(self, t: dict, end: int) -> None:
        self.closed.append({"id": len(self.closed) + 1, **self._finish(t, end)})


def _int(x, default: int) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


def timeline_text(st: dict) -> str:
    """时间轴（topics.txt）：每个话题一行，下面缩进摘要和回扣。"""
    byid = {t["id"]: t for t in st["closed"]}
    out = []
    for t in st["closed"] + [{**t, "id": None} for t in st.get("open", [])]:
        out.append(f"{media.fmt_ts(t['start'])} {t['kind']}｜{t['title']}" + ("（进行中）" if t["id"] is None else ""))
        if t.get("summary"):
            out.append(f"    {t['summary']}")
        for r in t.get("refs", []) if t["id"] is not None else []:
            prev = byid.get(r["topic"], {})
            out.append(f"    ↳ {media.fmt_ts(r['t'])} 回扣「{prev.get('title', r['topic'])}」：{r['note']}")
    return "\n".join(out)


def save(rec: Recording, st: dict) -> None:
    save_json(rec.p("topics.json"), st)
    rec.p("topics.txt").write_text(timeline_text(st) + "\n", encoding="utf-8")


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def run_topics(rec: Recording, force: bool = False, log=print) -> dict:
    """离线：按 block_sec 一块块读完整场，写 topics.json / topics.txt。已经读完整场、没 --force 就直接返回；
    实时模式中断留下的没读完的接着读；转写变了（重新转写过）从头来。"""
    segs = load_named(rec)
    if not segs:
        raise RuntimeError("没有转写，先跑 asoul-cut transcribe")
    out = rec.p("topics.json")
    st = load_json(out) if out.exists() and not force else None
    if st and matches(st, segs) and st.get("done_line") == len(segs) - 1 and not st.get("open"):
        return st
    tl = Timeline(rec, segs, log)
    if st:
        if not matches(st, segs):
            log("  转写和上次分话题时不一样了，重新分")
        else:
            tl.restore(st)
            log(f"  接着上次读到的 {media.fmt_ts(segs[tl.done_line]['e']) if tl.done_line >= 0 else '开头'} 往后分")
    tl.llm.check()
    log(f"  模型：{tl.llm.label}，提示词：{prompts.label(rec.cfg, 'topics')}")
    block = rec.cfg["topics"]["block_sec"]
    t = float(block)
    tic = time.time()
    while True:
        final = t >= segs[-1]["e"]
        upto = len(segs) - 1 if final else max((i for i, s in enumerate(segs) if s["s"] < t), default=-1)
        if upto >= 0 and (final or upto > tl.done_line):
            tl.feed(upto, final)
            log(f"  读到 {media.fmt_ts(min(t, segs[-1]['e']))}：已结束 {len(tl.closed)} 个话题，"
                f"未定 {len(tl.open)} 个（{time.time() - tic:.0f}s）")
        if final:
            break
        t += block
    st = tl.state()
    save(rec, st)
    return st


class Index:
    """定位、起标题读的话题时间线（topics.json，或实时模式里的 Timeline.state()）。
    open 是还没定的（实时模式才有），最后一个是还在聊的。"""

    def __init__(self, st: dict):
        self.closed = st.get("closed", [])
        self.open = [{**t, "id": None, "refs": []} for t in st.get("open", [])]
        self.all = self.closed + self.open
        self.byid = {t["id"]: t for t in self.closed}
        self.later: dict[int, list[tuple[dict, dict]]] = {}  # 话题编号 → 后面回扣它的（回扣的话题, 回扣）
        for t in self.closed:
            for r in t.get("refs", []):
                self.later.setdefault(r["topic"], []).append((t, r))

    @classmethod
    def load(cls, rec: Recording, segs: list[dict] | None = None) -> Index | None:
        """读 topics.json；没有、没读完、或者和现在的转写对不上（重新转写过）返回 None。"""
        f = rec.p("topics.json")
        if not f.exists():
            return None
        st = load_json(f)
        segs = segs if segs is not None else load_named(rec)
        return cls(st) if matches(st, segs) and st.get("done_line") == len(segs) - 1 else None

    def overlap(self, t0: float, t1: float) -> list[dict]:
        return [t for t in self.all if t["end"] > t0 and t["start"] < t1]

    def unfinished(self, t: float) -> bool:
        """t 这个时间点所在的话题是不是还在聊（实时模式：落在最后一个没定的话题里）。"""
        return bool(self.open) and t > self.open[-1]["start"]

    def context(self, t0: float, t1: float) -> str:
        """[t0, t1] 里的话题，带回扣了前面什么、后面又被谁回扣，给定位的提示词。"""
        rows = []
        for t in self.overlap(t0, t1):
            name = f"T{t['id']}" if t["id"] else "进行中"
            rows.append(f"{name} [{media.fmt_ts(t['start'])}–{media.fmt_ts(t['end'])}] {t['kind']}｜{t['title']}："
                        f"{t['summary'] or '（没写摘要）'}" + ("（还在聊，后面可能还有）" if self.unfinished(t["end"]) else ""))
            for r in t.get("refs", []):
                p = self.byid.get(r["topic"])
                if p:
                    rows.append(f"    ↳ [{media.fmt_ts(r['t'])}] 回扣了前面的 T{p['id']}「{p['title']}」"
                                f"（{media.fmt_ts(p['start'])}：{p['summary']}）：{r['note']}")
            for x, r in self.later.get(t["id"], []) if t["id"] else []:
                rows.append(f"    ↪ 后面 [{media.fmt_ts(r['t'])}] T{x['id']}「{x['title']}」又回扣了这个话题：{r['note']}")
        return "\n".join(rows)

    def snap(self, segs: list[dict], a: int, b: int, sec: float, max_sec: float) -> tuple[int, dict]:
        """候选（第 a~b 句）的起点在所在话题开头之后不到 sec 秒，就往前补到话题开头：缺的是这个话题的开场和铺垫
        （01-09 c08 晚了 14 秒，把讲睡衣毯子的铺垫切掉了）。返回新的 a 和对齐记录（审核界面显示），不补时记录是空的。
        只往前补、不往里收：定位选的起点在话题开头之前时，多出来的几句多半是故意留的铺垫（10-19 实测往里收了 17 秒，
        把"出道这么多年越来越容易哭"切掉了，话题分界落在了观众的反应上）；终点也不动，结尾留给定位按笑点定。
        差不到 1.5 秒的不动（分界本来就落在句子上）；补完长于 max_sec 的不补。"""
        t0 = segs[a]["s"]
        t = max((t for t in self.all if t["start"] <= t0 + 0.01), key=lambda t: t["start"], default=None)
        if not t or not 1.5 < t0 - t["start"] <= sec:
            return a, {}
        k = min(bisect.bisect_left([s["s"] for s in segs], t["start"] - 0.05), a)  # 话题从第几句开始
        if segs[b]["e"] - segs[k]["s"] > max_sec:
            return a, {}
        return k, {"from": round(t0, 2), "to": round(segs[k]["s"], 2), "topic": t["title"]}


def for_highlight(rec: Recording, log=print) -> Index | None:
    """定位用的话题时间线：没有、没读完或者对不上转写就现在生成（两小时的直播约一分钟）；出错返回 None，定位照样跑。"""
    try:
        return Index(run_topics(rec, log=log))
    except Exception as e:  # noqa: BLE001 — 话题只是给定位参考
        log(f"  话题时间线失败，这次定位不用：{e}")
        return None


def clip_background(rec: Recording, c: dict, offsets: dict[str, float] | None = None) -> str:
    """起标题、歪曲检查用：片段在哪个话题里、片段里回扣了前面哪个话题（话题时间线没有就是空）。
    offsets：同一场直播里各录播文件相对开播晚了多少秒，时间按直播里的写。"""
    if not rec.cfg["topics"].get("enabled"):
        return ""
    offsets = offsets or {}
    rows, refs = [], []
    for p in cut.layout(rec, c)[0]:
        idx = Index.load(p.rec)
        if not idx:
            continue
        off = offsets.get(p.rec.id, 0.0)
        for t in idx.overlap(p.s, p.e):
            if min(t["end"], p.e) - max(t["start"], p.s) < 3:  # 只沾了个边
                continue
            row = f"- 片段在话题「{t['title']}」里：{t['summary'] or '（没写摘要）'}"
            if row not in rows:
                rows.append(row)
            for r in t.get("refs", []):
                prev = idx.byid.get(r["topic"])
                if prev and p.s - 3 <= r["t"] <= p.e:
                    refs.append(f"- 片段里（直播 {media.fmt_ts(r['t'] + off)}）回扣了前面的话题「{prev['title']}」"
                                f"（直播 {media.fmt_ts(prev['start'] + off)}：{prev['summary']}）：{r['note']}")
    if not rows and not refs:
        return ""
    return ("话题背景（整场直播的话题时间线，帮助理解这段在聊什么；片段里没有的内容不要写进标题）：\n" + "\n".join(rows + refs)
            + ("\n片段回扣了前面的梗，没看前面的观众可能看不懂：简介里可以用一句话交代是接前面哪段的梗。" if refs else ""))
