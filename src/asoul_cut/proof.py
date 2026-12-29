"""AI 校对一段（审核页面转写栏「AI 校对…」，人点了才跑，不点什么都不做）。

和整场跑的 AI 修正（correct.py）分开：这里只把人指定的那几句（这条片段 / 选中的几句 / 转写栏里列出来的）送给模型，
免得把整场录播都塞进去；看的是审核过的字幕（人改过的字、补的句子都算），不是转写原文。
起因：成员之间说到对方时，转写把 ta 一律写成「他」。

模型只给建议，存在 transcript_proof.json，不动 transcript.json、也不直接改字幕：
  {"items": [{"s": 原句开始时间, "raw": 转写原文, "base": 扫描时的字, "t": 建议改成, "what": [...], "at": ...}
             | {"line": 补的句子的编号, "base": …, "t": …}],
   "no": [人点了「不改」的：{"s", "raw", "t"} | {"line", "t"}]}
审核页面在句子下面显示成 diff（划掉的是原来的、绿字是改成的），人一条条点「通过」才写进 transcript_edits.json
（和手动改字走同一个接口，「还原」就能撤回）；点「不改」记进 no，同一条建议不再出现。
句子的字在扫描之后又变了（base 对不上）的建议不显示。

查什么（what）：
- pron：人称代词 他 / 她 / 它。本地把关：只收这三个字互相换的，别的字、标点一律按原句的来
- typo：错字、漏字，规则和提示词同 AI 修正（correct.plausible：读音相近、不删字、插入每处最多 3 个字）
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

from . import correct, hotwords, prompts, roomlog, usage
from .llm import choices, make_llm, model_spec
from .session import Recording, load_json, save_json
from .transcript import is_echo, load_edited, norm_text

FILE = "transcript_proof.json"
WHAT = {"pron": "他 / 她 / 它", "typo": "错字、漏字"}
PRON = "他她它"
AFTER_LINES = 4  # 每批后面再给几句下文（只看不改）：ta 指的是谁有时要看后面
MAX_LINES = 400  # [correct] proof_max_lines 没填时一次最多送多少句

# 选模型：
# [llm] proof 默认是空的，没选就不能校对；设置页第 9 步列出能选的和下面的实测结果，顺序就是推荐的顺序。
# 按「提供方/模型」记：config 里把同名的换成别的模型，就不显示这里的成绩。两遍加起来的数：
# pron = (该改的改对几个, 该改的一共几个, 建议里有错的几句, 一共建议几句)，typo 一样（错字）；
# sec / yuan = 一条 90 句的片段两样都查，大约几秒、几元
# 测试集：18 段真实字幕 269 个他 / 她 / 它（97 个该改）、错字 30 处（多数是人工改过的字）；答案是按文字标的，没听音频。
# 改了提示词、换了模型要重测，这里的数跟着改。
TESTED_AT = "2026-12"
TESTED = {
    "aliyun/kimi-k3": {"pron": (172, 194, 6, 167), "typo": (41, 60, 20, 63), "sec": 5, "yuan": 0.15,
                       "good": True, "note": "效果最好：错字改得最多，他 / 她 / 它也错得最少。错字爱多改，大约三成不该采纳，要一条条看"},
    "aliyun/deepseek-v4.1-flash": {"pron": (157, 194, 10, 160), "typo": (20, 60, 0, 20), "sec": 2, "yuan": 0.006,
                                   "good": True, "note": "最快、最省钱：改得少，但测的时候错字一处都没改错。怕改错、不想挑就用它"},
    "aliyun/qwen3.8-max": {"pron": (174, 194, 19, 191), "typo": (30, 60, 15, 51), "sec": 7, "yuan": 0.1,
                           "note": "两样都还行，错字比 kimi-k3 改得少"},
    "aliyun/qwen3.7-plus": {"pron": (172, 194, 15, 177), "typo": (17, 60, 23, 41), "sec": 8, "yuan": 0.023,
                            "note": "只查他 / 她 / 它时不错，便宜；错字建议一半以上是错的，别拿它查错字"},
    "aliyun/qwen3.8-flash": {"pron": (158, 194, 27, 188), "typo": (16, 60, 3, 19), "sec": 4, "yuan": 0.008,
                             "note": "便宜，漏得多一些；同样的价钱 deepseek 错得更少"},
    "aliyun/glm-5.2": {"pron": (176, 194, 63, 227), "typo": (25, 60, 17, 44), "sec": 5, "yuan": 0.066,
                       "note": "不推荐：建议里错的多，爸爸、电影里的男角色也会改成「她」"},
}
# 也测过、没放进选项的（设置页底下写一句，免得有人自己加进 config.toml）
TESTED_BAD = ("旧版 qwen-flash（他 / 她 / 它的建议一半是错的，错字一处没改对）、旧版 qwen-plus（约四成是错的）、deepseek-v4-pro（该改的漏掉四成以上）、"
              "glm-5.3 / step-3.7-flash / step-5-preview（一直在思考，一段十几秒到几分钟）")

_lock = threading.Lock()  # 只有审核界面这个进程写这个文件（跟直播的进程不碰它）

PRON_GUIDE = """语音识别分不出「他 / 她 / 它」，转写里几乎一律写成了「他」。按上下文判断每个「他 / 她 / 它」指的是谁，写错的改过来：
- 指女生 → 她、她们。A-SOUL 的成员（{members}）都是女生：成员之间互相说到对方、说到别的女主播、女性朋友和家人，都用「她」
- 指男生，或者有男有女、不分男女的一群人（观众、粉丝、大家、工作人员）→ 他、他们
- 指东西、动物、游戏里不是人的角色 → 它、它们
- 「他们、他俩、他自己、他的」里的这个字一样要看
- 看不出指的是谁、分不清男女的：不改"""
PRON_ONLY = "你只做这一件事：除了这三个字互相换，别的字、标点一个都不要动，句子不要增删。原来就写对的行不要输出。"
PRON_TOO = "另外，这次人称代词也要改（上面说的「他/她/它不用改」这次不算）："


class NoModel(ValueError):
    """还没选 AI 校对用哪个模型（[llm] proof 是空的，或者选的那个在 [models] 里没有了）。"""


def model_of(cfg: dict) -> str:
    """AI 校对选的模型名；没选抛 NoModel（没有默认：要用户自己选过才能用）。"""
    name = str(cfg["llm"].get("proof") or "")
    if name in cfg["models"]:
        return name
    why = f"AI 校对选的模型「{name}」没有了" if name else "还没选 AI 校对用哪个模型"
    raise NoModel(f"{why}：到「设置」第 9 步看着实测结果选一个，选了才能用")


def models(cfg: dict) -> dict:
    """设置页第 9 步、审核页面「AI 校对…」菜单：选了哪个、能选哪些（测过的按推荐顺序在前，带成绩；别的写没测过）。"""
    order = list(TESTED)
    rows = []
    for c in choices(cfg):
        spec = model_spec(cfg, c["name"])
        if spec["backend"] == "ollama" and spec.get("vision"):  # 本地看图模型，不拿来校对
            continue
        key = f"{spec.get('provider', 'ollama')}/{spec['model']}"
        rows.append({"name": c["name"], "model": c["model"], "source": c["source"], "provider": spec.get("provider", "ollama"),
                     "desc": c["desc"], "tested": TESTED.get(key), "rank": order.index(key) if key in order else len(order)})
    rows.sort(key=lambda r: r["rank"])
    try:
        cur, why = model_of(cfg), ""
    except NoModel as e:
        cur, why = "", str(e)
    return {"current": cur, "why": why, "rows": rows, "tested_at": TESTED_AT, "bad": TESTED_BAD}


def key_of(seg: dict) -> str:
    """一句字幕认哪一句：转写里的按 开始时间 + 转写原文（和人工改字一样），人工补的 / 字幕微调里拆并过的按编号。"""
    if seg.get("added"):
        return f"a:{seg['added']}"
    return f"s:{round(float(seg['s']), 2)}:{seg.get('orig', seg['t'])}"


def _ikey(item: dict) -> str:
    """建议、「不改」记录、页面传来的句子（{s, orig} / {line}）认哪一句。"""
    if item.get("line"):
        return f"a:{item['line']}"
    return f"s:{round(float(item['s']), 2)}:{item.get('raw', item.get('orig', ''))}"


def load(rec: Recording) -> dict:
    p = rec.p(FILE)
    doc = load_json(p) if p.exists() else {}
    return {"items": doc.get("items", []), "no": doc.get("no", [])}


def diff(a: str, b: str) -> list[list[str]]:
    """逐字对比，给页面画 diff：[["=", 没变的字], ["-", 去掉的], ["+", 加上的], ["~", 原来的, 改成的]]。"""
    out = []
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out.append(["=", a[i1:i2]])
        elif op == "delete":
            out.append(["-", a[i1:i2]])
        elif op == "insert":
            out.append(["+", b[j1:j2]])
        else:
            out.append(["~", a[i1:i2], b[j1:j2]])
    return out


def pron_fix(base: str, new: str) -> str | None:
    """只收「他 / 她 / 它」互相换的：模型顺手动了别的字、增删了字的整条不要；标点、空格按原句的来
    （模型常顺手改标点）。没有要换的返回 None。"""
    pos = [i for i, ch in enumerate(base) if norm_text(ch)]
    nb = norm_text(new)
    if len(pos) != len(nb):
        return None
    out = list(base)
    for i, ch in zip(pos, nb):
        if norm_text(base[i]) == ch:
            continue
        if base[i] not in PRON or ch not in PRON:
            return None
        out[i] = ch
    fixed = "".join(out)
    return fixed if fixed != base else None


def _guide(cfg: dict, what: set[str], log=print) -> str:
    members = "、".join(k for k in cfg["subtitle"]["colors"] if k != "通用") or "嘉然、贝拉、乃琳"
    pron = PRON_GUIDE.format(members=members)
    if what == {"pron"}:
        return f"{pron}\n{PRON_ONLY}"
    guide = prompts.get(cfg, "correct", log=log)
    return f"{guide}\n\n{PRON_TOO}\n{pron}" if "pron" in what else guide


def _body(cfg: dict, segs: list[dict], idx: list[int]) -> tuple[str, bool]:
    """这批要校对的句子，按原来的顺序；夹在中间、不用校对的句子（没有 他 / 她 / 它 的、没选中的）也带上，用「-」开头、没有行号，
    模型才知道说的是谁。
    返回 (文字, 有没有带中间的句子)。"""
    line, want = correct._line, set(idx)  # noqa: SLF001 — 行的写法和 AI 修正一样
    context = cfg["asr"].get("context", "")
    out, mid = [], False
    for i in range(idx[0], idx[-1] + 1):
        if i in want:
            out.append(line(segs, i))
        elif not (context and is_echo(segs[i]["t"], context)):
            out.append("- " + line(segs, i).split(" ", 1)[1])
            mid = True
    return "\n".join(out), mid


def _ask(llm, cfg: dict, header: str, guide: str, terms: str, segs: list[dict], idx: list[int], what: set[str]) -> dict[int, str]:
    """问一批（idx：这批要校对的行号，从小到大），返回 {行号: 建议}，已经过本地把关。"""
    line = correct._line  # noqa: SLF001 — 行的写法和 AI 修正一样
    n_ctx = cfg["correct"]["context_lines"]
    ctx = "\n".join(line(segs, i) for i in range(max(0, idx[0] - n_ctx), idx[0])) or "（没有）"
    after = "\n".join(line(segs, i) for i in range(idx[-1] + 1, min(len(segs), idx[-1] + 1 + AFTER_LINES))) or "（没有）"
    extra = ""
    if "typo" in what:
        known = "；".join(str(x).strip() for x in cfg["correct"].get("known_errors") or [] if str(x).strip())
        extra = f"\n词表（成员名、圈内词）：{terms}\n" + (
            f"常见的识别错误（读音像、上下文也说得通才改，别处的同样字词不要动）：{known}\n" if known else "")
    body, mid = _body(cfg, segs, idx)
    mid = "；用「-」开头、没有行号的是夹在中间的句子，只用来理解，不要输出" if mid else ""
    prompt = f"""{header}

{guide}
{extra}
上文（只用来理解，不要输出）：
{ctx}

要校对的句子，每行格式 "#行号 [时间] 说话人：文本"（认不出说话人时没有"说话人："）{mid}：
{body}

下文（只用来理解，不要输出）：
{after}

只输出要改的行，没改的不要输出；text 是这一行改好后的整句，只写说的话本身，前面不要加行号、时间和"成员："。
输出格式：{{"fixes": [{{"line": 行号, "text": "改好后的整句"}}]}}"""
    res = llm.chat_json(correct.SYSTEM, prompt, correct.SCHEMA, temperature=0)
    want, out = set(idx), {}
    for f in res.get("fixes", []):
        try:
            i = int(f["line"])
        except (KeyError, TypeError, ValueError):
            continue
        t = f.get("text")
        if i not in want or not isinstance(t, str):
            continue
        base = segs[i]["t"]
        t = correct._strip_who(base, t.strip())  # noqa: SLF001
        if what == {"pron"}:
            t = pron_fix(base, t)
        elif not correct.plausible(base, t, terms.split()):
            t = pron_fix(base, t) if "pron" in what else None  # 顺手动了标点、别的字没过关：他 / 她 / 它 换对的还是要
        if t and t != base:
            out[i] = t
    return out


def _batches(idx: list[int], size: int, gap: int) -> list[list[int]]:
    """要校对的行号分批：一批最多 size 句；中间隔了 gap 句以上没选的（多段的片段、零散选的几句）另起一批，各带各的上下文。"""
    out: list[list[int]] = []
    for i in idx:
        if out and len(out[-1]) < size and i - out[-1][-1] <= gap:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def max_lines(cfg: dict) -> int:
    return int(cfg["correct"].get("proof_max_lines") or MAX_LINES)


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def scan(rec: Recording, cid: str | None, items: list[dict], what=("pron",), log=print) -> dict:
    """校对 items 指的那几句（页面传来的 {s, orig} / {line}，见 key_of），建议存进 transcript_proof.json。
    返回 {lines: 送了几句, found: 建议改几句, model}。没选模型（NoModel）、句数超过上限、没选查什么抛 ValueError；模型出错照原样抛。"""
    cfg = rec.cfg
    model_of(cfg)
    what = {w for w in what if w in WHAT}
    if not what:
        raise ValueError("没选查什么")
    if not rec.has("transcript.json"):
        raise ValueError("这个录播还没有转写")
    want = {_ikey(x) for x in items}
    context = cfg["asr"].get("context", "")
    segs = [s for s in load_edited(rec) if not s.get("deleted") and s.get("t")]
    idx = [i for i, s in enumerate(segs) if key_of(s) in want and not (context and is_echo(s["t"], context))]
    if "typo" not in what:  # 只查人称的：没有这三个字的句子不用问（夹在中间的照样带着当上下文，见 _body）
        asked = [i for i in idx if any(ch in PRON for ch in segs[i]["t"])]
    else:
        asked = idx
    cap = max_lines(cfg)
    if len(asked) > cap:
        raise ValueError(f"这次要送 {len(asked)} 句，一次最多 {cap} 句：把范围调小一点，分几次校对")
    scanned = {key_of(segs[i]) for i in asked}
    found: dict[int, str] = {}
    label = ""
    tic = time.time()
    if asked:
        llm = make_llm(cfg, "proof")
        label = llm.label
        guide = _guide(cfg, what, log)
        terms = " ".join(hotwords.fixed(cfg, style=False))
        info = rec.meta.get("record_info", {})
        from .voiceprint import lineup_of

        lineup = lineup_of(rec)

        def header(i: int) -> str:
            h = f"主播：{info.get('name', '未知')}　直播标题：{roomlog.info_at(rec, segs[i]['s']).get('title', '未知')}"
            return h + (f"　这场直播的成员：{'、'.join(lineup)}" if lineup else "")
        groups = _batches(asked, cfg["correct"]["batch_lines"], cfg["correct"]["context_lines"])
        with ThreadPoolExecutor(max(1, llm.concurrency)) as ex:
            for got in ex.map(lambda g: _ask(llm, cfg, header(g[0]), guide, terms, segs, g, what), groups):
                found.update(got)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        doc = load(rec)
        no = {(_ikey(x), x["t"]) for x in doc["no"]}
        new = []
        for i, t in sorted(found.items()):
            s = segs[i]
            if (key_of(s), t) in no:
                continue
            ident = {"line": s["added"]} if s.get("added") else {"s": round(float(s["s"]), 2), "raw": s.get("orig", s["t"])}
            new.append({**ident, "base": s["t"], "t": t, "what": sorted(what), "model": label, "at": now})
        # 这次问过的句子：原来的建议换成这次的（这次没建议的就没有了）；没问的句子、上次查得比这次多的
        # （上次查了错字、这次只查人称）而这次又没有新建议的，原来的留着
        fresh = {_ikey(x) for x in new}
        doc["items"] = [x for x in doc["items"] if _ikey(x) not in fresh
                        and not (_ikey(x) in scanned and set(x.get("what") or WHAT) <= what)] + new
        save_json(rec.p(FILE), doc)
    log(f"  AI 校对：{len(asked)} 句里建议改 {len(new)} 句（{label or '没调模型'}，{time.time() - tic:.0f}s）")
    return {"lines": len(asked), "found": len(new), "model": label}


def dismiss(rec: Recording, item: dict, t: str) -> None:
    """人点了「不改」：这句的这条建议（item = {s, orig} / {line}，t = 建议的字）记下来，以后不再显示、再校对也不再提。
    整场 AI 修正（correct.py）给的建议也能这样去掉。"""
    k = _ikey(item)
    with _lock:
        doc = load(rec)
        doc["items"] = [x for x in doc["items"] if not (_ikey(x) == k and x["t"] == t)]
        if not any(_ikey(x) == k and x["t"] == t for x in doc["no"]):
            ident = {"line": item["line"]} if item.get("line") else {"s": round(float(item["s"]), 2), "raw": item.get("orig", "")}
            doc["no"].append({**ident, "t": t, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        save_json(rec.p(FILE), doc)


def attach(rec: Recording, segs: list[dict]) -> list[dict]:
    """给审核页面的转写句子带上建议：ai（建议改成的整句）、ai_ops（逐字 diff）、ai_src（"proof" = 这里校对出来的，
    "all" = 整场 AI 修正的，调用的人先放好了 ai）。人点了校对的盖过整场的；字在校对之后又变了的、点过「不改」的不带。"""
    doc = load(rec) if rec.p(FILE).exists() else {"items": [], "no": []}
    by_key = {_ikey(x): x for x in doc["items"]}
    no = {(_ikey(x), x["t"]) for x in doc["no"]}
    for s in segs:
        if s.get("deleted"):
            s.pop("ai", None)
            continue
        k = key_of(s)
        it = by_key.get(k)
        if it and it["base"] == s["t"] and it["t"] != s["t"]:
            s["ai"], s["ai_src"] = it["t"], "proof"
        elif s.get("ai"):
            s["ai_src"] = "all"
        if not s.get("ai"):
            continue
        if (k, s["ai"]) in no:
            del s["ai"], s["ai_src"]
            continue
        s["ai_ops"] = diff(s["t"], s["ai"])
    return segs
