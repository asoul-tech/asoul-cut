"""SC（醒目留言）联动：在转写里找主播念 / 回应 SC 的地方，出「回应SC」候选；成片里贴一张 B 站样式的 SC 卡片。

可能有部分需要
想知道谁发了 SC……只要弹幕数据拉取到了 SC 并且我们能 match 到，就可以专门做一个这样的片段。"

- 匹配（match）：规则，不调模型。SC 发出后 window_sec 秒内，在转写里找念出 SC 原文的地方：按拼音二元组比（同音字、前后鼻音、
  平翘舌都算对上；长 SC 只念了开头也算），念了发送人名字加分；同一句转写只算给一条 SC（几个人发了一样的话只算一条），
  在窗口里到处都对得上的常见说法（「晚安」「五周年快乐」）打折。
- 候选（candidates）：一条候选只对应一条 SC：
  从开始念这条到回应说完（停顿超过 reply_gap_sec、或念完后 max_reply_sec 封顶），不越过下一条候选的开头，接连念的几条首尾相接；
  太短的也单独成条（最短 shortest_sec）。category = 回应SC、source = sc；和别的候选重叠是正常的，不去重、不合并；
  对上了就都留着，不标落选、不限每小时几个。定位时把这段时间的 SC 和比对到的位置
  交给模型（prompt_block），模型挑的「回应SC」片段并进对应的规则候选（标题、摘要、打分用模型的）。
- 卡片（card_png / overlays）：Pillow 画 PNG，颜色用 SC 自带的 B 站配色（没有就按金额档位 TIERS），ffmpeg overlay 贴上，
  压在字幕下面一层，不挡底部字幕；四种成片版本都贴（出片时「SC」开关关了就一张都不贴，render.render_output 的 sc_on）。

  · 这段回应的（of_cand）：在开始念的时候贴。在审核页面里单独勾了才贴（候选的 sc_pick；sc_card 是这一组的全贴 / 全不贴）。贴多久按字数和阅读速度算（card_sec：念完 + 2 秒、读完卡片要的时间，取较晚的），
    勾了几张时接连几张不重叠。
  · 这段时间发出的（sent_in：成片范围里发出、这条片段里没念的）：在发出的时候贴、停 sent_sec 秒（B 站给的停留时间更短就照它的），
    勾了才贴（sc_pick；sc_sent 是这一组的全贴）。主播回得慢，这段时间发的多半不是这段回应的。
  **两组默认都一张不贴**。
  卡片排在一列里（不加弹幕时在画面上方，加了弹幕在弹幕区下面的侧栏，region），同一时刻几张从上往下排、放不下先撤最早的（每张至少 MIN_SHOW 秒）。
  发送人名字一直画在卡片上（关掉头像也画）。
- 打码：每张 SC 单独选头像和名字打不打马赛克（候选的 sc_mosaic_pick；sc_mosaic 是整条的），内容和金额不打。
  马赛克是按这条 SC 的发出时间生成的色块，不是把真头像、真名字糊掉：真的像素一点都不进成片，也就还原不出来；打码的卡片不联网拉头像。
- 头像：录播姬 XML 的 SC 里带头像地址（B 站图床），联网下载、缓存在 avatar_dir；没有地址按 uid 查公开名片；拉不到用默认头像，
  不挡出片。只拉 B 站图床的图片。

参考了 lmdy-Official/Bilibili-SC-Monitor-Desktop 的思路（卡片 = 头像 + 名字 + 金额 + 内容，颜色直接用 SC 自带的）；
它仓库里没有 LICENSE 文件、package.json 写的是 GPL-3.0-or-later，所以只借思路，没有用它的代码。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from bisect import bisect_left, bisect_right
from functools import lru_cache
from pathlib import Path

from . import cut, media
from .session import Recording, load_json, save_json
from .transcript import is_echo, lead_in, norm_text, tail_out

CATEGORY = "回应SC"
SOURCE = "sc"

# 24611 条 SC 的 raw（background_color / background_bottom_color / background_price_color），同一档位颜色完全一致。
# SC 自带配色时用自带的，老的 danmaku.json 没存配色才按金额查这张表。
TIERS = [
    (2000, "#FFD8D8", "#AB1A32", "#C86A7A"),
    (1000, "#FFE7E4", "#E54D4D", "#EE8B8B"),
    (500, "#FFEAD2", "#E09443", "#E8AF79"),
    (100, "#FFF1C5", "#E2B52B", "#ECCF75"),
    (50, "#DBFFFD", "#427D9E", "#7DA4BD"),
    (0, "#EDF5FF", "#2A60B2", "#7497CD"),
]

THANKS = re.compile(r"谢|sc|醒目|老板", re.I)

FONTS_BOLD = ["C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/HarmonyOS_Sans_SC_Bold.ttf", "C:/Windows/Fonts/simhei.ttf",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc"]
FONTS = ["C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/HarmonyOS_Sans_SC_Regular.ttf", "C:/Windows/Fonts/simhei.ttf",
         "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"]


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("sc", {}).get("enabled", True))


# ---------- SC 列表 ----------

def from_events(events: list[dict]) -> list[dict]:
    """弹幕事件（danmaku.json / XmlTail）里的 SC，按发出时间排好。key = 发出时间 + uid（老数据没有 uid 用名字），全场唯一。"""
    out = []
    for e in events:
        if e.get("k") != "sc":
            continue
        uid = str(e.get("uid") or "")
        # key 按 XML 里的原时间（t_raw，见 dmtime.py）：录播缺过画面、换成画面时间以后，候选、人认的、勾的卡片照样认得出是哪条
        out.append({"key": f"{float(e.get('t_raw', e['t'])):.3f}:{uid or e.get('u', '')}", "t": float(e["t"]), "user": e.get("u", ""),
                    "uid": uid, "price": float(e.get("v") or 0), "text": (e.get("x") or "").strip(),
                    "dur": e.get("dur", 0), "colors": e.get("c") or {}, "face": e.get("face", "")})
    out.sort(key=lambda s: s["t"])
    return out


def load(rec: Recording, events: list[dict] | None = None) -> list[dict]:
    """这场录播的 SC。"""
    from .danmaku import parse_xml

    from .dmtime import fix_events

    if events is None:
        events = load_json(rec.p("danmaku.json")) if rec.has("danmaku.json") else []
    events = fix_events(rec, events)  # 录播中途缺过画面：按断点换成画面时间（已经换过的不再换）
    scs = from_events(events)
    if scs and not all(s["uid"] for s in scs) and rec.xml:
        try:
            scs = from_events(fix_events(rec, parse_xml(rec.xml, log=lambda s: None)))
        except OSError:
            pass
    return scs


def colors(sc: dict) -> dict:
    """卡片配色：SC 自带的优先，缺的按金额档位补。"""
    tier = next(t for t in TIERS if sc.get("price", 0) >= t[0])
    own = sc.get("colors") or {}
    return {"bg": own.get("bg") or tier[1], "bottom": own.get("bottom") or tier[2], "price": own.get("price") or tier[3]}


# ---------- 匹配 ----------

@lru_cache(maxsize=20000)
def _syl(ch: str) -> str:
    """一个字的读音（不带声调）：平翘舌、前后鼻音不分（转写常把「琳」写成「玲」、「乃」写成「奶」）；数字按中文读。"""
    if ch.isdigit():
        try:
            ch = "零一二三四五六七八九"[int(ch)]
        except (ValueError, IndexError):
            return ch
    if "\u4e00" <= ch <= "\u9fff":
        from pypinyin import lazy_pinyin

        p = lazy_pinyin(ch)[0]
        if p[:2] in ("zh", "ch", "sh"):
            p = p[0] + p[2:]
        if p.endswith("ng") and len(p) > 2:
            p = p[:-1]
        return p
    return ch


_CN = "零一二三四五六七八九"


def _num(m: re.Match) -> str:
    """SC 里的数字按念法换成汉字（转写写的是念出来的）：10 → 十、1496 → 一千四百九十六、50w → 五十万；
    像年份的四位数（2077）和更长的逐位念。"""
    s, wan = m[1], m[2]
    n = int(s)
    if len(s) > 4 or (len(s) == 4 and 1900 <= n <= 2099 and not wan) or (len(s) > 1 and s[0] == "0"):
        out = "".join(_CN[int(d)] for d in s)
    else:
        out = ""
        for d, unit in zip(f"{n:04d}", ("千", "百", "十", "")):
            if d != "0":
                out += _CN[int(d)] + unit
            elif out and not out.endswith("零"):
                out += "零"
        out = out.rstrip("零") or "零"
        if out.startswith("一十"):
            out = out[1:]
    return out + ("万" if wan else "")


def tokens(text: str) -> list[str]:
    text = re.sub(r"(\d+)([wW万]?)", _num, text)
    return [_syl(ch) for ch in norm_text(text)]


def _bigrams(toks: list[str]) -> set:
    return set(zip(toks, toks[1:]))


def _best_windows(q: list[str], seg_toks: list[list[str]], segs: list[dict], lo: int, hi: int,
                  max_span: float) -> list[tuple[float, int, int, int]]:
    """在 segs[lo:hi] 里找念出 q 的位置。每个起点句往后接几句，算 SC 的拼音二元组被覆盖了多少（全文 / 开头 16 个字取高的），
    再按对上的二元组个数打折（太短的对上了也不算数）。返回 [(匹配度, 起句, 止句, 对上几个)]，每个起点只留最好的那个。"""
    qb = _bigrams(q)
    qpb = _bigrams(q[:17])
    limit = len(q) * 1.3 + 6
    out = []
    for i in range(lo, hi):
        if not seg_toks[i]:
            continue
        wb: set = set()
        prev = None
        n = 0
        best = None
        for j in range(i, min(i + 10, len(segs))):
            if segs[j]["s"] - segs[i]["s"] > max_span:
                break
            for tk in seg_toks[j]:
                if prev is not None:
                    wb.add((prev, tk))
                prev = tk
                n += 1
            a, b = len(qb & wb), len(qpb & wb)
            ra, rb = a / len(qb), b / len(qpb)
            hit, nb = (ra, a) if ra >= rb else (rb, b)
            conf = hit * min(1.0, (nb + 1) / 5)
            if best is None or conf > best[0] + 1e-9:
                best = (conf, i, j, nb)
            if n > limit:
                break
        if best and best[3]:
            out.append(best)
    return out


def _span(q: list[str], seg_toks: list[list[str]], segs: list[dict], i: int, j: int) -> tuple[float, float, int, int]:
    """念 SC 的起止秒数，精确到句子里面：一句转写常常前半句在说别的（或者在念上一条 SC），
    按对上的二元组在句子里的位置按字数插值。对上的字按「连着念的一串」分组，念之前顺口说到 SC 里的词
    （「宝宝」「五周年」，或者上一条 SC 里也有的话）不算开始念：开头那串要么后面又都念到了、要么只有一两个词，
    而且去掉以后还能对上八成，就去掉；结尾同样（去掉以后还有九成）。返回（开始念, 念完, 开始念的那句, 念完的那句）。"""
    qb = _bigrams(q) | _bigrams(q[:17])
    pos = []  # (token, 这个字大约在第几秒, 第几句)
    for k in range(i, j + 1):
        n = len(seg_toks[k])
        d = segs[k]["e"] - segs[k]["s"]
        pos += [(tk, segs[k]["s"] + d * (x + 0.5) / n, k) for x, tk in enumerate(seg_toks[k])]
    hits = [p for p in range(len(pos) - 1) if (pos[p][0], pos[p + 1][0]) in qb]
    if not hits:
        return segs[i]["s"], segs[j]["e"], i, j
    bg = [(pos[p][0], pos[p + 1][0]) for p in hits]
    runs = [[0]]  # 连着念的一串：中间最多隔一个字、相隔不到 1.5 秒（跨句也算）
    for x in range(1, len(hits)):
        if hits[x] - hits[x - 1] <= 2 and pos[hits[x]][1] - pos[hits[x - 1]][1] <= 1.5:
            runs[-1].append(x)
        else:
            runs.append([x])

    def cover(rs: list[list[int]]) -> set:
        return {bg[x] for r in rs for x in r}

    def spare(r: list[int], rest: list[list[int]], need: float, tot: int) -> bool:
        own, left = {bg[x] for x in r}, cover(rest)
        return len(left) >= need and (own <= left or len(own) <= max(2, 0.2 * tot))

    tot = len(cover(runs))
    while len(runs) > 1 and spare(runs[0], runs[1:], 0.8 * tot, tot):
        runs.pop(0)
    tot = len(cover(runs))
    while len(runs) > 1 and spare(runs[-1], runs[:-1], 0.9 * tot, tot):
        runs.pop()
    st, en = runs[0][0], runs[-1][-1]
    a = max(segs[i]["s"], pos[hits[st]][1] - 0.3)
    b = min(segs[j]["e"], pos[hits[en] + 1][1] + 0.3)
    return a, max(b, a + 0.5), pos[hits[st]][2], pos[hits[en] + 1][2]


def _name_ratio(name_b: set, seg_toks: list[list[str]], segs: list[dict], starts: list[float], t: float) -> float:
    """t 前后 10 秒的转写里念出发送人名字的比例（名字太短不算：两个字的名字到处都能对上）。"""
    if len(name_b) < 2:
        return 0.0
    a, b = bisect_left(starts, t - 10), bisect_right(starts, t + 10)
    wb: set = set()
    for k in range(a, b):
        wb |= _bigrams(seg_toks[k])
    return len(name_b & wb) / len(name_b)


def match(scs: list[dict], segs: list[dict], cfg: dict) -> dict[str, dict]:
    """规则匹配：每条 SC 在转写里念到的位置。返回 {SC 的 key: {i, j, k, s, read_end, end, conf, how, delay}}：
    i / j 是念 SC 的起止句，k 是回应说完的那句，s / read_end / end 是对应的秒数。对不上的 SC 不在里面。"""
    c = cfg["sc"]
    if not scs or not segs:
        return {}
    context = cfg.get("asr", {}).get("context", "")
    seg_toks = [[] if (context and is_echo(s["t"], context)) else tokens(s["t"]) for s in segs]
    starts = [s["s"] for s in segs]
    pool = []  # (匹配度, -等了多久, SC 序号, i, j, how)
    for n, sc in enumerate(scs):
        q = tokens(sc["text"])
        lo, hi = bisect_left(starts, sc["t"] - 3), bisect_right(starts, sc["t"] + c["window_sec"])
        name_b = _bigrams(tokens(sc["user"]))
        found = []
        if len(q) >= 2:
            for conf, i, j, _ in _best_windows(q, seg_toks, segs, lo, hi, c["max_read_sec"]):
                if conf >= c["min_conf"] * 0.8:
                    found.append([conf, i, j, "原文"])
        # 在窗口里到处都对得上的（常见说法）：不太可能每处都是在念这条 SC
        spots = []
        for f in sorted(found, key=lambda f: -f[0]):
            if f[0] >= c["min_conf"] and all(f[2] < a or f[1] > b for a, b in spots):
                spots.append((f[1], f[2]))
        common = len(spots) >= 3
        for f in found:
            nr = _name_ratio(name_b, seg_toks, segs, starts, segs[f[1]]["s"])
            if nr >= 0.6:
                f[0], f[3] = min(1.0, f[0] + 0.25 * nr), "原文+名字"
            elif common:
                f[0] *= 0.8
        # 只念了名字、没念内容（「谢谢 xx 的 SC」）：名字够长、几乎全念到，旁边还有「谢谢」「SC」之类的词
        if len(name_b) >= 2 and not any(f[0] >= c["min_conf"] for f in found):
            for i in range(lo, hi):
                if not seg_toks[i] or not THANKS.search(" ".join(segs[k]["t"] for k in range(max(i - 1, 0), min(i + 2, len(segs))))):
                    continue
                wb = _bigrams(seg_toks[i] + (seg_toks[i + 1] if i + 1 < len(segs) else []))
                if len(name_b & wb) / len(name_b) >= 0.75:
                    found.append([0.6, i, i, "名字"])
                    break
        for conf, i, j, how in found:
            if conf >= c["min_conf"]:
                pool.append((round(conf, 3), -(segs[i]["s"] - sc["t"]), n, i, j, how))
    # 分得高的先占；同一条 SC 只取一处。几条说的差不多的 SC（「五周年快乐」「乃宝五周年快乐」）抢同一句转写时只算给分高的；
    # 说的不一样的可以在同一句里（转写一句话常常连着念了两条）
    pool.sort(key=lambda x: (-x[0], -x[1]))
    qbs = [_bigrams(tokens(s["text"])) for s in scs]

    def similar(a: int, b: int) -> bool:
        x, y = qbs[a], qbs[b]
        return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.6

    got: dict[int, tuple] = {}
    for conf, negd, n, i, j, how in pool:
        if n in got or any(not (j < gi or i > gj) and (how == "名字" or gh == "名字" or similar(n, m))
                           for m, (_, _, gi, gj, gh) in got.items()):
            continue
        got[n] = (conf, -negd, i, j, how)
    # 念的起止精确到字，起止句收紧到真正在念的那几句（_span）
    spans = {n: _span(tokens(scs[n]["text"]), seg_toks, segs, i, j) if how != "名字" else (segs[i]["s"], segs[j]["e"], i, j)
             for n, (_, _, i, j, how) in got.items()}
    order = sorted(got, key=lambda n: spans[n][0])
    # 回应到哪：念完往后接着说，停顿超过 reply_gap_sec、或念完后超过 max_reply_sec 就算说完，而且不越过下一条开始念的地方
    out = {}
    for x, n in enumerate(order):
        conf, _, _, _, how = got[n]
        a, b, i, j = spans[n]
        nxt = next((spans[m][0] for m in order[x + 1:] if spans[m][0] > a + 0.5), None)
        lim = nxt if nxt is not None else float("inf")
        k = j
        while k + 1 < len(segs) and segs[k + 1]["s"] < lim and segs[k + 1]["s"] - segs[k]["e"] <= c["reply_gap_sec"] \
                and segs[k + 1]["e"] - segs[j]["e"] <= c["max_reply_sec"]:
            k += 1
        # 太短就往后补到 min_clip_sec（只补在这之前开始说的句子），同样不越过下一条
        while k + 1 < len(segs) and segs[k + 1]["s"] < min(lim, segs[i]["s"] + c["min_clip_sec"]) \
                and segs[k]["e"] - segs[i]["s"] < c["min_clip_sec"]:
            k += 1
        m = {"i": i, "j": j, "k": k, "s": round(a, 2), "read_end": round(b, 2), "seg_s": segs[i]["s"],
             "end": round(max(min(segs[k]["e"], lim), b), 2), "conf": conf, "how": how, "delay": round(a - scs[n]["t"], 1)}
        if nxt is not None:
            m["next"] = round(nxt, 2)  # 下一条开始念的时间
        if x:
            m["prev_end"] = round(spans[order[x - 1]][1], 2)  # 上一条念完的时间
        out[scs[n]["key"]] = m
    return out


# ---------- 候选 ----------

def item(sc: dict, m: dict | None = None, read: float | None = None) -> dict:
    """候选里记的一条 SC（审核页面、卡片、起标题都用）：发送人、uid、金额、原文、发出时间、开始念的时间。"""
    it = {"key": sc["key"], "user": sc["user"], "uid": sc["uid"], "price": sc["price"], "text": sc["text"],
          "t": round(sc["t"], 3), "colors": colors(sc), "face": sc.get("face", "")}
    if m:
        it.update(read=round(m["s"], 3), read_end=round(m["read_end"], 3), conf=m["conf"], how=m["how"])
    elif read is not None:
        it.update(read=round(read, 3), read_end=round(read, 3), how="模型")
    return it


def _rule_score(sc: dict, m: dict) -> int:
    reply = m["end"] - m["read_end"]
    return 3 + (reply >= 10) + (reply >= 30) + (sc["price"] >= 100) + (sc["price"] >= 1000)


def candidates(cfg: dict, scs: list[dict], matches: dict[str, dict], segs: list[dict], duration: float,
               ai: list[dict] = ()) -> tuple[list[dict], set[int]]:
    """匹配到的 SC 各出一个「回应SC」候选（一条候选一条 SC，结尾不越过下一条候选的开头）。ai 是模型在各窗口挑的候选：
    category 是回应SC、说的是同一条 SC（sc_refs）或者从同一处开始念的，并进规则候选（标题、摘要、打分用模型的，
    结尾取更晚的、同样不越过下一条）。返回（候选, 被并掉的模型候选的 id）。"""
    h = cfg["highlight"]
    by_key = {s["key"]: s for s in scs}
    starts = [s["s"] for s in segs]

    def last_line(t: float, lo: int) -> int:  # 结尾 t 之前开始的最后一句（至少是 lo）
        return max(lo, bisect_left(starts, t) - 1)

    # 一条候选只对应一条 SC：从开始念这条切到回应说完，不越过下一条候选的开头；接连念的几条首尾相接
    rows = []
    for key, m in sorted(matches.items(), key=lambda x: x[1]["s"]):
        sc = by_key.get(key)
        if not sc:
            continue
        # 从开始念的那句开头切（切在句子边界上）；那句前面说了很久别的，就从念之前 2 秒切；
        # 上一条在同一句里、或者刚念完（留的余量够不着），就从上一条念完切
        st = m.get("seg_s", m["s"])
        if m["s"] - st > 8:
            start = m["s"] - 2 - h["pad_before"]
        else:  # 余量只留在句间停顿里（transcript.lead_in）
            start = lead_in(segs, m["i"], h["pad_before"]) if "i" in m and 0 <= m["i"] < len(segs) else st - h["pad_before"]
        lo = m.get("prev_end")
        if lo is not None and start < lo <= m["s"]:
            start = lo
        rows.append((sc, m, max(0.0, start)))
    out = []
    caps: dict[str, float] = {}
    for x, (sc, m, start) in enumerate(rows):
        k = m.get("k")
        if k is not None and 0 <= k < len(segs) and abs(m["end"] - segs[k]["e"]) < 0.01:  # 说到第 k 句末尾：不切进下一句
            end = tail_out(segs, k, h["pad_after"], duration)
        else:
            end = min(duration, m["end"] + h["pad_after"])
        cap = min((r[2] for r in rows[x + 1:] if r[2] > start + 0.5), default=None)  # 下一条候选的开头
        if cap is not None:
            end = min(end, cap)
            caps[sc["key"]] = cap
        end = max(end, min(duration, start + cfg["sc"]["shortest_sec"]))  # 回应很短也单独成条，最短这么长（可以压到下一条开头一点）
        reply = max(0.0, min(m["end"], end) - m["read_end"])
        short = sc["text"] if len(sc["text"]) <= 40 else sc["text"][:38] + "……"
        out.append({
            "start": round(start, 2), "end": round(end, 2),
            "start_line": m["i"], "end_line": min(m["k"], last_line(end, m["i"])), "title": f"回应 SC：{sc['user']} ¥{sc['price']:g}",
            "summary": f"念了 {sc['user']} 的 SC（¥{sc['price']:g}）：{short}",
            "reason": f"SC 发出后 {m['delay']:.0f} 秒念到（按{m['how']}比对，匹配度 {m['conf']:.2f}），念完又说了 {reply:.0f} 秒",
            "category": CATEGORY, "llm_score": _rule_score(sc, {**m, "end": min(m["end"], end)}), "source": SOURCE,
            "sc": [item(sc, m)],
        })
    rule = {c["sc"][0]["key"]: c for c in out}
    absorbed: set[int] = set()
    for x in ai:
        if x.get("category") != CATEGORY:
            continue
        refs = [k for k in x.get("sc_refs") or [] if k in rule]
        if not refs:  # 模型没写编号：从同一处开始念的算同一条
            refs = [k for k, c in rule.items() if abs(c["sc"][0]["read"] - x["start"]) <= 20]
        if not refs:
            # 规则没对上：模型这条照常当普通候选，带上它说回应的 SC（开始念的时间按片段开头算）
            x["sc"] = [item(by_key[k], read=x["start"] + h["pad_before"]) for k in x.get("sc_refs") or [] if k in by_key]
            continue
        y = min((rule[k] for k in refs), key=lambda c: c["sc"][0]["read"])
        absorbed.add(id(x))
        if y.get("ai") and x.get("llm_score", 0) <= y["llm_score"]:
            continue
        rule_reason = y.get("rule_reason") or y["reason"]
        y.update(title=x.get("title") or y["title"], summary=x.get("summary") or y["summary"],
                 reason=f"{x.get('reason', '')}；{rule_reason}", rule_reason=rule_reason,
                 llm_score=x.get("llm_score", y["llm_score"]), ai=True)
        # 模型说回应得更长：结尾往后挪，但同样不越过下一条回应SC 候选的开头（一条候选只对应一条 SC）
        cap = caps.get(y["sc"][0]["key"], float("inf"))
        e = min(x["end"], cap)
        if e > y["end"] and e - y["start"] <= h["max_clip_sec"]:
            y["end"] = round(e, 2)
            y["end_line"] = x.get("end_line", y["end_line"]) if e == x["end"] else last_line(e, y["start_line"])
        for k in x.get("sc_refs") or []:
            if k in by_key and all(s["key"] != k for s in y["sc"]):
                y["sc"].append(item(by_key[k], matches.get(k)) if k in matches else item(by_key[k], read=y["start"]))
    return out, absorbed


def save(rec: Recording, scs: list[dict], matches: dict[str, dict]) -> None:
    """sc.json：这场的 SC 和比对到的位置。审核页面、出片时别的候选（不是回应SC 的）也能查到范围里念了哪几条。"""
    save_json(rec.p("sc.json"), {"version": 1, "tfix": 1, "scs": scs, "matches": matches})  # tfix：scs 的时间是画面时间（dmtime.py）


@lru_cache(maxsize=64)
def _read_saved(path: str, mtime: float) -> dict:
    return load_json(Path(path))


def matched(rec: Recording) -> list[dict]:
    """sc.json 里比对到的 SC（item 格式），没有 sc.json 就是空。"""
    f = rec.work / "sc.json"
    if not f.exists():
        return []
    d = _read_saved(str(f), f.stat().st_mtime)
    by_key = {s["key"]: s for s in d.get("scs", [])}
    return [item(by_key[k], m) for k, m in d.get("matches", {}).items() if k in by_key]


def add_candidates(rec: Recording, log=print) -> int:
    """已经定稿的场次补上回应SC 候选（不调模型，只用规则；prepare 每次都会调，已经有的不重复加）。返回加了几个。"""
    from . import highlight, store
    from .danmaku import Danmaku
    from .transcript import load_named

    cfg = rec.cfg
    if not enabled(cfg) or not rec.has("transcript.json") or not rec.has("candidates.json"):
        return 0
    scs = load(rec)
    if not scs:
        return 0
    segs = load_named(rec)
    matches = match(scs, segs, cfg)
    save(rec, scs, matches)
    duration = rec.meta["duration"]
    new, _ = candidates(cfg, scs, matches, segs, duration)
    dm = Danmaku.load(rec) if rec.has("danmaku.json") else None
    with store.locked(rec):
        doc = store.load(rec)
        # 以前每小时只留几个、其余标了落选；现在对上的都留着：还没审过的老回应SC 候选去掉「落选」
        revived = 0
        for c in doc["candidates"]:
            if c.get("source") == SOURCE and c.get("dropped") and c.get("status", "pending") == "pending":
                c.pop("dropped")
                revived += 1
        # 以前的规则切的（补够 12 秒可以越过下一条、同一句里连着念的两条互相包住）：没审过、没动过起止、没出过片、
        # 不是模型挑中的，按现在「一条一条 SC、首尾相接」的规则重切
        fresh = {c["sc"][0]["key"]: c for c in new}
        trimmed = 0
        for c in doc["candidates"]:
            f = fresh.get(c["sc"][0].get("key")) if c.get("source") == SOURCE and c.get("sc") else None
            if (not f or c.get("status", "pending") != "pending" or c.get("ai") or c.get("ai_range") or c.get("parts")
                    or c.get("outputs") or c.get("renders")
                    or (abs(f["start"] - c["start"]) < 0.05 and abs(f["end"] - c["end"]) < 0.05)):
                continue
            c.update({k: f[k] for k in ("start", "end", "start_line", "end_line", "summary", "reason", "llm_score", "sc")})
            if dm is not None:
                highlight.score_with(dm, cfg["highlight"], c)
            trimmed += 1
        note = "".join([f"，{revived} 个原来标了落选的放回来了" if revived else "",
                        f"，{trimmed} 个按一条一条 SC 重切了起止" if trimmed else ""])
        have = {s["key"] for c in doc["candidates"] for s in c.get("sc") or []}
        new = [c for c in new if c["sc"][0]["key"] not in have]
        if not new:
            if revived or trimmed:
                store.save(rec, doc)
            log(f"  SC：{len(scs)} 条，对上 {len(matches)} 条，回应SC 候选都有了" + (f"（{note[1:]}）" if note else ""))
            return 0
        n = max([int(c["id"][1:]) for c in doc["candidates"] if str(c.get("id", ""))[1:].isdigit()] + [0])
        for c in new:
            if dm is not None:
                highlight.score_with(dm, cfg["highlight"], c)
            c["status"] = "pending"
            if doc.get("style"):
                c["style"] = doc["style"]
        for c in new:
            n += 1
            c["id"] = f"c{n:02d}"
        doc["candidates"] = sorted(doc["candidates"] + new, key=lambda c: c["start"])
        store.save(rec, doc)
    log(f"  SC：{len(scs)} 条，对上 {len(matches)} 条，新加 {len(new)} 个回应SC 候选" + (f"（另外 {note[1:]}）" if note else ""))
    return len(new)


# ---------- 给模型看的 ----------

def label(n: int) -> str:
    return f"S{n + 1}"


def prompt_block(scs: list[dict], matches: dict[str, dict], t0: float, t1: float, lo: int, hi: int,
                 limit: int = 30) -> str:
    """定位一个窗口时给模型看的 SC：这段时间发出的，或者比对到在这段时间念的（主播常常过几分钟才念）。
    编号 S1、S2…按整场的顺序，模型在 sc 里写编号。没有就返回空串。"""
    rows = []
    for n, sc in enumerate(scs):
        m = matches.get(sc["key"])
        inside = m is not None and lo <= m["i"] <= hi
        if not (t0 <= sc["t"] < t1 or inside):
            continue
        rows.append((inside, sc["price"], n, sc, m if inside else None))
    if not rows:
        return ""
    keep = sorted(rows, key=lambda r: (not r[0], -r[1]))[:limit]
    keep.sort(key=lambda r: r[2])
    lines = []
    for _, _, n, sc, m in keep:
        text = sc["text"] if len(sc["text"]) <= 60 else sc["text"][:58] + "……"
        span = "" if not m else f"  → 念到 #{m['i']}" if m["j"] == m["i"] else f"  → 念到 #{m['i']}–{m['j']}"
        lines.append(f"{label(n)} [{media.fmt_ts(sc['t'])}] ¥{sc['price']:g} {sc['user']}：{text}{span}")
    more = len(rows) - len(keep)
    if more:
        lines.append(f"……另外 {more} 条没比对上念的位置、金额小的 SC 略")
    return "\n".join(lines)


def reading_lines(scs: list[dict], matches: dict[str, dict], lo: int, hi: int) -> dict[int, str]:
    """窗口里哪几行是主播在念 SC（比对到的 i–j 行）：{行号: "S3"}，一行念了几条写 "S3、S4"。
    给模型看的转写在这些行前面标「〔念S3〕」：只在 SC 列表里写「→ 念到 #行号」不够，转写行写的是「乃琳：没忍住想看，
    吃了晕车药」，模型照样当成主播自己的事。"""
    out: dict[int, list[str]] = {}
    for n, s in enumerate(scs):
        m = matches.get(s["key"])
        if not m or m.get("how") == "名字":  # 只念了名字（「谢谢 xx 的 SC」）是主播自己的话，不标
            continue
        for i in range(max(m["i"], lo), min(m["j"], hi) + 1):
            out.setdefault(i, []).append(label(n))
    return {i: "、".join(v) for i, v in out.items()}


def mark(labels: str) -> str:
    """转写行里念 SC 的标记（定位、起标题共用）。"""
    return f"〔念{labels}〕"


PROMPT_RULES = """念 SC、回应 SC 的地方：光把 SC 念出来、说声谢谢不算看点（念 SC 流水账不要选）；主播回应得有内容（认真回答问题、接梗整活、被逗笑、
聊出一段故事、真情流露）才值得切。这类片段 category 填「回应SC」，sc 填回应的是哪几条（编号，如 ["S3"]），start_line 从开始念这条 SC 的那一行算，
summary 写清 SC 说了什么、主播怎么回应的。
转写里标「〔念S3〕」的行是主播在照着念观众的 SC 原文：那是观众写的话，句子里的「我」是发 SC 的观众，SC 里说的事（吃了药、回来了、考上了、生病了……）
是观众自己的事，不是主播的；主播自己的话是念完以后的回应（比如念完说「棒棒」是在夸观众）。title、summary 不要把 SC 里的事写成主播做的，
要写成「观众说……，主播……」。"""


def refs(raw, scs: list[dict]) -> list[str]:
    """模型写的 SC 编号（"S3"、3、"【S3】"）换成 SC 的 key；对不上的丢掉。"""
    out = []
    for x in raw if isinstance(raw, list) else [raw] if raw else []:
        m = re.search(r"\d+", str(x))
        if m and 1 <= int(m[0]) <= len(scs):
            k = scs[int(m[0]) - 1]["key"]
            if k not in out:
                out.append(k)
    return out


def all_of(rec: Recording) -> list[dict]:
    """这个录播文件的全部 SC：有 sc.json 用它存的（跟直播时每个选片窗口都写），没有再读 danmaku.json / XML。"""
    f = rec.work / "sc.json"
    if f.exists():
        d = _read_saved(str(f), f.stat().st_mtime)
        scs = d.get("scs", [])
        if not d.get("tfix") and scs:
            from .dmtime import get

            m = get(rec)
            if m is not None:
                scs = sorted(({**s, "t": round(m.fix(float(s["t"]))[0], 3)} for s in scs), key=lambda s: s["t"])
        return scs
    return load(rec) if rec.has("danmaku.json") else []


# 人在审核页面认的「这条是在这里念的」：
# 候选的 sc_manual = {SC 的 key: {"rid": 录播编号, "read": 开始念的秒数}}，比规则比对到的优先；认了不等于贴卡片
MANUAL = "人工"


def _manual(rec: Recording, c: dict) -> dict[str, dict]:
    """候选里人认的 SC，换成 of_cand 的条目（SC 本身的信息从那个录播文件的 SC 列表里拿，拿不到的跳过）。"""
    got = c.get("sc_manual") or {}
    if not got:
        return {}
    out = {}
    lists: dict[str, dict] = {}
    for key, m in got.items():
        rid = m.get("rid") or rec.id
        if rid not in lists:
            try:
                r = cut.open_part(rec, {"rid": rid})
                lists[rid] = {s["key"]: s for s in all_of(r)}
            except (OSError, ValueError, KeyError):
                lists[rid] = {}
        s = lists[rid].get(key)
        if s and m.get("read") is not None:
            out[key] = {**item(s), "read": round(float(m["read"]), 3), "read_end": round(float(m["read"]), 3),
                        "how": MANUAL, "rid": rid}
    return out


def of_cand(rec: Recording, c: dict) -> list[dict]:
    """这条候选范围里念到的 SC（人在审核页面认的 sc_manual + 候选自己记的 sc + sc.json 里比对到、开始念的时间落在某一段里的），
    带 rid、at（在成片里第几秒开始念）、hi（那一段在成片里的结尾），按 at 排好。"""
    pieces, _, _ = cut.layout(rec, c)
    pool: dict[str, dict] = _manual(rec, c)
    for it in c.get("sc") or []:
        if it.get("read") is not None:
            pool.setdefault(it["key"], {**it, "rid": it.get("rid") or rec.id})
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


NEARBY_MAX = 80  # 「这段时间发出的其他 SC」最多列几条（按发出时间，离片段近的优先）


def nearby(rec: Recording, c: dict, have: set[str]) -> list[dict]:
    """这条候选每一段的录播文件里、从段开头往前 window_sec 秒（主播常常过几分钟才念）到段结尾发出的 SC，去掉 have
    （审核页面传念到的 + sent_in 的，剩下的就是片段开始前发的）。
    给审核页面「片段开始前发的 SC」：规则没对上（只回应没念原文、念得和原文差得多、转写错了）的，人在这里认。
    每条带 rid、elsewhere（规则比对到在别处念的秒数，没对上是 None）。"""
    win = float(rec.cfg["sc"].get("window_sec", 600))
    pieces, _, _ = cut.layout(rec, c)
    spans: dict[str, list[tuple[float, float]]] = {}
    recs: dict[str, Recording] = {}
    for p in pieces:
        spans.setdefault(p.rec.id, []).append((p.s - win, p.e))
        recs[p.rec.id] = p.rec
    out = []
    for rid, sp in spans.items():
        r = recs[rid]
        reads = {it["key"]: it["read"] for it in matched(r)}
        for s in all_of(r):
            if s["key"] in have or not any(a <= s["t"] <= b for a, b in sp):
                continue
            out.append({"key": s["key"], "rid": rid, "user": s["user"], "uid": s.get("uid", ""), "price": s["price"],
                        "text": s["text"], "t": round(s["t"], 3), "elsewhere": reads.get(s["key"])})
    ends = {rid: max(b for _, b in sp) for rid, sp in spans.items()}
    if len(out) > NEARBY_MAX:  # 太多时留离段结尾近的（主播多半念的是刚发的）
        out = sorted(out, key=lambda x: ends[x["rid"]] - x["t"])[:NEARBY_MAX]
    return sorted(out, key=lambda x: (x["rid"], x["t"]))


def sent_in(rec: Recording, c: dict, have: set[str]) -> list[dict]:
    """成片里显示的那几段时间里发出的 SC（每段按 cut.layout 的显示范围，转场重叠的那一截只算一边），去掉 have（这条片段里念到的）。
    给审核页面「这段时间发出的 SC」和出片（勾了的在发出时贴卡片）。每条是 SC 本身的信息加 rid、at（成片里第几秒发出）、
    hi（那一段在成片里的结尾）、elsewhere（规则比对到在别处念的秒数，没对上是 None）、banned（内容或名字有违禁词，不贴）。"""
    from . import danmaku_render, rules

    hit = rules.banned_checker(rec.cfg)
    pieces, _, _ = cut.layout(rec, c)
    out = []
    for p in pieces:
        a, b = p.s + (p.lo - p.out), p.s + (p.hi - p.out)  # 这一段在成片里显示的那部分，对应录播里的时间
        reads = None
        # 有 sc.json 用它存的；没有（老场次没开 SC、跟直播还没选片）读录播 XML（按修改时间缓存，和弹幕版画弹幕用的同一份）
        pool = all_of(p.rec) if (p.rec.work / "sc.json").exists() else from_events(danmaku_render.events(p.rec)[0])
        for s in pool:
            if s["key"] in have or not a <= s["t"] < b:
                continue
            if reads is None:
                reads = {it["key"]: it["read"] for it in matched(p.rec)}
            out.append({**s, "rid": p.rec.id, "at": round(max(s["t"] - p.s + p.out, 0.0), 2), "hi": round(p.hi, 2),
                        "elsewhere": reads.get(s["key"]), "banned": bool(hit(s.get("text", "")) or hit(s.get("user", "")))})
    return sorted(out, key=lambda x: x["at"])


def set_manual(rec: Recording, c: dict, key: str, rid: str | None, read: float | None) -> dict:
    """人认一条 SC 在这条候选里第 read 秒（rid 那个录播文件里的秒数）开始念（read = None 去掉认过的）。原地改候选、返回它。
    read 要落在候选的某一段里（和 of_cand 同一个判断），key 要是那个录播文件里的 SC。"""
    manual = dict(c.get("sc_manual") or {})
    if read is None:
        manual.pop(key, None)
    else:
        rid = rid or rec.id
        pieces, _, _ = cut.layout(rec, c)
        if not any(p.rec.id == rid and p.s - 0.5 <= read < p.e - 1 for p in pieces):
            raise ValueError("念的位置要在这条片段里（播放到开始念那条 SC 的地方再点）")
        r = next(p.rec for p in pieces if p.rec.id == rid)
        if key not in {s["key"] for s in all_of(r)}:
            raise ValueError("这个录播文件里没有这条 SC")
        manual[key] = {"rid": rid, "read": round(float(read), 3)} if rid != rec.id else {"read": round(float(read), 3)}
    if manual:
        c["sc_manual"] = manual
    else:
        c.pop("sc_manual", None)
    return c


def title_block(rec: Recording, c: dict) -> str:
    """起标题、歪曲检查时交代这段在念 / 回应观众的 SC（不给发送人名字，免得写进标题）。"""
    try:
        items = of_cand(rec, c) if enabled(rec.cfg) else []
    except Exception:  # noqa: BLE001 — 只是补充背景，算不出来就不给
        return ""
    if not items:
        return ""
    rows = "\n".join(f"- [片段内 {media.fmt_ts(it['at'])}] ¥{it['price']:g} 的 SC：{it['text']}" for it in items[:8])
    return ("这段里主播在念 / 回应观众的 SC（醒目留言，观众付费发的留言）。转写里念出来的 SC 原文（文本前标「〔念SC〕」的）是观众写的、"
            "不是主播自己的话：句子里的「我」是发 SC 的观众，SC 里说的事是观众自己的事，标题和简介不要写成主播说的、主播做的"
            f"（要写成「观众说……，主播……」）：\n{rows}")


def reading_spans(items: list[dict]) -> list[tuple[float, float]]:
    """of_cand 的结果 → 成片里在念 SC 原文的时间段（起标题时转写行标「〔念SC〕」用；只念了名字的不算）。"""
    return [(it["at"], it["at"] + max(it.get("read_end", it["read"]) - it["read"], 0.0))
            for it in items if it.get("how") != "名字"]


# ---------- 卡片 ----------

def own_key(c: dict) -> str | None:
    """回应SC 候选自己那条 SC（一条候选只对应一条：开头念的那条）；别的候选没有。"""
    return c["sc"][0].get("key") if c.get("category") == CATEGORY and c.get("sc") else None


def default_on(cfg: dict, c: dict, key: str | None = None) -> bool:
    """默认贴不贴：一张都不贴，只有人在审核页面勾了的才贴。
    原来回应SC 候选默认贴它自己那一条、人认的（sc_manual）也贴，那时出的片子在出片记录里照旧，再出要自己勾。
    key 不给 = 这条候选默认有没有要贴的。留着这个函数是给审核页面标「（改过）」、「恢复默认」用。"""
    return False


def card_wanted(cfg: dict, c: dict, key: str, sent: bool = False) -> bool:
    """这条 SC 贴不贴卡片：审核页面里单独勾过的（sc_pick）> 这一组的开关 > 默认。
    sent = False：这段回应的（组开关 sc_card：全贴 / 全不贴，默认见 default_on）；
    sent = True：这段时间发出的、这里没念的（组开关 sc_sent：全贴，默认不贴）。"""
    if not enabled(cfg):
        return False
    pick = c.get("sc_pick") or {}
    if isinstance(pick.get(key), bool):
        return pick[key]
    if sent:
        return c.get("sc_sent") is True
    v = c.get("sc_card")
    return v if isinstance(v, bool) else default_on(cfg, c, key)


def card_on(cfg: dict, c: dict) -> bool:
    """这条候选出片时要不要贴 SC 卡片（有没有哪条是开着的；具体贴哪几张、贴多久看 cards）。"""
    if not enabled(cfg):
        return False
    if any(v is True for v in (c.get("sc_pick") or {}).values()) or c.get("sc_sent") is True:
        return True
    v = c.get("sc_card")
    return v if isinstance(v, bool) else default_on(cfg, c)


def sent_sec(cfg: dict) -> float:
    """发出时贴的卡片停几秒（[sc] sent_sec，原来弹幕版侧栏的 [render.danmaku] sc_sec）。"""
    return max(float(cfg["sc"].get("sent_sec", 20.0)), 1.0)


def mosaic_wanted(c: dict, key: str, field: str = "sc_mosaic") -> bool:
    """这张卡片的头像和名字打不打码：单独设过的（<field>_pick）> 整条的开关（<field>）> 默认不打。内容、金额一直不打。
    field：SC 卡片 sc_mosaic，读弹幕的气泡 dm_mosaic。"""
    pick = c.get(f"{field}_pick") or {}
    if isinstance(pick.get(key), bool):
        return pick[key]
    return c.get(field) is True


def mosaic_params(c: dict, field: str = "sc_mosaic") -> dict:
    """出片记录里记的打码设置（改了要重新出片）。什么都没打码是空的，老记录的设置不变。"""
    pick = dict(sorted((c.get(f"{field}_pick") or {}).items()))
    if c.get(field) is not True and not any(pick.values()):
        return {}
    return {"all": c.get(field) is True, "pick": pick}


def read_chars(text: str) -> float:
    """卡片内容按阅读量算的字数：汉字一个算一个，连着的英文字母、数字两个算一个（「awsl」「2077」一眼就看完），标点、空白、emoji 不算。"""
    words = re.findall(r"[^\W_]", text or "")
    ascii_n = sum(ch.isascii() for ch in words)
    return len(words) - ascii_n + ascii_n / 2


def card_sec(cfg: dict, it: dict) -> float:
    """一张卡片贴几秒：到「念完 + card_after_sec」和「读完卡片要的时间（read_base_sec + 字数 / read_cps）」两者较晚的那个，
    限在 card_min_sec ~ card_max_sec 之间。it 是 of_cand 的条目（read / read_end 是开始念、念完的秒数）。"""
    c = cfg["sc"]
    reading = c["read_base_sec"] + read_chars(it.get("text", "")) / max(float(c["read_cps"]), 0.5)
    host = max(it.get("read_end", it["read"]) - it["read"], 0.0) + c["card_after_sec"]
    lo = c["card_min_sec"]
    return round(min(max(reading, host, lo), max(c["card_max_sec"], lo)), 2)


def cards(rec: Recording, c: dict) -> list[dict]:
    """成片里要贴的卡片，按出现的时间排好：
    · 这段回应的、开着的（card_wanted；回应SC 候选默认只有自己那条）从开始念的时候贴 card_sec 秒，不出这一段；
      人勾了几张、接连念的时候，下一张出来前上一张先撤（不重叠），和下一张挨得不到 1 秒的不贴。返回 of_cand 的条目加 until（成片里第几秒撤掉）。
    · 这段时间发出的、勾了的（card_wanted(sent=True)，默认不贴；有违禁词的不贴）从发出的时候贴 sent_sec 秒（B 站给的停留时间更短就照它的），
      不出这一段；返回 sent_in 的条目加 until、sent = True。几张同时在的由 overlays 从上往下排。"""
    if not card_on(rec.cfg, c):
        return []
    read = of_cand(rec, c)
    items = [it for it in read if card_wanted(rec.cfg, c, it["key"])]
    pieces, _, _ = cut.layout(rec, c)
    total = cut.total(pieces)
    out = []
    nxt = float("inf")  # 后面一张真贴出来的卡片什么时候出现（从后往前排：挨得太近不贴的那张不挡前一张）
    for it in reversed(items):
        b = min(it["at"] + card_sec(rec.cfg, it), it["hi"], total, nxt)
        if b - it["at"] >= 1:
            out.append({**it, "until": round(b, 2)})
            nxt = it["at"]
    out.reverse()
    pick = c.get("sc_pick") or {}
    if c.get("sc_sent") is True or any(v is True for k, v in pick.items() if k not in {it["key"] for it in read}):
        stay = sent_sec(rec.cfg)
        for it in sent_in(rec, c, {x["key"] for x in read}):
            if it["banned"] or not card_wanted(rec.cfg, c, it["key"], sent=True):
                continue
            s = min(stay, max(float(it["dur"]), 3.0)) if it.get("dur") else stay  # ¥2 的低价 SC B 站只给停 5 秒
            b = min(it["at"] + s, it["hi"], total)
            if b - it["at"] >= 1:
                out.append({**it, "until": round(b, 2), "sent": True})
        out.sort(key=lambda x: x["at"])
    return out


def cards_digest(rec: Recording, c: dict) -> str:
    """成片里 SC 卡片的指纹（哪几张、什么时候贴），出片时记下，之后开关改了能看出来要重出。没有卡片 = ""。"""
    try:
        got = cards(rec, c)
    except Exception:  # noqa: BLE001
        return ""
    if not got:
        return ""
    # 打码的多记一项（没打码的和以前的指纹一样，老记录不算改过）
    key = [[x["key"], x["at"], x["until"], *([1] if mosaic_wanted(c, x["key"]) else [])] for x in got]
    return hashlib.sha1(json.dumps(key).encode()).hexdigest()[:12]


def _font(size: int, bold: bool):
    from PIL import ImageFont

    for f in FONTS_BOLD if bold else FONTS:
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


_glyph_cache: dict = {}


def _glyph(font, ch: str) -> bytes:
    from PIL import Image, ImageDraw

    s = int(getattr(font, "size", 20)) * 2
    im = Image.new("L", (s, s))
    ImageDraw.Draw(im).text((0, 0), ch, font=font, fill=255)
    return im.tobytes()


def _clean(text: str, font) -> str:
    """去掉字体里没有的字（emoji、颜文字里的生僻符号会画成方框）：画出来和一个肯定没有的字（私用区）一模一样的就是没有。"""
    key = (getattr(font, "path", ""), getattr(font, "size", 0))
    if key not in _glyph_cache:
        _glyph_cache[key] = ({}, _glyph(font, "\U000F0000"))
    seen, tofu = _glyph_cache[key]
    out = []
    for ch in text:
        if ch not in seen:
            seen[ch] = ch.isspace() or _glyph(font, ch) != tofu
        if seen[ch]:
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _wrap(text: str, font, width: float, max_lines: int) -> list[str]:
    lines, cur = [], ""
    for ch in text:
        if font.getlength(cur + ch) > width and cur:
            lines.append(cur)
            cur = ch.lstrip()
            if len(lines) == max_lines:
                break
        else:
            cur += ch
    else:
        if cur:
            lines.append(cur)
        return lines
    last = lines[-1]
    while last and font.getlength(last + "……") > width:
        last = last[:-1]
    lines[-1] = last + "……"
    return lines


# 打码用的颜色：名字那条是灰的（卡片上半部是浅色底）；头像用这条 SC 的金额色深浅几档
_NAME_TONES = ("#6A6A6A", "#7A7A7A", "#8C8C8C", "#9E9E9E", "#B0B0B0")


def _mosaic_tile(w: int, h: int, cell: int, seed: str, tones):
    """一块马赛克：格子的颜色按 seed 生成（同一条 SC 每次一样）。不碰真头像、真名字，所以还原不出来。"""
    from PIL import Image

    cols, rows = max(1, round(w / cell)), max(1, round(h / cell))
    rng = random.Random(int(hashlib.sha1(seed.encode()).hexdigest()[:12], 16))  # noqa: S311 — 只是挑颜色
    tile = Image.new("RGB", (cols, rows))
    for y in range(rows):
        for x in range(cols):
            tile.putpixel((x, y), tuple(int(rng.choice(tones)[i:i + 2], 16) for i in (1, 3, 5)))
    return tile.resize((w, h), Image.NEAREST)


def card_png(cfg: dict, sc: dict, width: int, face=None, max_lines: int = 4, mosaic: bool = False):
    """画一张 B 站样式的 SC 卡片（RGBA）：上半部浅色底 + 头像 + 名字 + 金额，下半部深色底 + 白字内容，圆角、带一点阴影。
    width 是卡片本身的宽（像素），四周另留阴影的边；内容最多 max_lines 行，多了省略（弹幕版侧栏用 3 行）。
    mosaic：头像和名字换成马赛克（_mosaic_tile，名字那条宽度固定：多长的名字都看不出来），金额和内容照常。"""
    from PIL import Image, ImageDraw, ImageFilter

    u = width / 400
    col = colors(sc)
    pad, rad, sh = round(12 * u), round(10 * u), round(8 * u)
    f_name, f_price, f_msg = _font(round(18 * u), True), _font(round(17 * u), True), _font(round(19 * u), False)
    # 发送人名字一直画（关掉头像也画）；名字全是字体里没有的字（emoji）时写 uid
    name = _clean(sc.get("user", ""), f_name) or (f"UID {sc['uid']}" if sc.get("uid") else "观众")
    msg = _clean(sc.get("text", ""), f_msg)
    lines = _wrap(msg, f_msg, width - 2 * pad, max_lines) if msg else []
    lh = round(28 * u)
    head = round(62 * u)
    body = (pad * 2 + lh * len(lines)) if lines else 0
    H = head + body
    W2, H2 = width + 2 * sh, H + 2 * sh
    im = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((sh, sh + round(2 * u), sh + width, sh + H + round(2 * u)), rad, fill=(0, 0, 0, 110))
    im = Image.alpha_composite(im, shadow.filter(ImageFilter.GaussianBlur(sh / 2)))
    card = Image.new("RGBA", (width, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, width - 1, H - 1), rad, fill=col["bottom"] if lines else col["bg"])
    if lines:  # 上半部浅色、下边是直角，接着下半部深色
        d.rounded_rectangle((0, 0, width - 1, head + rad), rad, fill=col["bg"])
        d.rectangle((0, head, width - 1, head + rad), fill=col["bottom"])
    # 头像：圆形；没有就用金额色的圆 + 名字第一个字
    a = round(44 * u)
    ax, ay = pad, (head - a) // 2
    mask = Image.new("L", (a * 4, a * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, a * 4 - 1, a * 4 - 1), fill=255)
    mask = mask.resize((a, a), Image.LANCZOS)
    seed = f"{sc.get('t', 0)}"  # 发出时间（公开的），不用 uid、名字
    if mosaic:
        tones = [_darker(col["price"], k) for k in (0.55, 0.68, 0.8, 0.92, 1.0)]
        card.paste(_mosaic_tile(a, a, max(2, round(a / 5)), seed, tones), (ax, ay), mask)
    elif face is not None:
        card.paste(face.convert("RGB").resize((a, a), Image.LANCZOS), (ax, ay), mask)
    else:
        disc = Image.new("RGB", (a, a), col["price"])
        dd = ImageDraw.Draw(disc)
        f_a = _font(round(a * 0.5), True)
        ch = name[0]
        dd.text(((a - f_a.getlength(ch)) / 2, a * 0.2), ch, font=f_a, fill="white")
        card.paste(disc, (ax, ay), mask)
    d.ellipse((ax - 1, ay - 1, ax + a, ay + a), outline="white", width=max(1, round(2 * u)))
    tx = ax + a + round(10 * u)
    nm = name
    while nm and f_name.getlength(nm) > width - tx - pad:
        nm = nm[:-1]
    if nm != name:
        nm = nm[:-1] + "…"
    if mosaic:
        card.paste(_mosaic_tile(min(round(108 * u), width - tx - pad), round(18 * u), max(2, round(6 * u)), seed + "n", _NAME_TONES),
                   (tx, ay + round(2 * u)))
    else:
        d.text((tx, ay - round(1 * u)), nm, font=f_name, fill="#333333")
    d.text((tx, ay + round(23 * u)), f"¥{sc.get('price', 0):g}", font=f_price, fill=_darker(col["bottom"]))
    y = head + pad - round(3 * u)
    for line in lines:
        d.text((pad, y), line, font=f_msg, fill="white")
        y += lh
    im.alpha_composite(card, (sh, sh))
    return im


def _darker(color: str, k: float = 0.78) -> str:
    """金额字用下半部的颜色再压暗一点：黄色、橙色档位直接用在浅色底上看不清。"""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02X%02X%02X" % (int(r * k), int(g * k), int(b * k))


def card_for(cfg: dict, c: dict, it: dict, width: int, log=print, max_lines: int = 4):
    """这条候选里这张 SC 卡片的图（成片、弹幕版侧栏、审核页面都走它）：要打码的不联网拉头像。"""
    m = mosaic_wanted(c, it.get("key", ""))
    return card_png(cfg, it, width, None, max_lines, mosaic=m)


def place(w: int, h: int, cfg: dict) -> tuple[int, int, int]:
    """卡片的宽和左上角位置（不含阴影边）：横屏占画面宽的 28%、竖屏 62%，放在上方（字幕在底部，不挡）。"""
    portrait = h > w
    cw = max(220, int(w * (0.62 if portrait else 0.28)))
    margin = int(w * 0.025)
    y = int(h * (0.10 if portrait else 0.05))
    x = w - cw - margin if cfg["sc"].get("card_pos") == "right" else margin
    return cw, x, y


MIN_SHOW = 5.0  # 一列放满了要撤掉最早的那张时，它至少已经显示了几秒


def _fit(active: list[dict], need: int | float, lo: float, hi: float) -> float | None:
    """这一列里从上往下找第一个放得下 need 高的空当（active：这会儿还在的卡片 {top, h}）。"""
    cur = lo
    for o in sorted(active, key=lambda o: o["top"]):
        if o["top"] - cur >= need:
            return cur
        cur = max(cur, o["top"] + o["h"])
    return cur if hi - cur >= need else None


def overlays(rec: Recording, c: dict, out_dir: Path, name: str, size: tuple[int, int], log=print,
             region: tuple[int, int, int, int] | None = None, max_lines: int = 4) -> list[dict]:
    """给出片准备卡片：画好 PNG 存到 out_dir/<name>_sc<n>.png，返回 cut.overlay_chain 要的 [{file, at, until, x, y}]。
    卡片排在一列里：region =（卡片宽, 左边 x, 上沿, 下沿），不给 = 画面上方（place，下沿到画面 72% 高，不压字幕）；
    弹幕版给弹幕区下面的侧栏（danmaku_render.panel），卡片最多 3 行（max_lines）。同一时刻几张从上往下排，放不下先撤最早的那张
    （它至少显示满 MIN_SHOW 秒，不够就等、新的跟着晚一点出），一列都放不下的缩小。只有念到的卡片时（它们本来就一张撤了下一张才出）
    和原来一模一样。出错只提示、不贴卡片，不挡出片。"""
    try:
        got = cards(rec, c)
    except Exception as e:  # noqa: BLE001
        log(f"  SC 卡片跳过：{e}")
        return []
    if not got:
        return []
    w, h = size
    if region is None:
        cw, x, y = place(w, h, rec.cfg)
        sh = round(8 * cw / 400)  # card_png 四周留的阴影边
        lo, hi = y - sh, h * 0.72 - sh
    else:
        cw, x, y0, y1 = region
        if y1 - y0 < h * 0.12:
            log("  弹幕区太高，下面放不下 SC 卡片，不贴（调小弹幕区）")
            return []
        sh = round(8 * cw / 400)
        lo, hi = y0 - sh, y1 + sh
    total = max(it["until"] for it in got)
    shown: list[dict] = []
    for n, it in enumerate(got):
        t0 = max(it["at"], 0.0)
        try:
            im = card_for(rec.cfg, c, it, cw, log, max_lines=max_lines)
        except Exception as e:  # noqa: BLE001
            log(f"  SC 卡片没画成（{it.get('user', '')}），跳过：{e}")
            continue
        if im.height > hi - lo:  # 太高会压到下面的字幕：缩小
            k = (hi - lo) / im.height
            im = im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))))
        t = t0
        while True:  # 放满了：撤最早的那张（它至少显示满 MIN_SHOW 秒，不够就等到够了再撤、新的跟着晚一点出）
            active = [o for o in shown if o["until"] > t]
            top = _fit(active, im.height, lo, hi)
            if top is not None:
                break
            old = min(active, key=lambda o: o["at"])
            t = max(t, old["at"] + min(MIN_SHOW, old["until"] - old["at"]))
            old["until"] = min(old["until"], t)
        until = min(it["until"] + (t - t0), it.get("hi", total), total)
        if until - t < 1:  # 等到快结尾了：不出了
            continue
        f = f"{name}_sc{n}.png"
        im.save(out_dir / f)
        shown.append({"file": f, "at": it["at"] if t == t0 and it["at"] >= 0 else round(t, 3), "until": round(until, 2),
                      "x": x - sh, "y": round(top), "top": top, "h": im.height})
    if shown:
        sent = sum(1 for it in got if it.get("sent"))
        log(f"  贴 {len(shown)} 张 SC 卡片" + (f"（勾了 {sent} 张发出时贴的）" if sent else ""))
    return [{k: o[k] for k in ("file", "at", "until", "x", "y")} for o in shown]
