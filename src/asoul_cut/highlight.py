"""AI 定位切片：转写滑窗 + 弹幕热度 → LLM 挑片段 → 打分、去重 → candidates.json。

LLM 只返回"行号"而不是时间戳：行号对应转写分句，起止点天然落在句子边界上，
也避免了小模型瞎编时间。

有话题时间线（topics.enabled）时每个窗口附上这段的话题和回扣，候选起止对齐话题边界（topics.Index.snap）。
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import categories, correct, dmread, lore, media, prompts, roomlog, sc, speakers, store, stream, styles, topics, usage
from .danmaku import Danmaku
from .llm import make_llm, rejected
from .session import Recording
from .transcript import GUARD, is_echo, lead_in, load_named, tail_out

RITUAL = re.compile(r"^(晚安|晚上好|来了|拜拜|下播|早上好|早安|中午好|午安|886|再见|开播|签到|打卡)")

# 类别在 categories.py 一处定义（审核页面按它筛选）；回应SC：主播念了观众的 SC 以后回应得有看点（sc.py 按规则比对出的候选也是这个类别）
CATEGORIES = categories.CATEGORIES

SYSTEM = """你是 A-SOUL 虚拟偶像直播切片的资深剪辑师，熟悉 B 站切片的爆点规律。
你会拿到一段直播语音转写（有错别字和同音字，唱歌部分基本识别不出来）和同时段的弹幕热度，
任务是找出适合单独剪成切片发布的片段。只输出 JSON。"""

# 选片时模型说这段单独看能不能看懂：缺的写进候选的 context，审核页面提示往前 / 往后多看一点
CONTEXTS = ("完整", "缺前因", "缺后续", "前后都缺")

SCHEMA = {
    "type": "object",
    "properties": {
        "highlights": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "reason": {"type": "string"},
                    # 新类别 + 老名字（唱歌、情感、整活……）：写成老名字不算错，_make 里换成新的
                    "category": {"type": "string", "enum": categories.SCHEMA_ENUM},
                    "score": {"type": "integer", "minimum": 1, "maximum": 10},
                    # 回应SC 时回应的是哪几条 SC（编号 S1、S2…，见 sc.prompt_block）；可以不写，写成数字也认（sc.refs）
                    "sc": {"type": "array"},
                    # 只看这几行能不能看懂；可以不写（= 完整）
                    "context": {"type": "string", "enum": list(CONTEXTS)},
                },
                "required": ["start_line", "end_line", "title", "summary", "reason", "category", "score"],
            },
        }
    },
    "required": ["highlights"],
}

RULES = prompts.DEFAULTS["highlight"]  # 内置的选片标准；实际用哪份看 [prompts] highlight


def _who(seg: dict) -> str:
    """声纹认出的成员（云端转写才有），写在句子前面让 LLM 知道是谁说的；没认出的不写。"""
    m = seg.get("member")
    return f"{m}：" if m and m != "待定" else ""


def _fmt_lines(segs: list[dict], lo: int, hi: int, context: str = "", fixes: dict | None = None,
               who=None, sc_marks: dict[int, str] | None = None) -> str:
    """喂给 LLM 的转写行。本地 Qwen3-ASR 念出来的热词提示（transcript.is_echo）不给：云端小模型会把它编成
    名场面；行号保持原编号。fixes 是 AI 修正（correct.load），有就用修正后的字。
    who：每句前面写谁说的（speakers.Labeler：认出的写成员，没认出的写代号）；不给只写认出的成员。
    sc_marks：在念 SC 的行（sc.reading_lines），文本前标「〔念S3〕」。"""
    fixes = fixes or {}
    who = who or _who
    marks = sc_marks or {}
    return "\n".join(f"#{i} [{media.fmt_ts(segs[i]['s'])}] {who(segs[i])}{sc.mark(marks[i]) if i in marks else ''}"
                     f"{correct.ai_text(segs[i], fixes) or segs[i]['t']}"
                     for i in range(lo, hi + 1) if not (context and is_echo(segs[i]["t"], context)))


def _fmt_heat(dm: Danmaku, t0: float, t1: float) -> str:
    """每 30 秒一行；这 30 秒里有刷问号的（Danmaku.q_flood）后面写「刷问号N条」。"""
    rows = []
    for s in range(int(t0) // 30 * 30, int(t1), 30):
        w = dm.window(s, s + 30, top_n=3)
        if w["count"] == 0:
            continue
        top = " ".join(f"{t}({n})" for t, n in w["top"] if n >= 3)
        q = f" 刷问号{w['question']}条" if w["q_flood"] else ""
        rows.append(f"[{media.fmt_ts(s)}] 热度x{w['peak_heat']:.1f} 弹幕{w['count']}条{q} {top}")
    return "\n".join(rows) or "（无弹幕数据）"


# 窗口里有刷问号时接在弹幕热度后面的说明（没有就不加，提示词和原来一样）
QUESTION_NOTE = ("「刷问号」= 很多观众同时发「？」：多半是主播说了 / 做了让人摸不着头脑、离谱、口误或反差很大的事，"
                 "也可能是画面上出了怪事（换装、动作、模型出状况），转写里不一定看得出来，常常是值得切的地方；"
                 "片段从引起问号的那句话之前开始。")


def _q_note(dm: Danmaku, t0: float, t1: float) -> str:
    return "\n" + QUESTION_NOTE if dm.question_floods(t0, t1) else ""


def _ritual_share(top: list[tuple[str, int]]) -> float:
    total = sum(n for _, n in top) or 1
    return sum(n for t, n in top if RITUAL.match(t)) / total


def _seg_range(segs: list[dict], t0: float, t1: float) -> tuple[int, int] | None:
    idx = [i for i, s in enumerate(segs) if s["e"] > t0 and s["s"] < t1]
    return (idx[0], idx[-1]) if idx else None


# 长片段（Finder.ask_long）出的候选的 source；提示词里最多列几条已经推荐过的切片
LONG = "long"
LONG_EXISTING_MAX = 40
# 长片段的输出：和短切片同样的字段，多一个 covers（包含了哪几条已推荐的切片）
LONG_SCHEMA = {
    "type": "object",
    "properties": {"long": {"type": "array", "items": {
        **SCHEMA["properties"]["highlights"]["items"],
        "properties": {**SCHEMA["properties"]["highlights"]["items"]["properties"], "covers": {"type": "array"}},
    }}},
    "required": ["long"],
}
# 回扣串（Finder._callbacks）：拼进来的每一段至少这么长（短于它的一两句回扣不单独成段），整条至少这么长
CB_MIN_PART = 8.0
CB_MIN_SEC = 60.0


def _who_picked(c: dict) -> str:
    """已推荐的切片是谁挑的（长片段提示词里列给模型看）。"""
    src = c.get("source")
    if src in ("manual", "collection") or c.get("live_cut"):
        return "人切的"
    return {LONG: "长片段", "callback": "回扣串", "sc": "回应SC", "dmread": "读弹幕", "topic": "唱歌"}.get(src, "AI")


def _ref_nums(raw) -> list[int]:
    """模型写的编号（"K3"、3、"【K3】"）里的数字。"""
    out = []
    for x in raw if isinstance(raw, list) else [raw] if raw else []:
        m = re.search(r"\d+", str(x))
        if m and int(m[0]) not in out:
            out.append(int(m[0]))
    return out


def dedup_long(cands: list[dict]) -> list[dict]:
    """长片段互相重叠超过较短那条一半的，留结尾晚的（后面的窗口看到了更多、也被告知已经推荐过前面那条），一样晚的留长的。"""
    out: list[dict] = []
    for c in sorted(cands, key=lambda c: (-c["end"], -(c["end"] - c["start"]))):
        if any(min(c["end"], o["end"]) - max(c["start"], o["start"]) > 0.5 * min(c["end"] - c["start"], o["end"] - o["start"])
               for o in out):
            continue
        out.append(c)
    return sorted(out, key=lambda c: c["start"])


def top_k_for(h: dict, duration: float) -> int:
    """定稿保留几个候选：每小时 top_k_per_hour 个，夹在 [top_k_min, top_k] 之间（12 分钟的短文件不该也出 15 个）。"""
    return max(h["top_k_min"], min(h["top_k"], round(h["top_k_per_hour"] * duration / 3600)))


def dedup(cands: list[dict], top_k: int | None = None) -> list[dict]:
    """重叠超过较短者一半的视为同一片段，留分高的；取前 top_k，按时间排序。"""
    kept: list[dict] = []
    for c in sorted(cands, key=lambda c: (-c["score"], c["start"])):
        if not any(
            min(c["end"], k["end"]) - max(c["start"], k["start"]) > 0.5 * min(c["end"] - c["start"], k["end"] - k["start"])
            for k in kept
        ):
            kept.append(c)
    return sorted(kept[:top_k], key=lambda c: c["start"])


# 两段的关系：前两种才合并。小模型直接答"是不是同一话题"几乎全说是（10-04 实测 8 对全判 true），
# 先写一句联系、再从几种关系里选，区分度好得多
RELATIONS = ["同一件事没讲完", "同一个梗的后续", "话题相关但各自能成片", "换了话题"]
MERGE_RELATIONS = set(RELATIONS[:2])

MERGE_SCHEMA = {
    "type": "object",
    "properties": {"pairs": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"}, "link": {"type": "string"}, "relation": {"type": "string", "enum": RELATIONS},
            "keep_middle": {"type": "boolean"}, "title": {"type": "string"}, "summary": {"type": "string"},
        },
        "required": ["id", "link", "relation", "keep_middle", "title", "summary"],
    }}},
    "required": ["pairs"],
}

# 合并后的候选在 merged_from 里留一份原来各候选的这些字段，审核界面可以拆回去
SNAP_KEYS = ("start", "end", "start_line", "end_line", "title", "summary", "reason", "category", "cat_sub", "llm_score", "source",
             "parts")


def snapshot(c: dict) -> dict:
    return {k: c[k] for k in SNAP_KEYS if k in c}


def _lines_text(segs: list[dict], t0: float, t1: float, head: int = 0, tail: int = 0) -> str:
    """[t0, t1] 内的转写行；head / tail 只取开头 / 结尾几行，都不给时太长就掐中间。"""
    rows = [f"    [{media.fmt_ts(s['s'])}] {_who(s)}{s['t']}" for s in segs if s["e"] > t0 and s["s"] < t1]
    if head:
        rows = rows[:head]
    elif tail:
        rows = rows[-tail:]
    elif len(rows) > 14:
        rows = rows[:7] + ["    ……"] + rows[-7:]
    return "\n".join(rows) or "    （没有转写）"


def merge_block(pid: str, a: dict, b: dict, a_segs: list[dict], b_segs: list[dict], middle: str) -> str:
    """一对相邻候选给 LLM 看的描述：各自的标题摘要、前一段结尾、中间、后一段开头。"""
    return f"""【{pid}】前一段 {media.fmt_ts(a['start'])}–{media.fmt_ts(a['end'])} {a.get('category', '')}：{a.get('title', '')}：{a.get('summary', '')}
  前一段结尾：
{_lines_text(a_segs, a['start'], a['end'], tail=4)}
  中间：
{middle}
  后一段 {media.fmt_ts(b['start'])}–{media.fmt_ts(b['end'])} {b.get('category', '')}：{b.get('title', '')}：{b.get('summary', '')}
  后一段开头：
{_lines_text(b_segs, b['start'], b['end'], head=4)}"""


def judge_merge(llm, header: str, blocks: list[str]) -> dict[str, dict]:
    """问一次 LLM：每对相邻候选是什么关系、中间要不要留。
    返回 {编号: {link, relation, same, keep_middle, title, summary}}，same = 关系是前两种（该合并）。"""
    prompt = f"""{header}

下面是这场直播里时间上紧挨着的 {len(blocks)} 对候选切片。只有当同一件事、同一个梗被硬拆成了两段时，才需要合成一个切片；
相邻的两段即使都在聊相近的东西，只要各自能看懂、能单独发布，就应该保持两个切片（两个切片比一个长切片更好）。

请逐对判断：
- link：一句话说清后一段和前一段具体有什么联系（没有联系就写"没有直接联系"）
- relation：从这几种里选一个
  · 同一件事没讲完：前一段在讲的事到后一段才讲完，单看后一段会不知道在说什么
  · 同一个梗的后续：后一段接着玩前一段的梗、回应前一段的问题、笑点在后一段才落地
  · 话题相关但各自能成片：同一个大话题（比如都在聊舞台、都在聊假期），但两段各说各的事
  · 换了话题：聊的是别的事
  大多数相邻的两段属于后两种，拿不准时选后两种
- keep_middle：两段中间的内容要不要保留（中间也在说这件事、剪掉会接不上 → true；念 SC、等待、聊别的 → false）
- title / summary：合并后切片的简短描述和一两句摘要（不该合并时可以留空）

{chr(10).join(blocks)}

输出格式：{{"pairs": [{{"id": "编号", "link": "...", "relation": "{'|'.join(RELATIONS)}", "keep_middle": true 或 false, "title": "...", "summary": "..."}}]}}"""
    res = llm.chat_json(SYSTEM, prompt, MERGE_SCHEMA, temperature=0)
    out = {}
    for i, r in enumerate(res.get("pairs", []), 1):
        r["same"] = r.get("relation") in MERGE_RELATIONS
        # 编号按数字认：小模型会把 p1 写成 1、【p1】
        m = re.search(r"\d+", str(r.get("id", "")))
        out[f"p{int(m[0]) if m else i}"] = r
    return out


def merge_group(group: list[dict], decisions: list[dict], max_sec: float) -> dict:
    """把判为同一话题的几个相邻候选合成一个。中间要留（或者本来就挨着、重叠）的连成一段，不留的剪掉、出片时用转场接上；
    中间都留会超过 max_sec 时只好剪掉。"""
    def build(keep_all: bool) -> list[dict]:
        parts = [{"s": group[0]["start"], "e": group[0]["end"]}]
        for x, d in zip(group[1:], decisions):
            if x["start"] - parts[-1]["e"] <= 3 or (keep_all and d.get("keep_middle")):
                parts[-1]["e"] = max(parts[-1]["e"], x["end"])
            else:
                parts.append({"s": x["start"], "e": x["end"]})
        return parts

    parts = build(True)
    if sum(p["e"] - p["s"] for p in parts) > max_sec:
        parts = build(False)
    best = max(group, key=lambda c: c.get("llm_score", 0))
    d0 = decisions[0] if decisions else {}
    m = {
        "start": parts[0]["s"], "end": parts[-1]["e"],
        "start_line": group[0].get("start_line"), "end_line": group[-1].get("end_line"),
        "title": d0.get("title") or best.get("title", ""), "summary": d0.get("summary") or best.get("summary", ""),
        "reason": f"合并相邻同话题的 {len(group)} 个候选：" + "；".join(c.get("reason", "") for c in group),
        "category": best.get("category", "其他"), "llm_score": best.get("llm_score", 5), "source": "merged",
        "merged_from": [snapshot(c) for c in group],
    }
    if best.get("cat_sub"):
        m["cat_sub"] = best["cat_sub"]
    # 单独看能不能看懂：第一条缺前因 / 最后一条缺后续，合起来还是缺
    before = group[0].get("context") in ("缺前因", "前后都缺")
    after = group[-1].get("context") in ("缺后续", "前后都缺")
    if before or after:
        m["context"] = "前后都缺" if before and after else "缺前因" if before else "缺后续"
    if len(parts) > 1:
        m["parts"] = parts
    return m


def score_with(dm: Danmaku, h: dict, c: dict) -> dict:
    """综合分 = LLM 分 + 弹幕热度 + 礼物 / SC 金额（权重 highlight.weights），太长的扣一点；弹幕概况记进 signals。"""
    w = dm.window(c["start"], c["end"])
    ritual = _ritual_share(w["top"])
    wt = h["weights"]
    dm_part = min(max(w["peak_heat"] - 1.0, 0.0) / 3.0, 1.0) * (1 - ritual)
    money_part = min(w["money"] / 100.0, 1.0)
    # 刷问号：片段里有刷问号的按最多那 10 秒的条数加分，到 question_min 的两倍封顶
    q_min = dm.cfg["danmaku"].get("question_min", 10)
    q_part = min(w["q_peak"] / (2 * q_min), 1.0) if w["q_flood"] else 0.0
    c["signals"] = {
        "peak_heat": round(w["peak_heat"], 2), "dm_count": w["count"], "money": round(w["money"], 1),
        "ritual": round(ritual, 2), "top": w["top"][:6], "rep": w["rep"], "sc": w["sc"],
        **({"question": w["question"], "q_peak": w["q_peak"]} if w["q_flood"] else {}),
    }
    long_penalty = 0.15 if c["end"] - c["start"] > h["max_clip_sec"] else 0.0
    c["score"] = round(
        wt["llm"] * c["llm_score"] / 10 + wt["danmaku"] * dm_part + wt["money"] * money_part
        + wt.get("question", 0.0) * q_part - long_penalty, 3
    )
    return c


def header_for(rec: Recording, span: tuple[float, float] | None = None) -> str:
    """提示词开头：直播间、标题、分区，加上本场成员（人工标的 lineup，直播中改了下一个窗口就用新的）。
    span：这一段的起止（选片窗口）——直播中途没断流改了标题 / 分区时，按这段的时间写当时的（roomlog）；None = 整场，改过的都列上。"""
    from .voiceprint import lineup_of

    info = rec.meta.get("record_info", {})
    return (f"主播：{info.get('name', '未知')}　{roomlog.header_text(rec, span)}\n"
            f"{speakers.cast(speakers.short_name(rec), lineup_of(rec))}")


class Finder:
    """离线模式直接 run()；实时模式由 follow 模块更新 segs / dm / duration 后逐窗调用 ask()，最后 finalize()。"""

    # 话题时间线（topics.Index）：离线由 run_highlight 读 / 生成，实时模式由 follow 每分完一次话题换成最新的
    topics = None
    # SC 和念 SC 的位置（sc_state 算好缓存，按转写句数 + 弹幕条数认）
    sc_lock = threading.Lock()
    _sc_key = None
    _sc_state: tuple[list[dict], dict] = ([], {})

    def __init__(self, rec: Recording, segs: list[dict] | None = None, dm: Danmaku | None = None,
                 duration: float | None = None, append_log: bool = False):
        self.rec = rec
        self.cfg = rec.cfg
        self.h = rec.cfg["highlight"]
        self.segs = segs if segs is not None else load_named(rec)
        self.dm = dm if dm is not None else Danmaku.load(rec)
        self.duration = duration if duration is not None else rec.meta["duration"]
        self.llm = make_llm(rec.cfg, "highlight")
        self.style = styles.resolve(rec.cfg, styles.of_rec(rec))
        self.rules = styles.highlight_rules(rec.cfg, self.style)
        self.log_lock = threading.Lock()  # 离线定位几个窗口并发问
        self.say = print  # 写日志用（跟直播换成它自己的 log，进 follow.log）
        # 实时模式断点续跑时接着写，保留中断前的 LLM 原始输出
        self.raw_log = open(rec.p("highlight_raw.jsonl"), "a" if append_log else "w", encoding="utf-8")

    _header: str | None = None

    @property
    def header(self) -> str:
        """每次现读：直播中改了本场成员，下一个窗口就用新的（直接赋值过就用赋的，测试里这样用）。"""
        return self._header if self._header is not None else header_for(self.rec)

    @header.setter
    def header(self, v: str) -> None:
        self._header = v

    def sc_state(self) -> tuple[list[dict], dict]:
        """这场的 SC 和规则比对到的念 SC 的位置（sc.match）。实时模式转写、弹幕一直在长，长了就重算。"""
        if not sc.enabled(self.cfg):
            return [], {}
        with self.sc_lock:
            key = (len(self.segs), len(self.dm.events))
            if key != self._sc_key:
                scs = sc.load(self.rec, self.dm.events)
                self._sc_state = (scs, sc.match(scs, self.segs, self.cfg))
                self._sc_key = key
                # 重算了就写 sc.json（定稿时再写一次最终的）：实时模式下播前，审核页面「念到的 SC」、
                # 起标题时交代「这段在念观众的 SC」（sc.title_block）都靠它，不然要等下播定稿才有
                if scs:
                    try:
                        sc.save(self.rec, *self._sc_state)
                    except OSError:
                        pass
            return self._sc_state

    def _sc_block(self, t0: float, t1: float, lo: int, hi: int) -> tuple[str, str]:
        """窗口提示词里的 SC 部分和输出格式里多的那一项。关了 SC 联动时和原来一样只列这段时间的 SC。"""
        if not sc.enabled(self.cfg):
            return "本段 SC：\n" + ("\n".join(self.dm.window(t0, t1)["sc"]) or "无"), ""
        scs, matches = self.sc_state()
        block = sc.prompt_block(scs, matches, t0, t1, lo, hi)
        if not block:
            return "本段 SC：无", ""
        return (f"本段的 SC（醒目留言，观众付费发的留言；编号 [发出时间] ¥金额 发送人：内容；"
                f"“→ 念到 #行号”是按文字比对找到的主播念这条的位置，不一定准）：\n{block}\n{sc.PROMPT_RULES}",
                ', "sc": ["回应SC 才填：SC 编号"]')

    def ask(self, t0: float, t1: float, max_n: int, focus: str = "") -> list[dict]:
        rng = _seg_range(self.segs, t0, t1)
        if not rng:
            return []
        lo, hi = rng
        sc_text, sc_fmt = self._sc_block(t0, t1, lo, hi)
        # 实时模式每块转写后才修正，每个窗口现读一次（离线几个窗口并发读同一个文件也没事）
        fixes = correct.load(self.rec) if self.cfg["correct"]["enabled"] else {}
        tl = self.topics.context(t0, t1) if self.topics else ""
        topic_block = f"""
这段直播的话题时间线（编号 [起止时间] 类型｜标题：摘要；↳ 回扣了前面的梗，↪ 后面又被回扣）：
{tl}
片段的起止尽量和话题的开头、结尾对齐，不要从上一个话题的尾巴开始；话题很长时只切最精彩的那部分。
片段回扣了前面的梗时，summary 里写明回扣了前面什么；后面又被回扣的梗往往是这场直播的名场面。
""" if tl else ""
        from .voiceprint import lineup_of

        who = speakers.Labeler()
        marks = sc.reading_lines(*self.sc_state(), lo, hi) if sc_fmt else {}
        lines = _fmt_lines(self.segs, lo, hi, self.cfg['asr'].get('context', ''), fixes, who, marks)
        mark_note = "；文本前标「〔念S3〕」的是主播在照着念观众的 SC，那是观众的话，不是主播自己的" if marks else ""
        # 直播中途改了标题：写这个窗口开始时的标题，窗口里又改了的接着写（没改过和原来一样）
        header = self._header if self._header is not None else header_for(self.rec, (t0, t1))
        prompt = f"""{header}

{lore.block(self.cfg)}下面是直播 {media.fmt_ts(t0)}–{media.fmt_ts(t1)} 的语音转写{"（已经过 AI 校对，仍可能有错字）" if fixes else ""}，每行格式 "#行号 [时间] 说话人：文本"（认出的成员写名字，没认出的写代号，没有说话人信息的不写{mark_note}）：
{lines}
{speakers.note(speakers.short_name(self.rec), lineup_of(self.rec), who.coded)}

同时段弹幕热度（每 30 秒；热度=相对本场基线的倍数，>2 说明观众反应强烈；已校正观众延迟）：
{_fmt_heat(self.dm, t0, t1)}{_q_note(self.dm, t0, t1)}

{sc_text}
{topic_block}
{self.rules}
{focus}
请找出本段中 0 到 {max_n} 个值得切的片段，用行号表示起止（包含首尾行，行号范围 {lo}–{hi}）。
本段里有完整的唱歌、跳舞表演（成段的歌词、舞台演出）时，一定单独给一个片段，从开始唱到唱完，别因为名额只挑聊天；
下播前放的片尾 ED（录好的歌配字幕）不算表演。
title 是给剪辑同事看的简短描述，summary 用一两句话说清发生了什么，reason 说明为什么值得切。
context：没看过这场直播的观众只看你选的这几行，能不能看懂——完整 / 缺前因（要先知道前面聊了什么才懂）/ 缺后续（话没说完、结果在后面）/ 前后都缺；
缺的话先把起止往前 / 往后放到能看懂为止，放不下（太长、前因在本段之外）再照实标。
{categories.prompt_block()}
输出格式：{{"highlights": [{{"start_line": 行号, "end_line": 行号, "title": "...", "summary": "...", "reason": "...", "category": "{'|'.join(CATEGORIES)}", "score": 1-10, "context": "{'|'.join(CONTEXTS)}"{sc_fmt}}}]}}"""
        res, why = self._chat(prompt, SCHEMA, t0, t1, "highlights")
        with self.log_lock:
            self.raw_log.write(json.dumps({"t0": t0, "t1": t1, "focus": focus, "out": res, **({"rejected": why} if why else {})},
                                          ensure_ascii=False) + "\n")
            self.raw_log.flush()
        out = []
        for hl in res.get("highlights", [])[:max_n]:
            a, b = sorted((int(hl["start_line"]), int(hl["end_line"])))
            a, b = max(a, lo), min(b, hi)
            if a > b:
                continue
            out.append(self._make(hl, a, b))
        return out

    def _chat(self, prompt: str, schema: dict, t0: float, t1: float, key: str, what: str = "") -> tuple[dict, str]:
        """问一段（选片窗口、定稿时的补问、长片段）。被内容审核拒了（llm.rejected）就当这段没有可切的：返回 ({key: []}, 原话)，
        记一行日志接着往下做——同样的话再问还是被拒，别让一段拖垮整场。这一段在 highlight_raw.jsonl 里照样记一条（带 rejected），算问过了。
        没钱、key 不对、连不上这些照常往外抛，跟直播那边会停下来等人。"""
        try:
            return self.llm.chat_json(SYSTEM, prompt, schema), ""
        except Exception as e:
            why = rejected(e)
            if not why:
                raise
        self.say(f"  {media.fmt_ts(t0)}–{media.fmt_ts(t1)}{what}被{self.llm.label}的内容审核拒了，这段当没有可切的跳过"
                 f"（要切就在审核页面手动切）：{why[:120]}")
        return {key: []}, why

    def _make(self, hl: dict, a: int, b: int, source: str = "llm") -> dict:
        segs, h = self.segs, self.h
        # 太短就向两边各扩一句，直到够最短时长
        while segs[b]["e"] - segs[a]["s"] < h["min_clip_sec"] and (a > 0 or b < len(segs) - 1):
            if a > 0:
                a -= 1
            if b < len(segs) - 1 and segs[b]["e"] - segs[a]["s"] < h["min_clip_sec"]:
                b += 1
        snap = {}
        if self.topics:
            longest = h["long_max_sec"] if source == LONG else h["max_clip_sec"]
            a, snap = self.topics.snap(segs, a, b, self.cfg["topics"]["snap_sec"], longest)
        start = lead_in(segs, a, h["pad_before"])  # 余量只留在句间停顿里，不切进相邻句
        end = tail_out(segs, b, h["pad_after"], self.duration)
        c = {
            "start": round(start, 2), "end": round(end, 2), "start_line": a, "end_line": b,
            "title": hl.get("title", ""), "summary": hl.get("summary", ""), "reason": hl.get("reason", ""),
            **categories.of_model(hl.get("category")), "llm_score": int(hl.get("score", 5)), "source": source,
            "style": styles.label(self.style),  # 按哪个风格挑出来的
        }
        if c["category"] == "歌舞" and not c.get("cat_sub"):  # 唱还是跳：按模型自己写的标题摘要猜
            sub = categories.guess_sub(f"{c['title']} {c['summary']}")
            if sub:
                c["cat_sub"] = sub
        if snap:
            c["snap"] = snap
        if hl.get("context") in CONTEXTS[1:]:  # 模型说单独看可能看不懂（缺前因 / 缺后续）：审核页面提示
            c["context"] = hl["context"]
        if hl.get("sc"):  # 模型说回应的是哪几条 SC（定稿时并进规则比对出的回应SC 候选，sc.candidates）
            got = sc.refs(hl["sc"], self.sc_state()[0])
            if got:
                c["sc_refs"] = got
        return self.flag(c)

    def flag(self, c: dict) -> dict:
        """实时模式：候选结尾所在的话题还在聊，标 unfinished（审核界面提示"后面可能还有下文"）。话题时间线更新后重标。"""
        if self.topics and self.topics.unfinished(c["end"]):
            c["unfinished"] = True
        else:
            c.pop("unfinished", None)
        return c

    def score(self, c: dict) -> dict:
        return score_with(self.dm, self.h, c)

    def _dmread(self, scs: list[dict], matches: dict, log=print) -> list[dict]:
        """读弹幕候选（dmread.py，规则，不调模型）：主播念出普通弹幕的地方各出一个「互动·读弹幕」候选，不参加去重、合并、前 K 个；
        每小时超过 dmread.per_hour 个的标落选。出错只提示，不挡定稿。"""
        try:
            res = dmread.match(self.dm.events, self.segs, self.cfg, matches, scs)
            dmread.save(self.rec, res)
        except Exception as e:  # noqa: BLE001 — 读弹幕是锦上添花
            log(f"  读弹幕没比对成：{e}")
            return []
        cands = dmread.candidates(self.cfg, res["reads"], self.segs, self.duration)
        for c in cands:
            self.score(c)
            c["status"] = "pending"
            c["style"] = styles.label(self.style)
            self.flag(c)
        dmread.limit(self.cfg, cands, self.duration)
        log(f"  读弹幕：念了 {len(res['reads'])} 处（排除复读 {len(res['echo'])}、刷梗 {len(res['flood'])}、跟唱 {len(res['sing'])}，"
            f"这场弹幕要早 {res['lead']:g} 秒以上），出 {len(cands)} 个候选，落选 {sum(bool(c.get('dropped')) for c in cands)} 个")
        return cands

    def _songs(self, every: list[dict], log=print) -> list[dict]:
        """唱歌兜底（规则，不调模型）：话题时间线标了「唱歌」、够长、又没被候选盖住（重叠超过话题一半）的段落，出一个「歌舞」候选；
        只被落选的候选盖住的，把盖得最多的那条捞回来（不落选）。和回应SC 一样不参加去重 / 合并 / 前 K 个。

        弹幕兜底（热度 3 倍）也没触发。起止往两边补到相邻话题为止（前奏、唱完后的尾奏和舞蹈），最多补 song_pad_* 秒。"""
        h = self.h
        if not (self.topics and h.get("song_topics")):
            return []
        tops = sorted(self.topics.all, key=lambda t: t["start"])
        out, rescued = [], 0
        for i, t in enumerate(tops):
            if t.get("kind") != "唱歌" or t["end"] - t["start"] < h["song_min_sec"]:
                continue
            half = 0.5 * (t["end"] - t["start"])
            hit = [c for c in every if min(c["end"], t["end"]) - max(c["start"], t["start"]) > half]
            if any(not c.get("dropped") for c in hit):
                continue
            if hit:
                c = max(hit, key=lambda c: min(c["end"], t["end"]) - max(c["start"], t["start"]))
                c.pop("dropped", None)
                c["reason"] = f"{c.get('reason', '')}（唱歌兜底：话题时间线标了唱歌，不落选）"
                rescued += 1
                continue
            # 补的余量到相邻话题为止，再离开一点（GUARD），别切在上一个话题最后一句的尾巴上
            prev_end = min(t["start"], tops[i - 1]["end"] + GUARD) if i else 0.0
            next_start = max(t["end"], tops[i + 1]["start"] - GUARD) if i + 1 < len(tops) else self.duration
            start = max(0.0, min(t["start"], max(prev_end, t["start"] - h["song_pad_before"])))
            end = min(self.duration, max(t["end"], min(next_start, t["end"] + h["song_pad_after"])))
            rng = _seg_range(self.segs, start, end)
            c = {
                "start": round(start, 2), "end": round(end, 2),
                "start_line": rng[0] if rng else None, "end_line": rng[1] if rng else None,
                "title": t.get("title") or "唱歌", "summary": t.get("summary", ""),
                "reason": "话题时间线标了唱歌，选片时没挑中（唱歌兜底）",
                "category": "歌舞", "cat_ai": "歌舞", "llm_score": 6, "source": "topic",
                # 类别是规则定的；认出歌名后 categories.fill 会改成「认歌」那条规则（仍是歌舞）
                "cat_src": "rule", "cat_rule": "topic", "cat_why": f"话题时间线标了唱歌（{t.get('title', '')}）",
                "style": styles.label(self.style),
            }
            sub = categories.guess_sub(f"{c['title']} {c['summary']}")
            if sub:
                c["cat_sub"] = sub
            self.score(c)
            c["status"] = "pending"
            out.append(self.flag(c))
        if out or rescued:
            log(f"  唱歌兜底：话题时间线里没被挑中的唱歌段落补了 {len(out)} 个候选" + (f"，捞回落选的 {rescued} 个" if rescued else ""))
        return out

    # ---------- 长片段：短切片的选片不动；每个窗口问完再问一次长片段，给更长的转写 + 已经推荐过的切片 ----------

    def long_from(self, t0: float, t1: float) -> float:
        """长片段这一次「新录的那段」从哪开始：上一个选片窗口的结尾（窗口互相重叠 overlap_sec），第一个窗口从 0 开始。"""
        return 0.0 if t0 <= 0 else min(t0 + float(self.h["overlap_sec"]), t1)

    def _open_note(self, t1: float) -> str:
        """窗口结尾时还在聊的话题（后面接着聊 20 秒以上，或者直播中还没聊完）：提醒模型想切到它聊完的先别给，下一轮看到结尾再给。"""
        if not self.topics or (t1 >= self.duration - 1 and not self.topics.unfinished(t1)):
            return ""
        t = next((x for x in reversed(self.topics.overlap(t1 - 0.5, t1)) if x["start"] < t1 - 0.5), None)
        if not t:
            return ""
        going = self.topics.unfinished(t1)
        if not going and t["end"] <= t1 + 20:
            return ""
        name = f"T{t['id']}「{t['title']}」" if t.get("id") else f"「{t['title']}」"
        until = "直播里还在聊" if going else f"一直聊到 {media.fmt_ts(t['end'])}"
        return (f"\n本段结尾（{media.fmt_ts(t1)}）时 {name}还没聊完（{until}）：想从这个话题开头一直切到它聊完的，这次先别给，"
                f"下一段会接着看到它的结尾。")

    def ask_long(self, t0: float, t1: float, existing: list[dict]) -> list[dict]:
        """长片段（选片窗口 [t0, t1] 问完以后再问一次）：给模型看 [t1 - long_window_sec, t1] 的转写和这段时间里已经推荐过的切片
        （existing：AI 挑的短切片、人切的、之前的长片段，带 start / end / title，有 id 的写上），只要 long_min_sec～long_max_sec、
        结尾落在这次新录的那段（long_from 之后，前面的上一轮已经看过了）的完整长段。出来的候选 source = long，covers 记包含了哪几条已有的。"""
        h = self.h
        if not h.get("long"):
            return []
        v0 = min(max(0.0, t1 - float(h.get("long_window_sec", 1200))), t0)
        new_from = self.long_from(t0, t1)
        rng = _seg_range(self.segs, v0, t1)
        if not rng:
            return []
        lo, hi = rng
        nlo = next((i for i in range(lo, hi + 1) if self.segs[i]["e"] > new_from), None)
        if nlo is None:  # 新录的那段一句话都没有：没有能结尾在这里的长片段
            return []
        sc_text, _ = self._sc_block(v0, t1, lo, hi)
        fixes = correct.load(self.rec) if self.cfg["correct"]["enabled"] else {}
        tl = self.topics.context(v0, t1) if self.topics else ""
        topic_block = f"""
这段直播的话题时间线（编号 [起止时间] 类型｜标题：摘要；↳ 回扣了前面的梗，↪ 后面又被回扣）：
{tl}
长片段的起止和话题的开头、结尾对齐；几个连着聊同一件事的话题（中间穿插念 SC、回几句弹幕不算换话题）可以合成一个长片段。
""" if tl else ""
        from .voiceprint import lineup_of

        who = speakers.Labeler()
        marks = sc.reading_lines(*self.sc_state(), lo, hi) if sc.enabled(self.cfg) else {}
        lines = _fmt_lines(self.segs, lo, hi, self.cfg['asr'].get('context', ''), fixes, who, marks)
        mark_note = "；文本前标「〔念S3〕」的是主播在照着念观众的 SC，那是观众的话，不是主播自己的" if marks else ""
        shown = sorted((c for c in existing if not c.get("dropped") and c["end"] > v0 and c["start"] < t1),
                       key=lambda c: c["start"])[:LONG_EXISTING_MAX]
        labels = {f"K{n}": c for n, c in enumerate(shown, 1)}
        rows = "\n".join(f"{k} [{media.fmt_ts(c['start'])}–{media.fmt_ts(c['end'])}] {_who_picked(c)}｜{c.get('title', '')}"
                         for k, c in labels.items()) or "（还没有）"
        n, lo_min, hi_min = int(h.get("long_per_window", 2)), round(h["long_min_sec"] / 60), round(h["long_max_sec"] / 60)
        seen = (f"\n本段 {media.fmt_ts(v0)}–{media.fmt_ts(new_from)}（#{lo}–#{nlo - 1}）上一轮已经看过、在那里结尾的长片段已经找过了；"
                f"这次只给结尾落在 #{nlo}–#{hi}（{media.fmt_ts(new_from)} 之后）的长片段，起点可以往前放到本段任何一行。") if nlo > lo else ""
        header = self._header if self._header is not None else header_for(self.rec, (v0, t1))
        cats = "|".join(CATEGORIES)
        prompt = f"""{header}

{lore.block(self.cfg)}下面是直播 {media.fmt_ts(v0)}–{media.fmt_ts(t1)} 的语音转写{"（已经过 AI 校对，仍可能有错字）" if fixes else ""}，每行格式 "#行号 [时间] 说话人：文本"（认出的成员写名字，没认出的写代号，没有说话人信息的不写{mark_note}）：
{lines}
{speakers.note(speakers.short_name(self.rec), lineup_of(self.rec), who.coded)}

同时段弹幕热度（每 30 秒；热度=相对本场基线的倍数，>2 说明观众反应强烈；已校正观众延迟）：
{_fmt_heat(self.dm, v0, t1)}{_q_note(self.dm, v0, t1)}

{sc_text}
{topic_block}
这段时间里已经推荐过的切片（编号 [起止] 谁挑的｜标题）：
{rows}

{self.rules}
上面的选片标准是给短切片写的，时长那条这里不管。这次只找长片段：一个话题从头聊到尾、一段完整的谈心、一个讲完的故事、来回聊透的一件事、
连着聊同一件事的几个话题，{lo_min}～{hi_min} 分钟。已经推荐过的短切片是这段里的碎片看点：它们属于同一个长话题时，用长片段把它们连起来、
补上前因后果；已经推荐过的长片段不要重复给（同一个话题后面还接着聊、要更完整的，给一个新的范围）。
从头到尾都有内容才算，中间大段是平淡闲聊、念 SC 流水账、等待的不要；没有就输出空列表。{seen}{self._open_note(t1)}
请找出 0 到 {n} 个长片段，用行号表示起止（包含首尾行，行号范围 {lo}–{hi}）；covers 写它包含了上面哪几条已推荐的切片（编号，如 ["K1", "K3"]，没有就 []）。
title 是给剪辑同事看的简短描述，summary 用两三句话说清从哪聊到哪、讲了什么，reason 说明为什么值得做成长片段。
{categories.prompt_block()}
输出格式：{{"long": [{{"start_line": 行号, "end_line": 行号, "title": "...", "summary": "...", "reason": "...", "category": "{cats}", "score": 1-10, "covers": ["K1"]}}]}}"""
        res, why = self._chat(prompt, LONG_SCHEMA, t0, t1, "long", what="的长片段")
        with self.log_lock:
            self.raw_log.write(json.dumps({"t0": t0, "t1": t1, "long": True, "from": new_from, "out": res,
                                           **({"rejected": why} if why else {})}, ensure_ascii=False) + "\n")
            self.raw_log.flush()
        out = []
        for hl in res.get("long", [])[:n]:
            a, b = sorted((int(hl["start_line"]), int(hl["end_line"])))
            a, b = max(a, lo), min(b, hi)
            if a > b or b < nlo:  # 结尾落在上一轮看过的那段里
                continue
            c = self._make(hl, a, b, source=LONG)
            if c["end"] - c["start"] < float(h["long_min_sec"]) - 5:
                continue
            got = [labels[f"K{m}"] for m in _ref_nums(hl.get("covers")) if f"K{m}" in labels]
            if got:
                c["covers"] = [{k: x[k] for k in ("id", "title", "start", "end") if k in x} for x in got]
            out.append(c)
        return out

    def _longs(self, longs: list[dict], log=print) -> list[dict]:
        """定稿时的长片段：互相重叠超过较短那条一半的留结尾晚的那条（后面的窗口看得更全、被告知不要重复），打分，
        每小时最多放出 long_per_hour 个（按分），其余标落选。不参加短切片的去重 / 合并 / 前 K 个。"""
        out = dedup_long(longs)
        for c in out:
            self.score(c)
            c["status"] = "pending"
            c.setdefault("style", styles.label(self.style))
            self.flag(c)
        per = self.h.get("long_per_hour", 4)
        if per and out:
            keep = max(1, round(per * self.duration / 3600))
            for x, c in enumerate(sorted(out, key=lambda c: (-c["score"], c["start"]))):
                if x >= keep:
                    c["dropped"] = True
                else:
                    c.pop("dropped", None)
        if out:
            log(f"  长片段：{len(out)} 个（落选 {sum(bool(c.get('dropped')) for c in out)} 个）")
        return out

    def _callbacks(self, every: list[dict], log=print) -> list[dict]:
        """回扣串：话题时间线里被回扣连起来的几个话题（T3 的梗、后面 T9、T12 又回扣了它）拼成一个多段候选，
        中间不相干的剪掉，出片时用转场接上；紧挨着接着聊的（回扣的是上一个话题）连成一整段。
        后面回扣的话题很长时只要回扣那几句（callback_part_sec 以内整个要，长了从回扣那一行起 callback_tail_sec 秒）；总长不超过 long_max_sec；
        已经有一条候选盖住八成的不出；每小时最多放出 callback_per_hour 个（按分、再按拼了几段），其余标落选。和唱歌兜底一样不参加去重 / 合并 / 前 K 个。
        怎么串：从一个被回扣的话题出发，把回扣它的话题收进来；整个收进来的（不长）再接着找回扣它的，只截了回扣那几句的长话题不再往下找
        （贝拉场 T10「考古高光时刻」截了回扣 slogan 的几句，后面 T12 回扣的是 T10 里的舞斗会，和 slogan 无关）。"""
        h = self.h
        if not (self.topics and h.get("callbacks", True)):
            return []
        closed = sorted(getattr(self.topics, "closed", None) or [], key=lambda t: t["start"])
        byid = {t["id"]: t for t in closed}
        later: dict[int, list[tuple[dict, dict]]] = {}  # 话题 → 后面回扣它的（话题, 回扣）
        for t in closed:
            for r in t.get("refs", []):
                if r.get("topic") in byid and byid[r["topic"]]["start"] < t["start"]:
                    later.setdefault(r["topic"], []).append((t, r))
        segs, last = self.segs, len(self.segs) - 1
        part_max, tail = h.get("callback_part_sec", 240), h.get("callback_tail_sec", 120)

        def busy(parts: list[dict]) -> bool:  # 已经有一条（没落选的）候选盖住这几段的八成
            total = sum(p["e"] - p["s"] for p in parts)
            for c in every:
                if c.get("dropped"):
                    continue
                cp = c.get("parts") or [{"s": c["start"], "e": c["end"]}]
                got = sum(max(0.0, min(p["e"], q["e"]) - max(p["s"], q["s"])) for p in parts for q in cp if not q.get("rid"))
                if got >= 0.8 * total:
                    return True
            return False

        out, absorbed = [], set()
        for head in closed:
            if head["id"] in absorbed or head["id"] not in later:
                continue
            members = {head["id"]: (head, None, True)}  # 编号 → (话题, 回扣, 整个收)
            todo = [head["id"]]
            while todo:
                for t, r in later.get(todo.pop(0), []):
                    if t["id"] in members:
                        continue
                    whole = t["end"] - t["start"] <= part_max
                    members[t["id"]] = (t, r, whole)
                    if whole:
                        absorbed.add(t["id"])
                        todo.append(t["id"])
            if len(members) < 2:
                continue
            parts, used, refs, total = [], [], [], 0.0
            for t, ref, whole in sorted(members.values(), key=lambda m: m[0]["start"]):
                a_line, b_line = t["start_line"], min(t["end_line"], last)
                if not whole:  # 后面回扣的话题很长：只要回扣那几句
                    a_line = min(max(int(ref.get("line", a_line)), a_line), b_line)
                    b_line = max(i for i in range(a_line, b_line + 1) if segs[i]["s"] <= segs[a_line]["s"] + tail)
                a = lead_in(segs, a_line, h["pad_before"])
                b = tail_out(segs, b_line, h["pad_after"], self.duration)
                if b - a < CB_MIN_PART or total + (b - a) > h.get("long_max_sec", 900):
                    if not used:
                        break  # 开头那个话题自己就超长：这条回扣串不出
                    continue
                if parts and a - parts[-1]["e"] <= h["merge_gap_sec"]:  # 挨着的（接着上一个话题聊）连成一段，中间的留着
                    total += b - parts[-1]["e"]
                    parts[-1]["e"] = round(max(parts[-1]["e"], b), 2)
                else:
                    parts.append({"s": round(a, 2), "e": round(b, 2)})
                    total += b - a
                used.append(t)
                if ref:
                    refs.append({"topic": t["id"], "to": ref["topic"], "t": ref.get("t", t["start"]), "note": ref.get("note", "")})
            if len(used) < 2 or total < CB_MIN_SEC or busy(parts):
                continue
            head = used[0]
            near = [c for c in every if not c.get("dropped") and c.get("source") not in ("callback",)
                    and any(min(c["end"], p["e"]) > max(c["start"], p["s"]) for p in parts)]
            best = max(near, key=lambda c: c.get("llm_score", 0), default=None)
            cat = best.get("category") if best else {"唱歌": "歌舞", "游戏": "游戏", "互动": "互动"}.get(head.get("kind"), "其他")
            names = "、".join(f"T{t['id']}「{t['title']}」" for t in used)
            c = {
                "start": parts[0]["s"], "end": parts[-1]["e"], "start_line": head["start_line"], "end_line": min(used[-1]["end_line"], last),
                "title": f"回扣：{head['title']}",
                "summary": (head.get("summary") or head["title"]) + "".join(
                    f"；{media.fmt_ts(r['t'])} 又回扣：{r['note']}" for r in refs if r["note"]),
                "reason": f"话题时间线里这几段连着回扣同一件事，拼成一条（{names}），中间不相干的剪掉",
                "category": cat or "其他", "llm_score": max(5, int(best.get("llm_score", 5))) if best else 5,
                "source": "callback", "style": styles.label(self.style),
                "callback": {"key": "-".join(f"T{t['id']}" for t in used), "topics": [t["id"] for t in used], "refs": refs},
            }
            if len(parts) > 1:
                c["parts"] = parts
            self.score(c)
            c["status"] = "pending"
            out.append(self.flag(c))
        per = h.get("callback_per_hour", 3)
        if per and out:
            keep = max(1, round(per * self.duration / 3600))
            ranked = sorted(out, key=lambda c: (-c["score"], -len(c["callback"]["topics"]), c["start"]))
            for x, c in enumerate(ranked):
                if x >= keep:
                    c["dropped"] = True
        if out:
            log(f"  回扣串：话题时间线里回扣连起来的 {len(out)} 处出了候选（多段的 {sum(bool(c.get('parts')) for c in out)} 个，"
                f"落选 {sum(bool(c.get('dropped')) for c in out)} 个）")
        return out

    def rerank(self, cands: list[dict], log=print) -> None:
        """把所有候选放在一起让 LLM 横向比较，强制拉开分数，结果覆盖 llm_score（原分存 window_score）。"""
        if len(cands) < 3:
            return
        rows = []
        for i, c in enumerate(cands, 1):
            sg = c.get("signals", {})
            top = "、".join(t for t, _ in sg.get("top", [])[:4])
            rows.append(
                f"r{i} | {media.fmt_ts(c['start'])} | {c['end'] - c['start']:.0f}秒 | {c['category']} | "
                f"{c['title']}：{c['summary']} | 弹幕热度x{sg.get('peak_heat', 0):.1f} 高频弹幕：{top}"
            )
        schema = {
            "type": "object",
            "properties": {"ranks": {"type": "array", "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "score": {"type": "integer", "minimum": 1, "maximum": 10}},
                "required": ["id", "score"],
            }}},
            "required": ["ranks"],
        }
        prompt = f"""{self.header}

下面是从这场直播里初选出的 {len(cands)} 个候选切片（编号 | 开始时间 | 时长 | 类型 | 标题：摘要 | 弹幕情况）：
{chr(10).join(rows)}

请站在 B 站切片区的角度横向比较，给每个候选打 1-10 分，衡量"做成切片后能不能吸引没看直播的观众点进来、看完"。
分数必须拉开：最出彩的 2-3 个给 9-10 分，大多数给 5-7 分，平淡的给 1-4 分。每个编号都要打分。
输出格式：{{"ranks": [{{"id": "编号", "score": 1-10}}]}}"""
        try:
            res = self.llm.chat_json(SYSTEM, prompt, schema, temperature=0.2)
        except Exception as e:  # noqa: BLE001 — 重排失败不影响主流程
            log(f"  全局重排失败，保留单窗打分：{e}")
            return
        got = {r["id"]: int(r["score"]) for r in res.get("ranks", [])}
        for i, c in enumerate(cands, 1):
            if f"r{i}" in got:
                c["window_score"] = c["llm_score"]
                c["llm_score"] = got[f"r{i}"]
        log(f"  全局重排：{len(got)}/{len(cands)} 个已打分")

    def merge_adjacent(self, cands: list[dict], log=print) -> list[dict]:
        """相邻、同一话题的候选合成一个：前一个结束到后一个开始不超过 merge_gap_sec，两个加起来不超过 max_clip_sec。
        所有相邻对一次问完；几对连着都是同一话题就几个合成一个。LLM 出错就不合并。"""
        h = self.h
        cands = sorted(cands, key=lambda c: c["start"])
        if not h.get("merge") or len(cands) < 2:
            return cands
        dur = lambda c: c["end"] - c["start"]  # noqa: E731
        pairs = [(a, b) for a, b in zip(cands, cands[1:])
                 if b["start"] - a["end"] <= h["merge_gap_sec"] and dur(a) + dur(b) <= h["max_clip_sec"]]
        if not pairs:
            return cands
        blocks = [merge_block(f"p{i}", a, b, self.segs, self.segs, _lines_text(self.segs, a["end"], b["start"])
                              if b["start"] > a["end"] else "    （两段紧挨着或有重叠）")
                  for i, (a, b) in enumerate(pairs, 1)]
        try:
            got = judge_merge(self.llm, self.header, blocks)
        except Exception as e:  # noqa: BLE001 — 合并是锦上添花，出错就保持原样
            log(f"  合并相邻候选失败，不合并：{e}")
            return cands
        self.raw_log.write(json.dumps({"merge": len(blocks), "out": got}, ensure_ascii=False) + "\n")
        same ={(id(a), id(b)): got[f"p{i}"] for i, (a, b) in enumerate(pairs, 1)
                if got.get(f"p{i}", {}).get("same")}
        groups: list[tuple[list[dict], list[dict]]] = [([cands[0]], [])]
        for x in cands[1:]:
            group, decisions = groups[-1]
            d = same.get((id(group[-1]), id(x)))
            if d and sum(dur(c) for c in group) + dur(x) <= h["max_clip_sec"]:
                group.append(x)
                decisions.append(d)
            else:
                groups.append(([x], []))
        out = [g[0] if len(g) == 1 else self.score(merge_group(g, ds, h["max_clip_sec"])) for g, ds in groups]
        n = sum(len(g) > 1 for g, _ in groups)
        if n:
            log(f"  合并相邻同话题候选：{n} 处，{len(cands)} → {len(out)} 个")
        return out

    def windows(self, upto: float | None = None) -> list[tuple[float, float]]:
        """滑窗起止；upto 给定时只返回已完整覆盖的窗口（实时模式用）。"""
        h = self.h
        dur = self.duration if upto is None else upto
        step = h["window_sec"] - h["overlap_sec"]
        out = []
        for t0 in range(0, max(int(dur - h["overlap_sec"]), 1), step):
            t1 = t0 + h["window_sec"]
            if upto is not None and t1 > upto:
                break
            out.append((float(t0), float(min(t1, dur))))
        return out

    def run(self) -> list[dict]:
        self.llm.check()
        print(f"  模型：{self.llm.label}" + (f"，参考话题时间线（{len(self.topics.all)} 个话题）" if self.topics else ""))
        scs, matches = self.sc_state()  # 并发问之前先比对好念 SC 的位置
        if scs:
            print(f"  SC：{len(scs)} 条，在转写里对上念的位置 {len(matches)} 条")
        wins = self.windows()

        def one(n: int, t0: float, t1: float) -> list[dict]:
            tic = time.time()
            got = self.ask(t0, t1, max_n=self.h["per_window"])
            print(f"  窗口 {n}/{len(wins)} {media.fmt_ts(t0)}–{media.fmt_ts(t1)}: {len(got)} 个 ({time.time() - tic:.0f}s)")
            return got

        # 云端接口几个窗口同时问（01-09 一场从约 72 秒降到 24 秒）；结果按窗口顺序拼回去，和串行一样
        with ThreadPoolExecutor(max(1, self.llm.concurrency)) as ex:
            got = list(ex.map(lambda a: one(*a), [(n, t0, t1) for n, (t0, t1) in enumerate(wins, 1)]))
            shorts = [c for g in got for c in g]
            longs: list[list[dict]] = []
            if self.h.get("long"):
                # 长片段：短切片都出完了再问（每个窗口都看得到全场已经推荐的短切片），几个窗口同时问
                def two(n: int, t0: float, t1: float) -> list[dict]:
                    tic = time.time()
                    try:
                        g = self.ask_long(t0, t1, shorts)
                    except Exception as e:  # noqa: BLE001 — 长片段是另外加的，问不成不挡短切片
                        print(f"  长片段 {n}/{len(wins)} 没问成：{e}")
                        return []
                    print(f"  长片段 {n}/{len(wins)} {media.fmt_ts(t0)}–{media.fmt_ts(t1)}: {len(g)} 个 ({time.time() - tic:.0f}s)")
                    return g

                longs = list(ex.map(lambda a: two(*a), [(n, t0, t1) for n, (t0, t1) in enumerate(wins, 1)]))
        return self.finalize(shorts + [c for g in longs for c in g])

    def _question_asks(self, cands: list[dict], log=print) -> list[dict]:
        """弹幕刷问号、又没被候选盖住（前后 10 秒）的地方单独再问一次。
        每小时最多 question_per_hour 处，问号多的先问；模型说不值得就不出（不像弹幕高峰那样按弹幕硬出一条）。"""
        per = self.h.get("question_per_hour", 0)
        if not per:
            return []
        cap = max(1, round(per * self.duration / 3600))
        out: list[dict] = []
        asked = 0  # 按问了几次封顶（模型说不值得的也算一次，费用有数）
        for f in sorted(self.dm.question_floods(), key=lambda f: -f["n"]):
            if asked >= cap:
                break
            t = f["t"]
            if any(c["start"] - 10 <= t <= c["end"] + 10 for c in cands + out):
                continue
            asked += 1
            focus = (f"\n特别注意：{media.fmt_ts(t)} 附近弹幕刷了一大堆问号（10 秒内 {f['n']} 条「？」），观众多半是被主播的话或画面整懵了："
                     f"离谱发言、口误、反差、画面上出了怪事都有可能。请判断发生了什么、值不值得切；值得的话给出完整片段，从引起问号的那句话之前开始。")
            got = self.ask(max(0, t - 150), min(self.duration, t + 60), max_n=1, focus=focus)
            for c in got:
                c["source"] = "question"
            log(f"  弹幕刷问号 {media.fmt_ts(t)}（10 秒 {f['n']} 条）: {len(got)} 个")
            out += got
        return out

    def finalize(self, cands: list[dict], log=print) -> list[dict]:
        """弹幕高峰兜底 → 打分 → 去重 → 合并相邻同话题 → 取前 K 个 → 编号。没进前 K 的标 dropped（落选）一起返回，不删。
        长片段（source = long）不参加这些，和唱歌兜底、回扣串一样单独加在后面。"""
        h = self.h
        dur = self.duration
        longs = [c for c in cands if c.get("source") == LONG]  # 长片段（ask_long）单独一类，下面短切片的流程一点不动
        cands = [c for c in cands if c.get("source") != LONG]
        # 回应SC：规则比对到的 SC 各出一个候选，模型挑的回应SC 片段并进去；不参加下面的去重、合并、前 K 个（和别的候选重叠是正常的）
        scs, matches = self.sc_state()
        sc_cands, absorbed = sc.candidates(self.cfg, scs, matches, self.segs, dur, ai=cands) if scs else ([], set())
        cands = [c for c in cands if id(c) not in absorbed]
        # 弹幕高峰没被覆盖的，单独再问一次（唱歌等转写为空的段落直接按弹幕出候选）
        for t, ratio in self.dm.peaks(min_ratio=h["orphan_peak_ratio"]):
            if any(c["start"] - 10 <= t <= c["end"] + 10 for c in cands):
                continue
            w = self.dm.window(t - 15, t + 15, top_n=5)
            if _ritual_share(w["top"]) > 0.4:
                continue
            tops = "、".join(x for x, _ in w["top"])
            focus = f"\n特别注意：{media.fmt_ts(t)} 附近弹幕突然非常热烈（热度x{ratio:.1f}，弹幕：{tops}），请判断发生了什么、是否值得切；值得的话给出完整片段。"
            got = self.ask(max(0, t - 150), min(dur, t + 60), max_n=1, focus=focus)
            if not got and _seg_range(self.segs, t - 45, t + 15) is None:
                music = w["reactions"]["music"] > w["count"] * 0.2
                start, end = max(0.0, t - 45), min(dur, t + 15)
                got = [{
                    "start": start, "end": end, "start_line": None, "end_line": None,
                    "title": ("疑似唱歌：" if music else "弹幕高峰：") + tops[:20],
                    "summary": f"转写为空，弹幕：{tops}", "reason": f"弹幕热度x{ratio:.1f}",
                    "category": "歌舞" if music else "其他", "llm_score": 5, "source": "danmaku",
                    # 类别是按弹幕定的（规则）：转写为空、弹幕刷好听 / 唱就算唱歌
                    "cat_src": "rule", "cat_rule": "danmaku",
                    "cat_why": "转写为空，弹幕刷好听 / 唱" if music else "转写为空，只有弹幕高峰",
                    **({"cat_sub": "唱"} if music else {}),
                }]
            for c in got:
                c["source"] = c["source"] if c["source"] == "danmaku" else "peak"
            log(f"  弹幕高峰 {media.fmt_ts(t)} x{ratio:.1f}: {len(got)} 个")
            cands += got
        cands += self._question_asks(cands, log)

        # 先去重，分高的前 2K 个做全局横向比较重新打分（单窗打分普遍偏高、没有区分度），最后取前 K 个
        k = top_k_for(h, dur)
        every = dedup([self.score(c) for c in cands])
        every = dedup(self.merge_adjacent(every, log))  # 合并后范围变大，可能又盖住别的候选
        pool = dedup(every, k * 2)
        self.rerank(pool, log)
        kept = {id(c) for c in dedup([self.score(c) for c in pool], k)}
        # 实时模式边播边出的候选里，没进前 K 的也留着（审核的人可能已经看过），标落选
        for c in every:
            c["status"] = "pending"
            self.flag(c)
            if id(c) not in kept:
                c["dropped"] = True
        log(f"  定稿：{len(kept)} 个候选（按时长取前 {k} 个），落选 {len(every) - len(kept)} 个")
        every = sorted(every + self._songs(every, log), key=lambda c: c["start"])
        every = sorted(every + self._longs(longs, log), key=lambda c: c["start"])
        every = sorted(every + self._callbacks(every, log), key=lambda c: c["start"])
        if scs:
            for c in sc_cands:
                self.score(c)
                c["status"] = "pending"
                c["style"] = styles.label(self.style)
                self.flag(c)
            every = sorted(every + sc_cands, key=lambda c: c["start"])
            try:
                sc.save(self.rec, scs, matches)
            except OSError as e:
                log(f"  sc.json 没写成：{e}")
            log(f"  回应SC：{len(scs)} 条 SC 对上 {len(matches)} 条，出 {len(sc_cands)} 个候选（对上的都留着，不标落选；"
                f"模型也挑中 {sum(bool(c.get('ai')) for c in sc_cands)} 个）")
        if dmread.enabled(self.cfg):
            every = sorted(every + self._dmread(scs, matches, log), key=lambda c: c["start"])
        for i, c in enumerate(every, 1):
            c["id"] = f"c{i:02d}"
        self.raw_log.close()
        return every


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def run_highlight(rec: Recording, force: bool = False) -> list[dict]:
    out = rec.p("candidates.json")
    if out.exists() and not force:
        from .session import load_json
        return load_json(out)["candidates"]
    finder = Finder(rec)
    if rec.cfg["topics"]["enabled"]:
        finder.topics = topics.for_highlight(rec)
    cands = finder.run()
    info = {"model": finder.llm.label, "style": styles.label(finder.style), "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    from .follow import _human, _touched, publish

    with store.locked(rec):  # 选片要好几分钟（处理录播时前面还有整场转写）：这期间审核页面里通过 / 改过的、人切的不能整份盖掉
        old = store.load(rec).get("candidates", []) if out.exists() else []
        if any(_touched(c) or _human(c) for c in old):
            publish(rec, cands, partial=False)  # 和跟直播重算候选一样合并：对得上的沿用编号和审核结果，审核过的、人做的留着
            doc = store.load(rec)
            store.save(rec, {**doc, **info})
            return doc["candidates"]
        store.save(rec, {**info, "candidates": cands})
    return cands


@usage.scoped  # 调模型的用量记在这场录播名下
def add_longs(rec: Recording, dry_run: bool = False, log=print) -> list[dict]:
    """已经定稿的场次补问长片段（asoul-cut long）：每个选片窗口问一次 ask_long，已经推荐过的 = candidates.json 里现在有的
    （加上这次前面窗口问出来的）；按定稿的规矩去重、打分、每小时放出几个，和已有的长片段重叠的不重复加。不动别的候选。
    返回加上的（dry_run 只问不存）。原始输出接着写进 highlight_raw.jsonl（不清空）。"""
    if not rec.has("transcript.json") or not rec.has("candidates.json"):
        raise ValueError("还没有转写或候选：先 asoul-cut prepare（或者等跟直播定稿）")
    f = Finder(rec, append_log=True)
    f.h = {**f.h, "long": True}
    if rec.cfg["topics"].get("enabled"):
        f.topics = topics.Index.load(rec, f.segs)  # 有现成的话题时间线就用（不重新分，不花钱）
    have = store.load(rec).get("candidates", [])
    got: list[dict] = []
    wins = f.windows()
    for n, (t0, t1) in enumerate(wins, 1):
        g = f.ask_long(t0, t1, have + got)
        log(f"  长片段 {n}/{len(wins)} {media.fmt_ts(t0)}–{media.fmt_ts(t1)}: {len(g)} 个"
            + "".join(f"\n      {media.fmt_ts(c['start'])}–{media.fmt_ts(c['end'])} {c['title']}" for c in g))
        got += g
    longs = f._longs(got, log)
    if dry_run:
        return longs
    with store.locked(rec):
        doc = store.load(rec)
        old = [c for c in doc["candidates"] if c.get("source") == LONG]
        new = [c for c in longs if not any(min(c["end"], o["end"]) - max(c["start"], o["start"])
                                           > 0.5 * min(c["end"] - c["start"], o["end"] - o["start"]) for o in old)]
        n = max([int(c["id"][1:]) for c in doc["candidates"] if str(c.get("id", ""))[1:].isdigit()] + [0])
        for c in new:
            n += 1
            c["id"] = f"c{n:02d}"
        doc["candidates"] = sorted(doc["candidates"] + new, key=lambda c: c["start"])
        store.save(rec, doc)
    log(f"  加了 {len(new)} 个长片段" + (f"（{len(longs) - len(new)} 个和已有的长片段重叠，没加）" if len(longs) > len(new) else ""))
    return new


def merge_across(rec: Recording, log=print) -> int:
    """同一场直播被录播姬切成几个文件时，交界处同一话题的两个候选合成一个跨文件候选：存在前一个文件里（parts 的第二段
    带后一个文件的 rid），后一个文件里的那个标 status=merged、merged_into 记下并到了哪里。

    rec 定稿后调用，看它和前后相邻的文件；两边都定稿了才做，审核过的不动，已经是多段的不再合。返回合并了几处。
    """
    cfg = rec.cfg
    h = cfg["highlight"]
    if not h.get("merge"):
        return 0
    g = stream.group_of(cfg, rec.id) or []
    n = 0
    for (ra, ta), (rb, tb) in zip(g, g[1:]):
        if rec.id not in (ra.id, rb.id):
            continue
        da, db = store.load(ra), store.load(rb)
        from .dmtime import lost

        gap = tb - (ta + ra.duration + lost(ra)[0])  # 前一个文件中途缺过画面的，真实结束时间要加上缺的那些秒
        if da.get("partial") or db.get("partial") or gap > h["merge_cross_gap_sec"]:
            continue
        # 回应SC、读弹幕这种按规则一条一条出的候选不参加合并（和别的候选重叠是正常的）
        free = lambda c: c.get("status") == "pending" and not c.get("parts") and c.get("source") not in ("sc", "dmread", "collection")  # noqa: E731
        a = max((c for c in da["candidates"] if free(c) and c["end"] >= ra.duration - h["merge_edge_sec"]),
                key=lambda c: c["end"], default=None)
        b = min((c for c in db["candidates"] if free(c) and c["start"] <= h["merge_edge_sec"]),
                key=lambda c: c["start"], default=None)
        if not a or not b or (a["end"] - a["start"]) + (b["end"] - b["start"]) > h["max_clip_sec"]:
            continue
        middle = f"    （直播断开重连，两个录播文件之间约 {max(gap, 0):.0f} 秒没有录到；后一段的时间从新文件的 0 秒算起）"
        block = merge_block("p1", a, b, load_named(ra), load_named(rb), middle)
        try:
            d = judge_merge(make_llm(cfg, "highlight"), header_for(ra), [block]).get("p1") or {}
        except Exception as e:  # noqa: BLE001 — 合并是锦上添花
            log(f"  跨文件合并失败，跳过：{e}")
            continue
        if not d.get("same"):
            continue
        key = f"{ra.id}/{a['id']}"

        def own(c: dict, d=d, b=b, rb=rb):
            c["merged_from"] = [snapshot(c), {**snapshot(b), "rid": rb.id, "id": b["id"]}]
            c["parts"] = [{"s": c["start"], "e": c["end"]}, {"rid": rb.id, "s": b["start"], "e": b["end"]}]
            c["title"] = d.get("title") or c["title"]
            c["summary"] = d.get("summary") or c.get("summary", "")
            c["reason"] = f"跨录播文件合并：{c.get('reason', '')}；{b.get('reason', '')}"
            c["source"] = "merged"
            if not b.get("dropped"):
                c.pop("dropped", None)

        store.update(ra, a["id"], own)
        store.update(rb, b["id"], lambda c, key=key: c.update(status="merged", merged_into=key))
        log(f"  跨文件合并：{key} + {rb.id}/{b['id']}")
        n += 1
    return n
