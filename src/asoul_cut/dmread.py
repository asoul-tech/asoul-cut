"""读弹幕：在转写里找主播念出某条普通弹幕的地方，出「互动·读弹幕」候选；成片里可以贴一个弹幕气泡卡片（默认关）。

"

- 比对（match）：规则，不调模型。复用念 SC 的比对（sc.tokens / _best_windows / _span：拼音二元组、同音字算对上、
  开始念的时间精确到字）。弹幕太短的（规范化后不到 min_chars 个字）、哈哈哈 / 草 / 纯符号、表情弹幕、天选这类自动弹幕不参与。
  「有人说…」「弹幕问…」这类引导语、念了发送人名字加分。
- 区分几种情况（关键）：同一处主播说的话，把和它对得上的弹幕都找出来，按「弹幕收到的时间」比「主播开始说的时间」早多少分前后：
    读弹幕   前面（早 lead 秒以上）有一两个人发，后面没有刷起来
    复读     前面一个都没有（主播先说、弹幕跟着刷；弹幕发出前 said_sec 秒内主播已经说过这句的也算）；
             或者主播说完 echo_sec 秒内同一句暴增（后面 ≥ echo_n 人、而且是前面的两倍以上）
    刷梗     主播说之前同一句已经有 flood_n 个人以上在发，主播是跟着念梗，不算念某一条
    跟唱     同一个人两分钟内被「念」了 sing_n 次以上：他在发歌词 / 电影台词（主播唱歌、看电影），不是主播在念他
  提前量怎么定的：录播姬收到弹幕的时间比 B 站给的发送时间晚 1～3 秒；录播画面又比弹幕晚，
  单播（手机竖屏 / ASMR / 看电影）主播看到弹幕马上念，转写里念的时间比弹幕晚 14～22 秒（集中在 15～18 秒），3D 团播晚 8～20 秒；
  观众跟着主播刷的弹幕最早在主播开口前 2 秒（转写时间有误差），大多在开口后 0～14 秒。所以默认至少早 lead_sec（7）秒；
  每场再按初判的结果量一次（calibrate：单播挤在一起，量出来 11.5～12.9 秒），比这还早对上的不可能是念的（主播开口时那条还没发出来）。
- 候选（candidates）：一处读弹幕一个候选，从开始念到回应说完（同 sc.py：停顿超过 reply_gap_sec 或念完后 max_reply_sec 封顶，
  不越过下一处读弹幕的开头，最短 shortest_sec），和别的候选重叠是正常的，不去重、不合并。category = 互动、cat_sub = 读弹幕、
  source = dmread，候选的 dmread 里记弹幕原文、发送人、发出时间、开始念的时间、前后各有几条一样的。
- 卡片（card_png / overlays）：比 SC 卡片轻的弹幕气泡（半透明深色圆角框 + 名字 + 原文，不联网拉头像），画法、贴多久
  （sc.card_sec：念完 + 2 秒和按字数读完取较晚的）和 SC 卡片一样；默认不贴，审核页面「念到的弹幕」里勾上才贴（候选的 dm_card）。
"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from pathlib import Path

from . import cut, media, sc
from .session import Recording, load_json, save_json
from .transcript import is_echo, lead_in, norm_text, tail_out

CATEGORY = "互动"
SUB = "读弹幕"
SOURCE = "dmread"
FILE = "dmread.json"

# 只是笑、语气词、符号、数字刷屏的弹幕（规范化以后整条都是这些字）不参与
NOISE = re.compile(r"[哈hH啊嘿嘻呵哦噢嗯呜草wWaA2３3６6？?！!。.…~～]+")
# 引导语：「有人说」「弹幕问」「xx 说」——念的那句前面紧挨着这些
LEAD_WORDS = re.compile(r"(有人|弹幕|有宝宝|宝宝们?|观众|大家|有个人?|这位|还有人?)(在|都)?(说|问|讲|喊|叫|写)")
LEAD_TAIL = re.compile(r"(说|问|讲|喊|写)(道|了|着)?$")


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("dmread", {}).get("enabled", False))


# ---------- 比对 ----------

def eligible(e: dict, min_chars: int) -> bool:
    """这条弹幕能不能参与比对：普通弹幕、不是表情 / 自动弹幕，规范化后至少 min_chars 个字，不是只有笑和语气词。"""
    if e.get("k") != "dm" or e.get("emo") or e.get("auto"):
        return False
    t = norm_text(e.get("x") or "")
    if len(t) < min_chars or len(set(t)) <= 2:
        return False
    return not NOISE.fullmatch(t)


def _key(e: dict) -> str:
    # 按 XML 里的原时间认（t_raw：录播缺过画面时 t 换成了画面时间，dmtime.py）：换算前后、换算的数变了，认的都是同一条
    return f"{float(e.get('t_raw', e['t'])):.3f}:{e.get('u', '')}"


def _sim(a: set, b: set) -> float:
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def _lead_in(segs: list[dict], i: int, a: float) -> bool:
    """念的那句前面紧挨着「有人说 / 弹幕问 / xx 说」：开始念之前同一句里的字 + 上一句（相隔 3 秒以内）的结尾。"""
    s = segs[i]
    t = s["t"]
    frac = (a - s["s"]) / max(s["e"] - s["s"], 0.1)
    before = norm_text(t)[: max(0, int(len(norm_text(t)) * frac + 0.5))]
    if i > 0 and s["s"] - segs[i - 1]["e"] <= 3:
        before = norm_text(segs[i - 1]["t"])[-8:] + before
    before = before[-10:]
    return bool(LEAD_TAIL.search(before) or LEAD_WORDS.search(before))


def calibrate(delays: list[float], c: dict) -> float:
    """这场「主播最快多久念到」：录播画面比弹幕晚多少因场而异，
    比这还早就对上的不可能是念的（主播开口时这条弹幕还没发出来），是快的观众跟着刷、或者碰巧说了一样的话。
    单播主播看到弹幕马上念，初判的读弹幕「发出到开始念」挤在一起（4 场里单播 66%～81% 落在 6 秒以内，3D 团播 53%）：找最密的 6 秒，
    往前让 2.5 秒。散开的（团播几个人边聊边看，10～20 秒都有）找不准，只用 lead_sec；样本不到 calib_min 个、calibrate 关着也一样。"""
    lead = float(c["lead_sec"])
    xs = sorted(d for d in delays if d >= lead)
    if not c.get("calibrate", True) or len(xs) < c["calib_min"]:
        return lead
    n, best = max(((sum(1 for d in xs if x0 <= d < x0 + 6), -x0) for x0 in xs))
    if n < c["calib_share"] * len(xs):
        return lead
    return round(min(max(lead, -best - 2.5), float(c["max_lead_sec"])), 1)


def match(events: list[dict], segs: list[dict], cfg: dict, scs_matches: dict | None = None,
          scs: list[dict] | None = None) -> dict:
    """规则比对：主播说的每一处话，和它对得上的弹幕有哪些、谁先谁后，分成 读弹幕 / 复读 / 刷梗 / 跟唱。
    返回 {"reads": [...], "echo": [...], "flood": [...], "sing": [...], "lead": 这场用的提前量}，每处 {i, j, s, read_end,
    dm（被念的那条，复读是最早那条）, before, after, users_before, users_after, conf, how, delay}；reads 另有 k / end（回应说完）、
    next / prev_end。scs_matches 是 sc.match 的结果：和念 SC 是同一处（时间重叠、内容一样）的不算。"""
    c = cfg["dmread"]
    out = {"reads": [], "echo": [], "flood": [], "sing": [], "lead": float(c["lead_sec"])}
    if not events or not segs:
        return out
    context = cfg.get("asr", {}).get("context", "")
    seg_toks = [[] if (context and is_echo(s["t"], context)) else sc.tokens(s["t"]) for s in segs]
    starts = [s["s"] for s in segs]
    index: dict[tuple, list[int]] = defaultdict(list)  # 二元组 → 出现在哪几句（先粗筛，省得每条弹幕都细比）
    for n, tk in enumerate(seg_toks):
        for bg in sc._bigrams(tk):
            index[bg].append(n)
    back, ahead = max(float(c["echo_sec"]), float(c["said_sec"])), float(c["window_sec"])
    min_conf = float(c["min_conf"])
    found = []  # (弹幕, 它的二元组, [(a, b, i, j, conf, how)]：主播说到它的每一处)
    for e in events:
        if not eligible(e, c["min_chars"]):
            continue
        t = float(e["t"])
        q = sc.tokens(e["x"])
        qb = sc._bigrams(q)
        if len(qb) < 3:
            continue
        lo, hi = bisect_left(starts, t - back - 10), bisect_right(starts, t + ahead)
        seen = {bg for bg in qb if any(lo <= n < hi for n in index.get(bg, ()))}
        if len(seen) < 0.6 * len(qb):
            continue
        spots = []
        for conf, i, j, _ in sc._best_windows(q, seg_toks, segs, lo, hi, c["max_read_sec"]):
            if conf < min_conf * 0.85:
                continue
            a, b, i2, j2 = sc._span(q, seg_toks, segs, i, j)
            if not (t - back <= a <= t + ahead) or any(abs(a - s[0]) < 0.5 for s in spots):
                continue
            how = "原文"
            if _lead_in(segs, i2, a):
                conf, how = min(1.0, conf + 0.1), "原文+引导语"
            nr = sc._name_ratio(sc._bigrams(sc.tokens(e.get("u", ""))), seg_toks, segs, starts, a)
            if nr >= 0.6:
                conf, how = min(1.0, conf + 0.15 * nr), how + "+名字"
            if conf >= min_conf:
                spots.append((a, b, i2, j2, round(conf, 3), how))
        if spots:
            found.append((e, qb, spots))
    sc_spans = []
    if scs_matches and scs:
        by = {s["key"]: s for s in scs}
        sc_spans = [(m["s"], m["read_end"], sc._bigrams(sc.tokens(by[k]["text"]))) for k, m in scs_matches.items() if k in by]
    res = _classify(found, segs, c, out["lead"], sc_spans)
    lead = calibrate([r["delay"] for r in res["reads"]], c)
    if lead > out["lead"]:  # 第一遍认出来的跟唱段落（谁在发歌词、什么时候）第二遍照样算跟唱
        res = _classify(found, segs, c, lead, sc_spans, [(r["s"] - 30, r["s"] + 30) for r in res["sing"]])
    out.update(res, lead=lead)
    _replies(out["reads"], segs, c)
    return out


def _classify(found: list, segs: list[dict], c: dict, lead: float, sc_spans: list, singing: list = ()) -> dict:
    """按这场的提前量 lead 把对上的弹幕归到主播说的一处处话，再分 读弹幕 / 复读 / 刷梗 / 跟唱。
    singing：已经认出来在跟唱的时间段（这里面的「读弹幕」都算跟唱）。"""
    said_sec, echo_sec = float(c["said_sec"]), float(c["echo_sec"])
    hits = []
    for e, qb, spots in found:
        t = float(e["t"])
        # 主播在这条弹幕「之前」said_sec 秒内已经说过（开口时这条还没发出来：开始说的时间早于 弹幕 + lead）：弹幕是跟着刷 / 学她说的，
        # 算到最近说的那处；否则算到之后第一次说到它的地方（主播看到弹幕念出来）
        said = [s for s in spots if t - said_sec <= s[0] < t + lead]
        later = [s for s in spots if s[0] >= t + lead]
        s = max(said, key=lambda s: s[0]) if said else min(later, key=lambda s: s[0]) if later else None
        if s:
            hits.append((e, qb, *s))
    # 归成一处一处：时间重叠、说的差不多的算同一处
    groups: list[dict] = []
    for e, qb, a, b, i, j, conf, how in sorted(hits, key=lambda h: h[2]):
        # 从同一处开始念的优先算一处，其次是时间重叠里说得最像的
        near = [(any(abs(a - m["a"]) < 1 for m in g["m"]), _sim(qb, g["qb"]), -n, g) for n, g in enumerate(groups[-6:])
                if a <= g["b"] + 1 and b >= g["a"] - 1]
        near = [x for x in near if x[0] or x[1] >= 0.5]
        g = max(near, key=lambda x: x[:3])[3] if near else None
        if g is None:
            g = {"a": a, "b": b, "qb": qb, "m": []}
            groups.append(g)
        g["a"], g["b"] = min(g["a"], a), max(g["b"], b)
        g["m"].append({"e": e, "a": a, "b": b, "i": i, "j": j, "conf": conf, "how": how})
    out = {"reads": [], "echo": [], "flood": [], "sing": []}
    for g in groups:
        if any(a <= g["b"] and b >= g["a"] and _sim(g["qb"], qb) >= 0.5 for a, b, qb in sc_spans):
            continue  # 念的是 SC（SC 的原文也有人当弹幕发了）：回应SC 那边管
        before = [m for m in g["m"] if m["e"]["t"] <= m["a"] - lead]
        after = [m for m in g["m"] if m["a"] - lead < m["e"]["t"] <= m["a"] + echo_sec]  # 说完 echo_sec 秒内跟着发的
        ub = {m["e"].get("u", "") for m in before}
        ua = {m["e"].get("u", "") for m in after}
        if not before:
            kind = "echo"
        elif len(ub) >= c["flood_n"]:
            kind = "flood"
        elif len(ua) >= c["echo_n"] and len(ua) >= 2 * len(ub):
            kind = "echo"
        else:
            kind = "reads"
        # 被念的那条：前面的里面匹配度最高的，一样高取离开始念最近的；复读取最早的那条弹幕
        pick = (max(before, key=lambda m: (m["conf"], m["e"]["t"])) if before else min(after or g["m"], key=lambda m: m["e"]["t"]))
        e = pick["e"]
        out[kind].append({
            "i": pick["i"], "j": pick["j"], "s": round(pick["a"], 2), "read_end": round(pick["b"], 2), "seg_s": segs[pick["i"]]["s"],
            "dm": {"key": _key(e), "t": round(float(e["t"]), 3), "user": e.get("u", ""), "text": (e.get("x") or "").strip()},
            "before": len(before), "after": len(after), "users_before": len(ub), "users_after": len(ua),
            "conf": pick["conf"], "how": pick["how"], "delay": round(pick["a"] - float(e["t"]), 1)})
    # 跟唱 / 跟台词：同一个人 sing_sec 秒内被「念」了 sing_n 次以上——是在发歌词（主播唱歌）、电影台词，不是主播在念他的弹幕
    by_user: dict[str, list[dict]] = defaultdict(list)
    for r in out["reads"]:
        by_user[r["dm"]["user"]].append(r)
    sing = {id(r) for r in out["reads"] if any(a <= r["s"] <= b for a, b in singing)}
    for rs in by_user.values():
        rs.sort(key=lambda r: r["s"])
        for x in range(len(rs)):
            near = [r for r in rs if abs(r["s"] - rs[x]["s"]) <= c["sing_sec"]]
            if len(near) >= c["sing_n"]:
                sing |= {id(r) for r in near}
    out["sing"] = [r for r in out["reads"] if id(r) in sing]
    out["reads"] = [r for r in out["reads"] if id(r) not in sing]
    return out


def _replies(reads: list[dict], segs: list[dict], c: dict) -> None:
    """每处读弹幕回应到哪：念完往后接着说，停顿超过 reply_gap_sec、或念完后超过 max_reply_sec 就算说完，
    不越过下一处读弹幕开始念的地方；太短往后补到 min_clip_sec（只补在这之前开始说的句子）。"""
    reads.sort(key=lambda r: r["s"])
    for x, r in enumerate(reads):
        i, j = r["i"], r["j"]
        nxt = next((o["s"] for o in reads[x + 1:] if o["s"] > r["s"] + 0.5), None)
        lim = nxt if nxt is not None else float("inf")
        k = j
        while k + 1 < len(segs) and segs[k + 1]["s"] < lim and segs[k + 1]["s"] - segs[k]["e"] <= c["reply_gap_sec"] \
                and segs[k + 1]["e"] - segs[j]["e"] <= c["max_reply_sec"]:
            k += 1
        while k + 1 < len(segs) and segs[k + 1]["s"] < min(lim, segs[i]["s"] + c["min_clip_sec"]) \
                and segs[k]["e"] - segs[i]["s"] < c["min_clip_sec"]:
            k += 1
        r["k"] = k
        r["end"] = round(max(min(segs[k]["e"], lim), r["read_end"]), 2)
        if nxt is not None:
            r["next"] = round(nxt, 2)
        if x:
            r["prev_end"] = round(reads[x - 1]["read_end"], 2)


# ---------- 候选 ----------

def item(r: dict) -> dict:
    """候选里记的一条被念的弹幕：原文、发送人、发出时间、开始念 / 念完的时间、比对方式、前后各有几条一样的。"""
    d = r["dm"]
    return {"key": d["key"], "user": d["user"], "text": d["text"], "t": d["t"], "read": round(r["s"], 3),
            "read_end": round(r["read_end"], 3), "conf": r["conf"], "how": r["how"], "before": r["users_before"],
            "after": r["users_after"]}


def _score(r: dict) -> int:
    reply = r["end"] - r["read_end"]
    return 3 + (reply >= 10) + (reply >= 30) + ("引导语" in r["how"]) + ("名字" in r["how"])


def candidates(cfg: dict, reads: list[dict], segs: list[dict], duration: float) -> list[dict]:
    """每处读弹幕一个「互动·读弹幕」候选（同 sc.candidates：从开始念的那句开头切，结尾不越过下一个候选的开头，最短 shortest_sec）。"""
    h, c = cfg["highlight"], cfg["dmread"]
    starts = [s["s"] for s in segs]
    rows = []
    for r in sorted(reads, key=lambda r: r["s"]):
        st = r.get("seg_s", r["s"])
        if r["s"] - st > 8:  # 那句前面说了很久别的：从念之前 2 秒切
            start = r["s"] - 2 - h["pad_before"]
        else:  # 从那句开头切，余量只留在句间停顿里（transcript.lead_in）
            start = lead_in(segs, r["i"], h["pad_before"]) if "i" in r and 0 <= r["i"] < len(segs) else st - h["pad_before"]
        lo = r.get("prev_end")
        if lo is not None and start < lo <= r["s"]:
            start = lo
        rows.append((r, max(0.0, start)))
    out = []
    for x, (r, start) in enumerate(rows):
        k = r.get("k")
        if k is not None and 0 <= k < len(segs) and abs(r["end"] - segs[k]["e"]) < 0.01:  # 说到第 k 句末尾：不切进下一句
            end = tail_out(segs, k, h["pad_after"], duration)
        else:
            end = min(duration, r["end"] + h["pad_after"])
        cap = min((s for _, s in rows[x + 1:] if s > start + 0.5), default=None)
        if cap is not None:
            end = min(end, cap)
        end = max(end, min(duration, start + c["shortest_sec"]))
        reply = max(0.0, min(r["end"], end) - r["read_end"])
        d = r["dm"]
        short = d["text"] if len(d["text"]) <= 30 else d["text"][:28] + "……"
        last = max(r["i"], bisect_left(starts, end) - 1)
        why = (f"弹幕发出后 {r['delay']:.0f} 秒念到（按{r['how']}比对，匹配度 {r['conf']:.2f}；之前发这句的 {r['users_before']} 人、"
               f"念完以后跟着发的 {r['users_after']} 人）")
        out.append({
            "start": round(start, 2), "end": round(end, 2), "start_line": r["i"], "end_line": min(r["k"], last),
            "title": f"读弹幕：{short}", "summary": f"念了观众 {d['user']} 的弹幕：{d['text']}",
            "reason": f"{why}，念完又说了 {reply:.0f} 秒",
            "category": CATEGORY, "cat_sub": SUB, "cat_src": "rule", "cat_rule": SOURCE, "cat_why": why,
            "llm_score": _score({**r, "end": min(r["end"], end)}), "source": SOURCE, "dmread": [item(r)],
        })
    return out


def limit(cfg: dict, cands: list[dict], duration: float) -> None:
    """每小时最多留 per_hour 个（0 = 不限），按回应长度 + 引导语 / 名字的分（llm_score）和弹幕热度（score）排，其余标落选（原地改）。"""
    n = int(cfg["dmread"].get("per_hour") or 0)
    if n <= 0:
        return
    keep = max(1, round(n * duration / 3600))
    ranked = sorted(cands, key=lambda c: (-c.get("llm_score", 0), -(c.get("score") or 0), c["start"]))
    for x, c in enumerate(ranked):
        if x >= keep:
            c["dropped"] = True
        else:
            c.pop("dropped", None)


def load_events(rec: Recording) -> list[dict]:
    """这场的弹幕事件：有 XML 读 XML，
    没有才用 danmaku.json。"""
    from . import danmaku_render

    return danmaku_render.events(rec)[0]


def run(rec: Recording, segs: list[dict] | None = None, events: list[dict] | None = None) -> dict:
    """比对整场（读 danmaku.json、转写、sc.json 的念 SC 位置），结果写 dmread.json 并返回。"""
    from .transcript import load_named

    cfg = rec.cfg
    segs = segs if segs is not None else load_named(rec)
    events = events if events is not None else load_events(rec)
    scs, sm = [], {}
    if sc.enabled(cfg) and rec.has("sc.json"):
        d = load_json(rec.p("sc.json"))
        scs, sm = d.get("scs", []), d.get("matches", {})
    res = match(events, segs, cfg, sm, scs)
    save(rec, res)
    return res


def save(rec: Recording, res: dict) -> None:
    """dmread.json：这场的读弹幕 / 复读 / 刷梗。审核页面、出片时别的候选也能查到范围里念了哪几条弹幕。"""
    save_json(rec.p(FILE), {"version": 1, **res})


def add_candidates(rec: Recording, log=print) -> int:
    """已经定稿的场次补上读弹幕候选（只用规则、新编号、已经有的不重复加、审核过的不动）。返回加了几个。"""
    from . import highlight, store
    from .danmaku import Danmaku
    from .transcript import load_named

    cfg = rec.cfg
    if not enabled(cfg) or not rec.has("transcript.json") or not rec.has("candidates.json"):
        return 0
    segs = load_named(rec)
    res = run(rec, segs)
    new = candidates(cfg, res["reads"], segs, rec.meta["duration"])
    dm = Danmaku.load(rec) if rec.has("danmaku.json") else None
    if dm is not None:
        for c in new:
            highlight.score_with(dm, cfg["highlight"], c)
    stat = f"念了 {len(res['reads'])} 处，排除复读 {len(res['echo'])} 处、刷梗 {len(res['flood'])} 处"
    with store.locked(rec):
        doc = store.load(rec)
        have = {x["key"] for c in doc["candidates"] for x in c.get("dmread") or []}
        new = [c for c in new if c["dmread"][0]["key"] not in have]
        if not new:
            log(f"  读弹幕：{stat}，候选都有了")
            return 0
        old = [c for c in doc["candidates"] if c.get("source") == SOURCE]
        limit(cfg, old + new, rec.meta["duration"])
        for c in old:  # 已经审过的不算落选
            if c.get("status", "pending") != "pending":
                c.pop("dropped", None)
        n = max([int(c["id"][1:]) for c in doc["candidates"] if str(c.get("id", ""))[1:].isdigit()] + [0])
        for c in new:
            n += 1
            c["id"] = f"c{n:02d}"
            c["status"] = "pending"
            if doc.get("style"):
                c["style"] = doc["style"]
        doc["candidates"] = sorted(doc["candidates"] + new, key=lambda c: c["start"])
        store.save(rec, doc)
    log(f"  读弹幕：{stat}，新加 {len(new)} 个候选")
    return len(new)


# ---------- 别的地方用的 ----------

def matched(rec: Recording) -> list[dict]:
    """dmread.json 里的读弹幕（item 格式），没有就是空。"""
    f = rec.work / FILE
    if not f.exists():
        return []
    d = sc._read_saved(str(f), f.stat().st_mtime)
    return [item(r) for r in d.get("reads", [])]


def of_cand(rec: Recording, c: dict) -> list[dict]:
    """这条候选范围里念到的弹幕（候选自己记的 dmread + dmread.json 里开始念的时间落在某一段里的），
    带 rid、at（在成片里第几秒开始念）、hi（那一段在成片里的结尾），按 at 排好。"""
    pieces, _, _ = cut.layout(rec, c)
    pool: dict[str, dict] = {}
    for it in c.get("dmread") or []:
        pool[it["key"]] = {**it, "rid": it.get("rid") or rec.id}
    for p in pieces:
        for it in matched(p.rec):
            pool.setdefault(it["key"], {**it, "rid": p.rec.id})
    out = []
    for it in pool.values():
        for p in pieces:
            if p.rec.id == it["rid"] and p.s - 0.5 <= it["read"] < p.e - 1:
                out.append({**it, "at": round(p.out + max(it["read"] - p.s, 0.0), 2), "hi": round(p.hi, 2)})
                break
    return sorted(out, key=lambda x: x["at"])


def title_block(rec: Recording, c: dict) -> str:
    """起标题、歪曲检查时交代这段在念观众的弹幕（不给发送人名字）。"""
    try:
        items = of_cand(rec, c) if enabled(rec.cfg) or c.get("dmread") else []
    except Exception:  # noqa: BLE001 — 只是补充背景，算不出来就不给
        return ""
    if not items:
        return ""
    rows = "\n".join(f"- [片段内 {media.fmt_ts(it['at'])}] 弹幕：{it['text']}" for it in items[:8])
    return ("这段里主播在念观众发的弹幕。转写里念出来的弹幕原文是观众写的、不是主播自己的话，标题和简介不要写成主播说的：\n" + rows)


# ---------- 弹幕气泡卡片 ----------

def card_on(cfg: dict, c: dict) -> bool:
    """这条候选成片里贴不贴弹幕气泡：默认不贴（dmread.card），审核页面勾了（候选的 dm_card）才贴。"""
    v = c.get("dm_card")
    return v if isinstance(v, bool) else bool(cfg.get("dmread", {}).get("card", False))


MOSAIC = "dm_mosaic"  # 候选里气泡打码的字段（dm_mosaic 整条、dm_mosaic_pick 单条，判断是 sc.mosaic_wanted）


def cards(rec: Recording, c: dict) -> list[dict]:
    """成片里要贴的气泡：范围里念到的弹幕从开始念的时候贴 sc.card_sec 秒（和 SC 卡片同一个规则），不出这一段；
    接连几条时下一张出来前上一张先撤，挨得不到 1 秒的不贴。返回 of_cand 的条目加 until。"""
    if not card_on(rec.cfg, c):
        return []
    items = of_cand(rec, c)
    pieces, _, _ = cut.layout(rec, c)
    total = cut.total(pieces)
    out = []
    nxt = float("inf")
    for it in reversed(items):
        b = min(it["at"] + sc.card_sec(rec.cfg, it), it["hi"], total, nxt)
        if b - it["at"] >= 1:
            out.append({**it, "until": round(b, 2)})
            nxt = it["at"]
    return out[::-1]


def cards_digest(rec: Recording, c: dict) -> str:
    try:
        got = cards(rec, c)
    except Exception:  # noqa: BLE001
        return ""
    if not got:
        return ""
    # 打码的多记一项（没打码的和以前的指纹一样，老记录不算改过）
    key = [[x["key"], x["at"], x["until"], *([1] if sc.mosaic_wanted(c, x["key"], MOSAIC) else [])] for x in got]
    return hashlib.sha1(json.dumps(key).encode()).hexdigest()[:12]


# 打码用的颜色：小圆点是 B 站蓝的深浅几档，名字那条是灰的（气泡是半透明深色底）
_DOT_TONES = ("#00618A", "#0080B0", "#00A1D6", "#4FBDE3", "#006F99")
_NAME_TONES = ("#7D8896", "#929DAB", "#A8B3C1", "#BEC8D4", "#6A7584")


def card_png(cfg: dict, it: dict, width: int, max_lines: int = 3, mosaic: bool = False):
    """画一个弹幕气泡（RGBA）：半透明深色圆角框，第一行小号的发送人名字（前面一个小圆点头像：名字第一个字），下面白字原文。
    比 SC 卡片轻：不拉头像、没有金额和配色。width 是气泡本身的宽，四周留阴影的边。
    mosaic：小圆点和名字换成马赛克（和 SC 卡片一样是按发出时间生成的色块，名字那条宽度固定），原文照常。"""
    from PIL import Image, ImageDraw, ImageFilter

    u = width / 400
    pad, rad, sh = round(12 * u), round(14 * u), round(6 * u)
    f_name, f_msg = sc._font(round(16 * u), True), sc._font(round(20 * u), False)
    name = sc._clean(it.get("user", ""), f_name) or "观众"
    msg = sc._clean(it.get("text", ""), f_msg)
    lines = sc._wrap(msg, f_msg, width - 2 * pad, max_lines) if msg else []
    lh = round(28 * u)
    head = round(30 * u)
    H = pad + head + lh * max(len(lines), 1) + pad - round(4 * u)
    W2, H2 = width + 2 * sh, H + 2 * sh
    im = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((sh, sh + round(2 * u), sh + width, sh + H + round(2 * u)), rad, fill=(0, 0, 0, 70))
    im = Image.alpha_composite(im, shadow.filter(ImageFilter.GaussianBlur(sh / 2)))
    card = Image.new("RGBA", (width, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, width - 1, H - 1), rad, fill=(24, 26, 32, 178), outline=(255, 255, 255, 60), width=max(1, round(u)))
    a = round(22 * u)
    ax, ay = pad, pad + (head - a) // 2 - round(2 * u)
    seed = f"{it.get('t', 0)}"  # 发出时间（公开的），不用名字
    if mosaic:
        mask = Image.new("L", (a * 4, a * 4), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, a * 4 - 1, a * 4 - 1), fill=255)
        card.paste(sc._mosaic_tile(a, a, max(2, round(a / 4)), seed, _DOT_TONES), (ax, ay), mask.resize((a, a), Image.LANCZOS))
    else:
        d.ellipse((ax, ay, ax + a, ay + a), fill=(0, 161, 214, 255))  # B 站蓝的小圆点
        f_a = sc._font(round(a * 0.56), True)
        ch = name[0]
        d.text((ax + (a - f_a.getlength(ch)) / 2, ay + a * 0.16), ch, font=f_a, fill="white")
    tx = ax + a + round(8 * u)
    nm = name
    while nm and f_name.getlength(nm) > width - tx - pad:
        nm = nm[:-1]
    if nm != name:
        nm = nm[:-1] + "…"
    if mosaic:
        card.paste(sc._mosaic_tile(min(round(96 * u), width - tx - pad), round(16 * u), max(2, round(5 * u)), seed + "n", _NAME_TONES),
                   (tx, ay + round(3 * u)))
    else:
        d.text((tx, ay + round(1 * u)), nm, font=f_name, fill=(200, 214, 230, 255))
    y = pad + head
    for line in lines:
        d.text((pad, y), line, font=f_msg, fill="white")
        y += lh
    im.alpha_composite(card, (sh, sh))
    return im


def overlays(rec: Recording, c: dict, out_dir: Path, name: str, size: tuple[int, int], log=print,
             below: bool = False) -> list[dict]:
    """给出片准备弹幕气泡：画好 PNG 存到 out_dir/<name>_dmc<n>.png，返回 cut.overlay_chain 要的 [{file, at, until, x, y}]。
    位置和 SC 卡片同一边（sc.place），这条候选同时贴 SC 卡片时（below）往下挪，不叠在一起。出错只提示、不贴，不挡出片。"""
    try:
        got = cards(rec, c)
    except Exception as e:  # noqa: BLE001
        log(f"  弹幕气泡跳过：{e}")
        return []
    w, h = size
    cw, x, y = sc.place(w, h, rec.cfg)
    cw = int(cw * 0.85)
    if below:
        y += int(h * (0.13 if h > w else 0.24))
    if rec.cfg["sc"].get("card_pos") == "right":
        x = w - cw - int(w * 0.025)
    out = []
    for n, it in enumerate(got):
        try:
            im = card_png(rec.cfg, it, cw, mosaic=sc.mosaic_wanted(c, it["key"], MOSAIC))
        except Exception as e:  # noqa: BLE001
            log(f"  弹幕气泡没画成，跳过：{e}")
            continue
        if y + im.height > h * 0.72:
            k = (h * 0.72 - y) / im.height
            im = im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))))
        f = f"{name}_dmc{n}.png"
        im.save(out_dir / f)
        sh = round(6 * cw / 400)
        out.append({"file": f, "at": it["at"], "until": it["until"], "x": x - sh, "y": y - sh})
    if out:
        log(f"  贴 {len(out)} 个弹幕气泡")
    return out
