"""候选片段的类别：一组固定的类别在这里一处定义，选片提示词、规则补类别、审核页面的筛选和总览都用它。

"
又追加「歌舞」：A-SOUL 唱歌、跳舞的段落是很重要的一类；唱歌用现有的认歌（lyrics.py）能认出来就规则标，不只靠模型。

- 类别 CATEGORIES：搞笑、互动、歌舞、真情流露、整活/名场面、游戏、回应SC、其他。没有类别的显示「未分类」（UNSET）。
  老版本选片给的类别名（唱歌、情感、整活、名场面、杂谈）按 ALIASES 换成新的，不用重跑模型。
- 「歌舞」下面分「唱 / 跳」小标签（cat_sub），「互动」下面有「读弹幕」（dmread.py 规则比对出的主播念观众弹幕），筛选时都算在大类里。
- 候选里存的字段：
    category   自动的类别（模型给的；规则认出来的会改掉它，模型原来给的存 cat_ai）
    cat_sub    小标签（只有歌舞有：唱 / 跳）
    cat_src    "rule" = 规则定的（没有这个字段 = 模型给的）；cat_rule 是哪条规则（sc / dmread / lyrics / dance / danmaku），cat_why 是理由
    cat_manual 人工在审核页面改的 {"category", "sub"}，优先于自动的；实时模式重算候选时原样保留（follow.REVIEW_KEYS）
    songs      认出来唱了哪几首歌 [{"name", "artist"}]（唱的部分不够多、类别没改成歌舞时也记着），sing_share 是唱的部分占片段多少
- 规则（fill，不调模型）：
    回应SC   source = sc 的候选（sc.py 按 SC 在转写里比对出来的）
    互动·读弹幕  source = dmread 的候选（dmread.py 按普通弹幕在转写里比对出来的，排除了弹幕复读主播、跟弹幕刷梗）
    歌舞·唱  认歌认出了歌，而且认出来的歌词从头到尾占片段一半以上（SING_SHARE）；只认看起来像在唱歌的候选

    歌舞·跳  几乎没说话（转写每秒不到 DANCE_MAX_CPS 个字）+ 弹幕刷跳舞（DANCE_MIN_DM 条以上、占 DANCE_SHARE 以上）
    模型说是歌舞、没分唱跳的，按它写的标题摘要猜（提到唱 / 歌是唱，提到跳 / 舞是跳）
"""

from __future__ import annotations

import re
from collections import Counter

CATEGORIES = ["搞笑", "互动", "歌舞", "真情流露", "整活/名场面", "游戏", "回应SC", "其他"]
UNSET = "未分类"
SUBS = {"歌舞": ["唱", "跳"], "互动": ["读弹幕"]}
DESC = {
    "搞笑": "好笑的发言、反应、翻车",
    "互动": "和弹幕、观众、其他成员你来我往；念了 SC 并回应的算回应SC",
    "歌舞": "唱歌、跳舞；summary 里写唱的是哪首歌、跳的是什么",
    "真情流露": "感动、感谢、说心里话、情绪起伏",
    "整活/名场面": "整活、反差、出人意料的发言或操作，以后会被反复提起的名场面",
    "游戏": "打游戏时的高能操作、好笑或精彩的过程",
    "回应SC": "念了观众的 SC、回应得有内容",
    "其他": "上面都不合适",
}
# 老版本的类别名和模型常写的别名：换成（类别, 小标签）
ALIASES = {
    "唱歌": ("歌舞", "唱"), "唱": ("歌舞", "唱"), "跳舞": ("歌舞", "跳"), "舞蹈": ("歌舞", "跳"),
    "情感": ("真情流露", None), "感动": ("真情流露", None),
    "整活": ("整活/名场面", None), "名场面": ("整活/名场面", None), "整活名场面": ("整活/名场面", None),
    "杂谈": ("其他", None), "闲聊": ("其他", None),
    "回应 SC": ("回应SC", None), "念SC": ("回应SC", None), "SC": ("回应SC", None),
}
# 选片 SCHEMA 的 enum：新类别 + 别名（模型写成老名字不算错、不白重试，_make 里换成新的）
SCHEMA_ENUM = CATEGORIES + list(ALIASES)

RULE_SOURCES = ("sc", "dmread", "danmaku")  # 规则出的候选：类别出的时候就定了，不去认歌
SING_SHARE = 0.5  # 认出来的歌词从第一句到最后一句占片段这么多以上，才把类别改成歌舞·唱
SING_TEXT = re.compile(r"唱|歌|曲|♪|旋律")
SING_DM = (10, 0.1)  # 弹幕里「好听 / 唱 / 歌」至少这么多条、占这么多：也去认歌
DANCE_MAX_CPS = 1.0
DANCE_MIN_DM = 10
DANCE_SHARE = 0.15
_SUB_TEXT = {"唱": re.compile(r"唱|歌|曲"), "跳": re.compile(r"跳|舞")}


def normalize(name) -> tuple[str, str | None]:
    """类别名 → (新类别, 小标签)；空的、认不出的返回 ("", None)（显示「未分类」）。"""
    name = str(name or "").strip()
    if name in CATEGORIES:
        return name, None
    if name in ALIASES:
        return ALIASES[name]
    return "", None


def guess_sub(text: str) -> str | None:
    """歌舞的小标签按文字猜：只提到唱 / 歌是唱，只提到跳 / 舞是跳，都提到或都没有不猜。"""
    hit = [k for k, rx in _SUB_TEXT.items() if rx.search(text or "")]
    return hit[0] if len(hit) == 1 else None


def _text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "summary", "reason"))


def auto(c: dict) -> tuple[str, str | None]:
    """自动的类别（模型 / 规则）和小标签。"""
    name, sub = normalize(c.get("category"))
    if name in SUBS:
        sub = c.get("cat_sub") if c.get("cat_sub") in SUBS[name] else sub
    else:
        sub = None
    return name, sub


def _src(c: dict, name: str) -> str:
    if c.get("cat_src") == "rule" or c.get("source") in RULE_SOURCES:
        return "rule"
    return "model" if name else ""


def view(c: dict) -> dict:
    """给审核页面的：现在算哪一类（人工改的优先），从哪来的。
    {"name", "sub", "label", "src": manual / rule / model / ""，"why", "songs", "auto": 自动的那份（人工改过时才有）}"""
    name, sub = auto(c)
    src = _src(c, name)
    out = {"name": name or UNSET, "sub": sub, "src": src, "why": c.get("cat_why") or "",
           "songs": [s.get("name", "") for s in c.get("songs") or []], "ai": c.get("cat_ai") or ""}
    m = c.get("cat_manual")
    if isinstance(m, dict) and m.get("category") in CATEGORIES:
        out["auto"] = {"name": out["name"], "sub": sub, "src": src, "why": out["why"]}
        msub = m.get("sub") if m.get("sub") in SUBS.get(m["category"], []) else None
        out.update(name=m["category"], sub=msub, src="manual", why="")
    out["label"] = out["name"] + (f"·{out['sub']}" if out["sub"] else "")
    return out


def label(c: dict) -> str:
    return view(c)["label"]


def set_manual(c: dict, name: str | None, sub: str | None = None) -> None:
    """审核页面改类别：name = None 恢复自动；和自动的一样也不单独记。"""
    if name is None:
        c.pop("cat_manual", None)
        return
    if name not in CATEGORIES:
        raise ValueError(f"类别只能是 {'、'.join(CATEGORIES)}")
    sub = sub or None
    if sub is not None and sub not in SUBS.get(name, []):
        raise ValueError(f"「{name}」没有「{sub}」这个小标签")
    if (name, sub) == auto(c):
        c.pop("cat_manual", None)
    else:
        c["cat_manual"] = {"category": name, "sub": sub}


def prompt_block() -> str:
    """选片提示词里说明每一类是什么（类别和输出格式由代码拼，换了选片提示词 / 风格也不变）。"""
    rows = [f"- {k}：{v}" for k, v in DESC.items()]
    return "\n".join(["category 从下面选最贴切的一类："] + rows)


def of_model(raw) -> dict:
    """模型给的类别 → 候选的字段 {"category", "cat_sub"?}；认不出的算「其他」。"""
    name, sub = normalize(raw)
    out = {"category": name or "其他"}
    if sub:
        out["cat_sub"] = sub
    return out


# ---------- 规则补类别（不调模型）----------

def _set_rule(c: dict, name: str, sub: str | None, rule: str, why: str) -> None:
    if c.get("cat_src") != "rule":
        c["cat_ai"] = c.get("category") or ""
    c.update(category=name, cat_src="rule", cat_rule=rule, cat_why=why)
    if sub:
        c["cat_sub"] = sub
    else:
        c.pop("cat_sub", None)


def _unset_rule(c: dict) -> None:
    """规则不再成立（改了起止、唱的部分不够了）：回到模型原来给的。"""
    name, sub = normalize(c.pop("cat_ai", ""))
    c["category"] = name
    for k in ("cat_src", "cat_rule", "cat_why", "cat_sub"):
        c.pop(k, None)
    if sub:
        c["cat_sub"] = sub


def decide(c: dict, sung: dict | None = None, dance: str | None = None) -> None:
    """按规则定一个候选的自动类别（原地改）。sung = 认歌结果 {"songs", "share"}（None = 这次没认，不动认歌相关的），
    dance = 跳舞规则的理由（"" = 查过不是，None = 没查）。人工改的（cat_manual）不受影响，它本来就优先。"""
    raw = c.get("category")
    name, sub = normalize(raw)
    if raw and name and (name != raw or (sub and not c.get("cat_sub"))):  # 老名字换成新的，来源不变
        c["category"] = name
        if sub:
            c["cat_sub"] = sub
    if sung is not None:
        if sung.get("songs"):
            c["songs"] = sung["songs"]
            c["sing_share"] = round(float(sung.get("share") or 0), 2)
        else:
            c.pop("songs", None)
            c.pop("sing_share", None)
    rule = c.get("cat_rule") if c.get("cat_src") == "rule" else None
    if c.get("source") == "sc":
        who = (c.get("sc") or [{}])[0]
        _set_rule(c, "回应SC", None, "sc", f"按弹幕里的 SC 在转写里对上了主播念它的地方（{who.get('user', '')} ¥{who.get('price', '')}）")
        return
    if c.get("source") == "dmread":
        _set_rule(c, "互动", "读弹幕", "dmread", c.get("cat_why") or "按弹幕在转写里对上了主播念它的地方")
        return
    if c.get("source") == "danmaku" or rule == "danmaku":
        return  # 转写为空、按弹幕出的候选，出的时候就按弹幕定了
    sing_ok = bool(c.get("songs")) and c.get("sing_share", 0) >= SING_SHARE
    if sung is not None and sing_ok:
        names = "".join(f"《{s['name']}》" for s in c["songs"])
        _set_rule(c, "歌舞", "唱", "lyrics", f"认出唱的是{names}，认出来的歌词占片段 {c['sing_share']:.0%}")
    elif dance:
        _set_rule(c, "歌舞", "跳", "dance", dance)
    elif rule in ("lyrics", "dance") and ((rule == "lyrics" and sung is not None) or (rule == "dance" and dance is not None)):
        _unset_rule(c)
    name = normalize(c.get("category"))[0]
    if name == "歌舞" and not c.get("cat_sub"):
        s = guess_sub(_text(c))
        if s:
            c["cat_sub"] = s


def _dm_kept(dm, c: dict) -> dict:
    """这条留下的部分的弹幕概况（条数、各类反应）：多段时中间剪掉的部分不算，跨文件的段不算（dm 是候选所在文件的弹幕）。"""
    parts = [p for p in (c.get("parts") or []) if not p.get("rid")]
    if len(parts) < 2:
        return dm.window(c["start"], c["end"], top_n=1)
    count, reactions = 0, {}
    for p in parts:
        w = dm.window(p["s"], p["e"], top_n=1)
        count += w["count"]
        for k, v in w["reactions"].items():
            reactions[k] = reactions.get(k, 0) + v
    return {"count": count, "reactions": reactions}


def maybe_singing(c: dict, dm=None) -> bool:
    """值不值得去认歌（要联网，只认看起来像在唱的）：模型说是歌舞、标题摘要提到唱 / 歌、弹幕刷好听。"""
    if auto(c)[0] == "歌舞" or SING_TEXT.search(_text(c)):
        return True
    if dm is None:
        return False
    w = _dm_kept(dm, c)
    music = w["reactions"].get("music", 0)
    return music >= SING_DM[0] and music >= SING_DM[1] * max(w["count"], 1)


def singing(rec, c: dict, log=print) -> dict:
    """认这个候选里唱的歌（和出片同一份：render.clip_segments，结果缓存在 clips/<id>/lyrics.json）。
    返回 {"songs": [{"name", "artist"}], "share": 认出来的歌词从头到尾占成片多少}；联网出错往外抛（这次不算认过）。"""
    from . import cut, render

    pieces, _, _ = cut.layout(rec, c)
    total = max(cut.total(pieces), 0.1)
    _, songs = render.clip_segments(rec, c, log, strict=True)
    spans = sorted((min(f["s"] for f in s["fixed"]), max(f["e"] for f in s["fixed"])) for s in songs if s.get("fixed"))
    covered, end = 0.0, 0.0
    for a, b in spans:  # 几首歌的范围合起来算
        a, b = max(a, end, 0.0), min(b, total)
        if b > a:
            covered += b - a
            end = b
    return {"songs": [{"name": s["name"], "artist": s.get("artist", "")} for s in songs], "share": covered / total}


def dancing(c: dict, dm, segs: list[dict]) -> str:
    """跳舞的规则：几乎没说话 + 弹幕刷跳舞。是的话返回理由，不是返回 ""。"""
    from .transcript import norm_text

    parts = [p for p in (c.get("parts") or [{"s": c["start"], "e": c["end"]}]) if not p.get("rid")]
    dur = sum(float(p["e"]) - float(p["s"]) for p in parts)
    if dur < 15 or dm is None:
        return ""
    chars = 0.0
    for p in parts:
        for s in segs:
            ov = min(s["e"], p["e"]) - max(s["s"], p["s"])
            if ov > 0:
                chars += len(norm_text(s["t"])) * ov / max(s["e"] - s["s"], 0.1)
    cps = chars / dur
    w = _dm_kept(dm, c)
    n = w["reactions"].get("dance", 0)
    if cps <= DANCE_MAX_CPS and n >= DANCE_MIN_DM and n >= DANCE_SHARE * max(w["count"], 1):
        return f"几乎没说话（每秒 {cps:.1f} 个字），弹幕里 {n} 条在说跳舞（占 {n / max(w['count'], 1):.0%}）"
    return ""


def _range(c: dict) -> str:
    return repr((c.get("start"), c.get("end"), c.get("parts"), c.get("transition")))


def fill(rec, log=print, songs: bool = True, add_sc: bool = False) -> dict:
    """用规则给这个录播文件的候选补类别（不调模型）。songs：要不要联网认歌（还要 subtitle.lyrics 开着）；
    add_sc：先补上回应SC 候选（sc.add_candidates）和读弹幕候选（dmread.add_candidates，读弹幕开着时），老场次用；
    prepare 里已经补过了。返回各来源、各类别的个数（count）。"""
    from . import dmread, sc, store
    from .danmaku import Danmaku
    from .session import load_json

    cfg = rec.cfg
    if not rec.has("candidates.json"):
        return count([])
    if add_sc and sc.enabled(cfg) and rec.has("transcript.json"):
        try:
            sc.add_candidates(rec, log=log)
        except Exception as e:  # noqa: BLE001 — 补回应SC 是锦上添花
            log(f"  回应SC 候选没补上：{e}")
    if add_sc and dmread.enabled(cfg) and rec.has("transcript.json"):
        try:
            dmread.add_candidates(rec, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"  读弹幕候选没补上：{e}")
    dm = Danmaku.load(rec) if rec.has("danmaku.json") else None
    segs = load_json(rec.p("transcript.json")).get("segments", []) if rec.has("transcript.json") else []
    net = songs and cfg["subtitle"].get("lyrics")
    results, failed, tried = {}, 0, 0
    for c in store.load(rec)["candidates"]:
        if c.get("status") == "merged":
            continue
        sung = None
        if net and c.get("source") not in RULE_SOURCES and maybe_singing(c, dm):
            tried += 1
            try:
                sung = singing(rec, c, log=lambda m: None)
            except Exception as e:  # noqa: BLE001 — 认歌联网出错不挡别的规则，下次再认
                failed += 1
                if failed == 1:
                    log(f"  认歌没成（{e}），这次先不按歌名标")
        results[c["id"]] = (_range(c), sung, dancing(c, dm, segs) if dm is not None else None)
    with store.locked(rec):
        doc = store.load(rec)
        for c in doc["candidates"]:
            r = results.get(c.get("id"))
            if r and r[0] == _range(c):  # 认歌的这会儿人改了起止的，这次不动
                decide(c, r[1], r[2])
        store.save(rec, doc)
    st = count(doc["candidates"])
    log(f"  类别：模型 {st['src']['model']}、规则 {st['src']['rule']}、人工 {st['src']['manual']}、未分类 {st['src']['']}"
        f"（认歌 {tried} 个{f'，{failed} 个没认成' if failed else ''}）")
    return st


def count(cands: list[dict]) -> dict:
    """{"src": {model, rule, manual, ""}, "cat": {类别: 个数}, "label": {类别·小标签: 个数}}（不算并进别的候选的）。"""
    src, cat, lab = Counter({"model": 0, "rule": 0, "manual": 0, "": 0}), Counter(), Counter()
    for c in cands:
        if c.get("status") == "merged":
            continue
        v = view(c)
        src[v["src"]] += 1
        cat[v["name"]] += 1
        lab[v["label"]] += 1
    return {"src": dict(src), "cat": dict(cat), "label": dict(lab)}
