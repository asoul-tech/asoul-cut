"""AI 修正（可选，correct.enabled）：让大模型改转写里的错字、补漏掉的个别字，口语原样保留（重复、说一半改口、
没说完的半句话、语气词），得到一份"增强版原文"。

存在 transcript_ai.json，只记改过的句子：{"s": 原句开始时间, "raw": 原文, "t": 修正后}，和人工改字一样按
（开始时间, 原文）对应；不改 transcript.json，也不直接上字幕。用在：
- AI 定位、话题时间线：喂给模型的转写换成修正后的（行号不变）
- 起标题：原文后面附上修正，标题出处引用时优先用修正后的字（人工改过的字更优先）
- 审核界面：逐句显示，人点"采用"才写进 transcript_edits.json

实时模式每转写完一块接着修新增的句子（covered 记修到第几句，fp 是前 covered 句原文的指纹，转写重跑过就从头修）。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

from . import hotwords, media, prompts, roomlog, usage
from .llm import make_llm
from .session import Recording, load_json, save_json
from .transcript import edit_key, is_echo, load_named, norm_text

FILE = "transcript_ai.json"

SYSTEM = "你是 A-SOUL 虚拟偶像直播的字幕校对员。只输出 JSON。"

SCHEMA = {
    "type": "object",
    "properties": {"fixes": {"type": "array", "items": {
        "type": "object",
        "properties": {"line": {"type": "integer"}, "text": {"type": "string"}},
        "required": ["line", "text"],
    }}},
    "required": ["fixes"],
}


def _fp(segs: list[dict], n: int) -> str:
    return hashlib.sha1(json.dumps([[round(s["s"], 2), s["t"]] for s in segs[:n]], ensure_ascii=False).encode()).hexdigest()


def load(rec: Recording) -> dict[tuple[float, str], str]:
    """{(开始时间, 原文): 修正后}；没开 / 没修过是空的。"""
    p = rec.p(FILE)
    if not p.exists():
        return {}
    return {edit_key(f["s"], f["raw"]): f["t"] for f in load_json(p).get("fixes", [])}


def ai_text(seg: dict, fixes: dict) -> str | None:
    """这句的修正（叠加过人工改字的句子按 orig 找原文）。"""
    return fixes.get(edit_key(seg["s"], seg.get("orig", seg["t"])))


def _sound_alike(old: str, new: str) -> bool:
    """被替换的字和原来的读音像不像：逐字比拼音（同音 1 分，声母或韵母相同 0.5 分），平均够 0.5；
    字数变了的按整串拼音比。识别错的字基本都是同音、近音字，读音差很远的是模型在猜（10-04 实测「联系」→「上舰」、
    「大家」→「拉拉」、「看起来」→「跳起来」）。"""
    from pypinyin import Style, lazy_pinyin

    if len(old) != len(new):
        return SequenceMatcher(None, "".join(lazy_pinyin(old)), "".join(lazy_pinyin(new))).ratio() >= 0.75
    py = [lazy_pinyin(x) for x in (old, new)]
    ini = [lazy_pinyin(x, style=Style.INITIALS, strict=False) for x in (old, new)]
    fin = [lazy_pinyin(x, style=Style.FINALS, strict=False) for x in (old, new)]
    score = sum(1.0 if p == q else 0.5 if (i and i == j) or f == g else 0.0
                for p, q, i, j, f, g in zip(py[0], py[1], ini[0], ini[1], fin[0], fin[1]))
    return score / len(old) >= 0.5


def plausible(raw: str, new: str, terms: list[str] | tuple = ()) -> bool:
    """修正是不是"改错字、补漏字"：替换的字要读音相近，插入每处最多 3 个字，不许删字（重复、说一半改口、
    多余的字都是口语，要保留）；只改了标点不算修正。terms（热词）：靠插字凑出原文里没有的热词不算
    （10-19 实测「博得魂们一笑」→「博得一个魂们一笑」，和火山的固定热词误插一个毛病）。"""
    a, b = norm_text(raw), norm_text(new)
    if not b or a == b:
        return False
    inserted = set()
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "delete" or (op == "insert" and j2 - j1 > 3) or (op == "replace" and not _sound_alike(a[i1:i2], b[j1:j2])):
            return False
        if op == "insert":
            inserted.update(range(j1, j2))
    for w in filter(None, (norm_text(t) for t in terms)):
        if w in b and w not in a:
            k = b.find(w)
            while k >= 0:
                if inserted & set(range(k, k + len(w))):
                    return False
                k = b.find(w, k + 1)
    return True


def _strip_who(raw: str, new: str) -> str:
    """模型常在句子前面加上"成员："（10-04 实测「乃琳：哎，等一下…」），原文没有就去掉。"""
    m = re.match(r"\s*[^\s，。！？：:]{1,8}[：:]\s*", new)
    return new[m.end():] if m and not re.match(r"\s*[^\s，。！？：:]{1,8}[：:]", raw) else new


def _who(seg: dict) -> str:
    m = seg.get("member")
    return f"{m}：" if m and m != "待定" else ""


def _line(segs: list[dict], i: int) -> str:
    return f"#{i} [{media.fmt_ts(segs[i]['s'])}] {_who(segs[i])}{segs[i]['t']}"


def _ask(llm, cfg: dict, header: str, guide: str, terms: str, segs: list[dict], lo: int, hi: int) -> dict[int, str]:
    ctx_lo = max(0, lo - cfg["correct"]["context_lines"])
    context = cfg["asr"].get("context", "")
    body = [_line(segs, i) for i in range(lo, hi + 1) if not (context and is_echo(segs[i]["t"], context))]
    if not body:
        return {}
    ctx = "\n".join(_line(segs, i) for i in range(ctx_lo, lo)) or "（没有）"
    known = "；".join(str(x).strip() for x in cfg["correct"].get("known_errors") or [] if str(x).strip())
    known = f"\n常见的识别错误（读音像、上下文也说得通才改，别处的同样字词不要动）：{known}\n" if known else ""
    prompt = f"""{header}

{guide}

词表（成员名、圈内词）：{terms}
{known}
上文（只用来理解，不要输出）：
{ctx}

要校对的句子，每行格式 "#行号 [时间] 说话人：文本"（认不出说话人时没有"说话人："）：
{chr(10).join(body)}

只输出要改的行，没改的不要输出；text 是这一行改好后的整句，只写说的话本身，前面不要加行号、时间和"成员："。
输出格式：{{"fixes": [{{"line": 行号, "text": "改好后的整句"}}]}}"""
    res = llm.chat_json(SYSTEM, prompt, SCHEMA, temperature=0)
    out = {}
    for f in res.get("fixes", []):
        try:
            i = int(f["line"])
        except (KeyError, TypeError, ValueError):
            continue
        t = f.get("text")
        if not (lo <= i <= hi and isinstance(t, str)):
            continue
        t = _strip_who(segs[i]["t"], t.strip())
        if plausible(segs[i]["t"], t, terms.split()):
            out[i] = t
    return out


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def run_correct(rec: Recording, segs: list[dict] | None = None, force: bool = False, log=print) -> dict:
    """修还没修过的句子（离线一次修完，实时模式每块调一次），返回 transcript_ai.json 的内容。"""
    cfg = rec.cfg
    segs = segs if segs is not None else load_named(rec)
    path = rec.p(FILE)
    data = load_json(path) if path.exists() and not force else {}
    covered = data.get("covered", 0)
    if covered > len(segs) or data.get("fp") != _fp(segs, covered):
        covered, data = 0, {}
    if covered >= len(segs):
        return data
    tic = time.time()
    llm = make_llm(cfg, "correct")
    new = fix_lines(rec, segs, covered, llm=llm, log=log)
    data = {"model": llm.label, "prompt": prompts.label(cfg, "correct"), "covered": len(segs), "fp": _fp(segs, len(segs)),
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "fixes": [f for f in data.get("fixes", [])] + new}
    save_json(path, data)
    log(f"  AI 修正：{len(segs) - covered} 句里改了 {len(new)} 句（{llm.label}，{time.time() - tic:.0f}s）")
    return data


def fix_lines(rec: Recording, segs: list[dict], lo: int = 0, llm=None, log=print) -> list[dict]:
    """修 segs[lo:]，返回改了的那些 [{s, raw, t}]，不写文件（run_correct 写；跟直播中重转已转完的部分时 retx 拿去和原来的拼上）。"""
    cfg = rec.cfg
    llm = llm or make_llm(cfg, "correct")
    guide = prompts.get(cfg, "correct", log=log)
    terms = " ".join(hotwords.fixed(cfg, style=False))  # 风格的热词只给转写服务，不进大模型的提示词（硬插的教训）
    info = rec.meta.get("record_info", {})

    def header(lo: int) -> str:  # 直播中途改了标题：每一批写那一批开始时的标题（没改过和原来一样）
        return f"主播：{info.get('name', '未知')}　直播标题：{roomlog.info_at(rec, segs[lo]['s']).get('title', '未知')}"
    n = cfg["correct"]["batch_lines"]
    spans = [(a, min(a + n, len(segs)) - 1) for a in range(lo, len(segs), n)]
    with ThreadPoolExecutor(max(1, llm.concurrency)) as ex:
        got = list(ex.map(lambda sp: _ask(llm, cfg, header(sp[0]), guide, terms, segs, *sp), spans))
    return [{"s": round(segs[i]["s"], 2), "raw": segs[i]["t"], "t": t} for g in got for i, t in sorted(g.items())]
