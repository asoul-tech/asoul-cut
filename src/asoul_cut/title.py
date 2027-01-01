"""AI 标题：生成候选标题 / 封面大字 / 简介 / 标签，由人工挑选定稿。

标题可以适度发挥、不能歪曲事实：
- 每条标题带出处：basis = 原话（引用、截取了某句原话）/ 概括（对内容的总结），lines = 依据的转写行号。
  引用的原话由代码按行号从转写里取（人工改字 > AI 修正 > 转写原文），模型编不出不存在的原话
- 简介里「标题出处」那行由代码按模板拼（compose_desc），每条标题各一份，审核界面选哪条标题就用哪份
- 违禁词：标题 / 封面字 / 简介命中时告诉模型"含违禁词，换个说法"并附上那条，重新起；最多 title.banned_rounds 轮，
  一条干净的标题都凑不出来就停下（need_manual），让人自己起。
- 歪曲检查：另用 llm.check 的模型对照转写查一遍，结果只在审核界面提示，不拦
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from . import correct, cut, dmread, lore, media, prompts, roomlog, rules, runtime, sc, speakers, stream, styles, topics, usage
from .llm import make_llm
from .render import clip_segments
from .session import Recording, save_json
from .speakers import SHORT_NAMES, short_name  # noqa: F401 — 老代码从这里取

SYSTEM = "你是 B 站 A-SOUL 切片区的资深 UP 主，擅长起吸引人点进来、又不歪曲事实的切片标题。只输出 JSON。"
CHECK_SYSTEM = "你是 B 站切片区的审核员，负责对照直播转写检查切片标题有没有歪曲事实。只输出 JSON。"

BASES = ["原话", "概括"]
PENDING = "【待确认】"  # 简介里还要人补的地方
MAX_TEXT = 4500


def _schema(k: int) -> dict:
    out = {
        "type": "object",
        "properties": {
            "titles": {"type": "array", "minItems": k, "items": {
                "type": "object",
                # form（写法）不写 enum、不要求：模型写成近义的叫法也认（_form_key），认不出的那条不要，不为它让 chat_json 白重试
                "properties": {"title": {"type": "string"}, "basis": {"type": "string", "enum": BASES},
                               "lines": {"type": "array", "items": {"type": "integer"}}, "form": {"type": "string"}},
                "required": ["title", "basis", "lines"],
            }},
            "cover_text": {"type": "string"},
            "cover_summary": {"type": "string"},
            # 「摞原话」封面用哪几行。不要求、不限类型（写成 "#3"、[3, 4, 5, 6] 都认，quote_cover 自己挑），写错不白重试
            "cover_lines": {"type": "array"},
            "cover_keys": {"type": "array"},  # 「关键原话」封面：几句的行号（key_cover），一样不要求、不限类型
            "description": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 10},
        },
        "required": ["titles", "cover_text", "description", "tags"],
    }
    return out


CHECK_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "ok": {"type": "boolean"}, "issue": {"type": "string"}},
        "required": ["id", "ok", "issue"],
    }}},
    "required": ["results"],
}


def load_samples(cfg: dict, limit: int = 40) -> list[str]:
    return rules.lines(cfg, "title_samples")[:limit]


def _offsets(rec: Recording) -> dict[str, float]:
    """同一场直播里各录播文件相对开播晚了多少秒（引用原话时标直播里的时间）。"""
    g = stream.group_of(rec.cfg, rec.id) or [(rec, 0.0)]
    return {r.id: t - g[0][1] for r, t in g}


class NoTranscript(ValueError):
    """这条整段都还没转写（跟直播时最新的几分钟、第一块还没转写出来）：没东西可依据，不起标题。"""


NO_TRANSCRIPT = ("这条整段都还没转写（跟直播时转写每几分钟一块，这段还没轮到），起不了标题："
                 "转写跟上以后再点「生成标题」，或者直接在「② 标题与出片」的「最终标题」「简介」里自己写")


class Clip:
    """一个候选给模型看的转写：行号从 1 起，每行记下引用时用的字（人工改字 > AI 修正 > 原文）。"""

    def __init__(self, rec: Recording, c: dict, log=print):
        self.rec, self.c = rec, c
        # 和字幕用同一份句子：滤掉复读提示词，唱歌段已换成歌词原文（行首 ♪），还知道唱的是哪首歌
        self.segs, self.songs = clip_segments(rec, c, log)
        offs = _offsets(rec)
        fixes = {}
        if rec.cfg["correct"]["enabled"]:
            for rid in {s.get("rid", rec.id) for s in self.segs}:
                r = rec if rid == rec.id else cut.open_part(rec, {"rid": rid})
                fixes.update(correct.load(r))
        self.rows = []
        for n, s in enumerate(self.segs, 1):
            ai = None if s.get("edited") or s.get("song") else correct.ai_text({**s, "s": s.get("src", s["s"])}, fixes)
            self.rows.append({"n": n, "seg": s, "ai": ai, "quote": ai or s["t"],
                              "live": s.get("src", s["s"]) + offs.get(s.get("rid", rec.id), 0.0)})
        # 在念观众 SC 原文的行标「〔念SC〕」（成片时间轴上的时间段，sc.reading_spans）：只在背景里说一句，
        # 模型照样把「乃琳：吃了晕车药满血复活」当成主播自己的事
        try:
            self.sc_spans = sc.reading_spans(sc.of_cand(rec, c)) if sc.enabled(rec.cfg) else []
        except Exception:  # noqa: BLE001 — 只是标记，算不出来就不标
            self.sc_spans = []
        # 认出的成员写名字，没认出的写代号（speakers.Labeler）；本场成员和代号的说明见 cast / note
        self.who = speakers.Labeler()
        self.text = self._format()
        from .voiceprint import lineup_of

        self.host, self.lineup = short_name(rec), lineup_of(rec)
        self.cast = speakers.cast(self.host, self.lineup)
        self.note = speakers.note(self.host, self.lineup, self.who.coded)

    def reading_sc(self, s: dict) -> bool:
        """这句是不是在念 SC 原文：和念 SC 的时间段重叠超过 0.3 秒（句子很短就超过一半）。"""
        need = min(0.3, (s["e"] - s["s"]) / 2)
        return any(min(s["e"], b) - max(s["s"], a) > need for a, b in self.sc_spans)

    def _format(self) -> str:
        out, total = [], 0
        for r in self.rows:
            s = r["seg"]
            who = self.who(s)
            tag = sc.mark("SC") if self.sc_spans and not s.get("song") and self.reading_sc(s) else ""
            line = f"#{r['n']} [{media.fmt_ts(s['s'])[3:]}] {who}{'♪' if s.get('song') else ''}{tag}{s['t']}"
            if r["ai"]:
                line += f"（AI 校对：{r['ai']}）"
            total += len(line) + 1
            if total > MAX_TEXT:
                out.append(f"……（后面还有 {len(self.rows) - len(out)} 行，省略）")
                break
            out.append(line)
        return "\n".join(out) or "（无转写，可能是唱歌片段）"

    def quotes(self, lines) -> list[dict]:
        """模型给的行号 → 引用的原话（不合法的行号丢掉，最多 3 句）。"""
        out = []
        for x in lines if isinstance(lines, list) else []:
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= len(self.rows) and all(q["n"] != n for q in out):
                r = self.rows[n - 1]
                m = r["seg"].get("member")
                out.append({"n": n, "text": r["quote"], "member": m if m and m != "待定" else "",
                            "rid": r["seg"].get("rid", self.rec.id), "src": r["seg"].get("src"), "live": r["live"]})
        return sorted(out, key=lambda q: q["n"])[:3]

    def marks(self, ns) -> list[dict]:
        """几行在转写里的位置（审核页面鼠标移到封面字候选上，右边转写里标出照搬的是哪几句；和 quotes 的 rid / src 一样）。"""
        out = []
        for n in ns:
            if 1 <= n <= len(self.rows):
                s = self.rows[n - 1]["seg"]
                out.append({"n": n, "rid": s.get("rid", self.rec.id), "src": s.get("src")})
        return out


# ---------- 「摞原话」封面的字 ----------
# 起标题时每次都要：模型只给行号，封面上的字由代码从转写里照搬（人工改字 > AI 修正 > 原文，同 Clip.quote），所以一定是她说过的话。
# AI 写的封面字（cover_text）也照样要，两种封面样式随时换、不用再调模型。
QUOTE_LINES = 6    # 封面最多摞几句
QUOTE_CHARS = 70
# 字幕的写法：句中不留标点、用空格断开；问号、感叹号留着（「一年以后？？」）。"/" 是封面字的分行符，原话里的也换成空格
_COVER_PUNCT = re.compile(r"[，。、；：,.;:“”\"'‘’「」『』（）()【】《》<>…~～—/／\\\s]+")


_FILLER_HEAD = re.compile(r"^(?:[呃嗯额]+\s*)+")  # 句首光是拖音的语气词，上封面去掉（「呃 糊在我的上牙膛上」）


def cover_line(text: str) -> str:
    """一句原话写上封面的样子：去掉标点（问号、感叹号除外），中间的换成一个空格；句首的「呃」「嗯」去掉。"""
    return _FILLER_HEAD.sub("", _COVER_PUNCT.sub(" ", text or "").strip()).strip()


def quote_cover(clip: Clip, lines, members=()) -> dict | None:
    """模型给的 cover_lines → 封面字 {text（每句一行，"/" 分开）, lines: [第一行, 最后一行], who}。
    行号取最小到最大那段，从头往后取，到 QUOTE_LINES 句或 QUOTE_CHARS 个字为止（第一句太长就截到 QUOTE_CHARS）；
    who 是这几句里说得最多的成员（members 里的，描边用她的颜色），都不是成员说的为空。行号都不对返回 None。"""
    ns = []
    for x in lines if isinstance(lines, list) else []:
        m = re.search(r"\d+", str(x))
        if m and not isinstance(x, bool) and 1 <= int(m.group()) <= len(clip.rows):
            ns.append(int(m.group()))
    if not ns:
        return None
    picked, total = [], 0
    for r in clip.rows[min(ns) - 1:max(ns)]:
        t = cover_line(r["quote"])
        if not t:
            continue
        if picked and (len(picked) >= QUOTE_LINES or total + len(t) > QUOTE_CHARS):
            break
        picked.append((r, t[:QUOTE_CHARS]))
        total += len(t)
    if not picked:
        return None
    return {"text": "/".join(t for _, t in picked), "lines": [picked[0][0]["n"], picked[-1][0]["n"]],
            "who": _top_who(picked, members)}


def _top_who(rows: list[tuple[dict, str]], members) -> str:
    said: dict[str, int] = {}
    for r, t in rows:
        m = r["seg"].get("member")
        if m and m in members:
            said[m] = said.get(m, 0) + len(t)
    return max(said, key=said.get) if said else ""


KEY_LINES = 4  # 「关键原话」封面最多几句


def key_cover(clip: Clip, lines, members=()) -> dict | None:
    """模型给的 cover_keys（最关键的几句原话的行号，可以不挨着）→ 封面字 {text, lines: [行号...], who}。
    和 quote_cover 一样由程序照搬原话（一定是说过的话），按行号顺序最多 KEY_LINES 句、加起来不超过 QUOTE_CHARS 个字。"""
    ns: list[int] = []
    for x in lines if isinstance(lines, list) else []:
        m = re.search(r"\d+", str(x))
        if m and not isinstance(x, bool) and 1 <= int(m.group()) <= len(clip.rows) and int(m.group()) not in ns:
            ns.append(int(m.group()))
    picked, total = [], 0
    for n in sorted(ns):
        t = cover_line(clip.rows[n - 1]["quote"])
        if not t:
            continue
        if picked and (len(picked) >= KEY_LINES or total + len(t) > QUOTE_CHARS):
            break
        picked.append((clip.rows[n - 1], t[:QUOTE_CHARS]))
        total += len(t)
    if not picked:
        return None
    return {"text": "/".join(t for _, t in picked), "lines": [r["n"] for r, _ in picked], "who": _top_who(picked, members)}


# ---------- 标题、封面字的写法 ----------
# 要"概括性、原文复述、简略性、只捡原话最关键的几句"几种写法一起生成、点选切换。
# 标题直接用 AI 的 26 条，封面字直接用 AI 的只有 8 条、169 条整个重写，人写的封面字中位数 21 个字、AI 的 8 个字，多是 2～4 行讲清前因后果。
# 写法和风格（styles.py）是两回事：风格管语气、用词、发挥尺度，写法管写多长、写什么。一次起标题各种写法都要，审核页面每条标着是哪种。
# 键是存进 titles.json 的（items 的 form、covers 的 form），名字和说明给模型和页面看
FORMS = {
    "summary": ("概括", "一句话讲清这段发生了什么：谁、因为什么、做了什么、结果怎样，用逗号把两三件事接起来；"
                        "最要紧的事放在前 20 个字里（B 站首页一般只显示标题前两行），不算开头的【成员】30～55 个字"),
    "retell": ("原话复述", "用这段里的原话把事情讲出来：引号引一两句原话，或者写成「乃琳：……」「弹幕：……」的对话体，"
                         "前后可以加几个字交代情境；原话意思不能改、不能安错人，不算开头的【成员】25～60 个字"),
    "key": ("关键原话", "只捡这段最关键的一两句原话（最炸、最好笑、最能说明发生了什么的那句）照着写，几乎不加别的字，不算开头的【成员】10～35 个字"),
    "short": ("简短", "抓一个最有梗的点（反差、悬念或一句话的梗），不算开头的【成员】20 个字以内"),
}
FORMS_DEFAULT = ["summary", "retell", "key", "short"]  # 起哪几种、候选里怎么排
PER_FORM = 2
# 没点别的就投哪种写法的第一条（[title] default_form，设置页第 7 步「出片默认」改）。是全局默认：审核页面没选过标题的片段都跟着它，
DEFAULT_FORM = "summary"

# 封面字的写法：summary / short 是模型写的；key / retell 模型只给行号、程序照搬原话（retell 就是原来「摞原话」用的 cover_quote）。
# 封面默认用哪种看 [cover] text_form（大字样式；摞原话样式默认用 retell），cover.default_text
COVER_FORMS = {
    "summary": "概括",
    "key": "关键原话",
    "retell": "原话复述",
    "short": "简短",
}


def title_forms(cfg: dict) -> list[str]:
    """这台电脑起标题要哪几种写法（[title] forms，按顺序排）；写 [] = 不分写法，照原来按 [title] count 起。"""
    v = cfg.get("title", {}).get("forms")
    if not isinstance(v, list):
        return list(FORMS_DEFAULT)
    return [f for i, f in enumerate(v) if f in FORMS and f not in v[:i]]


def default_form(cfg: dict) -> str:
    """没选过标题时默认用哪种写法的（[title] default_form）。"""
    v = cfg.get("title", {}).get("default_form") or DEFAULT_FORM
    return v if v in FORMS else DEFAULT_FORM


def default_title(cfg: dict, titles: dict | None) -> str:
    """AI 起的标题里默认用哪条：默认那种写法的第一条；没有那种（老标题不分写法、那种没起出来）用第一条；没有标题是空的。"""
    titles = titles or {}
    f = default_form(cfg)
    hit = next((it["title"] for it in titles.get("items") or [] if isinstance(it, dict) and it.get("form") == f), None)
    return hit or (titles.get("titles") or [""])[0]


def chosen_title(cfg: dict, c: dict) -> str:
    return c.get("chosen_title") or default_title(cfg, c.get("titles"))


_FORM_ALIAS = {"概括性": "summary", "总结": "summary", "复述": "retell", "原文复述": "retell", "原话": "retell",
               "关键句": "key", "关键": "key", "原话关键句": "key", "简略": "short", "简略性": "short", "短": "short"}


def _form_key(v) -> str | None:
    """模型填的 form（写法的名字，也认键、几个近义的叫法、多了空格书名号的）→ 键；认不出返回 None。"""
    s = str(v or "").strip(" 「」【】[]《》\"'")
    for k, (name, _) in FORMS.items():
        if s in (k, name):
            return k
    return _FORM_ALIAS.get(s)


def _fix_title(t, member: str) -> str:
    """小模型常把【】写成 [] 或漏掉成员前缀，统一修正；只剩前缀的空标题（云端模型偶尔把 JSON 写坏）返回空。"""
    if not isinstance(t, str):
        return ""
    t = re.sub(r"^\s*[\[［(（]\s*([^\]］)）]{1,8})\s*[\]］)）]\s*", r"【\1】", t.strip())
    if not t.startswith("【"):
        t = f"【{member}】{t}"
    if re.fullmatch(r"【[^】]*】\s*", t):
        return ""
    return t[:80]


def _quote_str(cfg: dict, q: dict) -> str:
    text = q["text"].strip()
    if rules.banned_hits(cfg, text):
        return f"（原话含违禁词，这里不引用）（直播 {media.fmt_ts(q['live'])}）"
    if len(text) > 60:
        text = text[:58] + "……"
    return f"「{text}」（直播 {media.fmt_ts(q['live'])}）"


SOURCE_HEAD = "标题出处："


def source_on(cfg: dict) -> bool:
    """简介里写不写「标题出处」那行（[title] desc_source，设置页第 7 步）。关了标题依据（basis / quotes）照样生成，

当晚又说默认关，
    简介只留「直播：日期 直播间《标题》」那行当出处。"""
    return bool(cfg.get("title", {}).get("desc_source", False))


def strip_source(desc: str) -> str:
    """去掉简介里的「标题出处」那行（带【待确认】的也是那行）：关了 desc_source 时，老标题、人改过的简介里还带着的也去掉。"""
    return "\n".join(x for x in desc.splitlines() if not x.lstrip().startswith(SOURCE_HEAD) and PENDING not in x)


# 起标题时按它拼，已经起过的简介不变）。
DESC_PARTS = {"intro": "AI 写的一两句介绍", "live": "直播时间和直播标题（带直播间链接）",
              "members": "本场成员的主页（「@昵称 主页链接」，一行一个）"}
DESC_PARTS_DEFAULT = ["live", "members"]


def desc_parts(cfg: dict) -> list[str]:
    """简介自动写哪几样（DESC_PARTS 的键，按固定顺序）；没写或写错是默认的。"""
    v = cfg.get("title", {}).get("desc_parts")
    if not isinstance(v, list):
        return list(DESC_PARTS_DEFAULT)
    return [k for k in DESC_PARTS if k in v]


def desc_members(rec: Recording) -> list[str]:
    """简介里列谁的主页：标了本场成员的按标的（直播间主播排第一），没标就是直播间主播；有 B 站号（speakers.UIDS）的才列。"""
    from .voiceprint import lineup_of

    host = short_name(rec)
    who = [m for m in lineup_of(rec) if m] or [host]
    who = sorted(dict.fromkeys(who), key=lambda m: m != host)
    return [m for m in who if m in speakers.UIDS and m in speakers.NICKS]


def member_lines(rec: Recording) -> list[str]:
    """「@嘉然今天吃什么 https://space.bilibili.com/672328094」这样一行一个成员（@ 后面是昵称，和链接之间留一个空格）。"""
    return [f"@{speakers.NICKS[m]} https://space.bilibili.com/{speakers.UIDS[m]}" for m in desc_members(rec)]


def compose_desc(rec: Recording, item: dict, intro: str, at: float | None = None) -> str:
    """一条标题对应的完整简介：模型写的介绍 + 代码拼的标题出处（desc_source 关了不写）+ 直播来源 + 本场成员的主页，
    介绍、直播来源、成员主页写不写看 desc_parts（默认只有后两样）。
    at：片段在录播里从第几秒开始，直播中途改了标题时直播来源写那时候的标题（roomlog）。"""
    cfg = rec.cfg
    parts = desc_parts(cfg)
    info = roomlog.info_at(rec, at)
    qs = item.get("quotes") or []
    if not source_on(cfg):
        source = ""
    elif item.get("basis") == "原话" and qs:
        who = {q["member"] for q in qs}
        who = f"{who.pop()}的原话" if len(who) == 1 and "" not in who else "直播里的原话"
        source = f"标题出处：引用了{who}{''.join(_quote_str(cfg, q) for q in qs)}"
    elif item.get("basis") == "原话":
        source = f"标题出处：引用了直播里的原话{PENDING}（AI 没给出是哪一句，请补上原话或改成概括）"
    elif qs:
        source = f"标题出处：对这段内容的概括，依据：{''.join(_quote_str(cfg, q) for q in qs)}"
    else:
        source = "标题出处：对这段内容的概括"
    date = info.get("start_time", "")[:10]
    live = f"直播：{date} {info.get('name', '')}直播间《{info.get('title', '')}》 https://live.bilibili.com/{info.get('roomid', '')}"
    if not info.get("roomid") and not info.get("title"):
        live = ""  # 自己剪的片段、没有弹幕文件的：不知道是哪场直播，不写一行空的「直播： 直播间《》」
    rows = [intro.strip() if "intro" in parts else "", source, live if "live" in parts else ""]
    rows += member_lines(rec) if "members" in parts else []
    return "\n".join(x for x in rows if x)


def manual_desc(rec: Recording, intro: str, at: float | None = None) -> str:
    return compose_desc(rec, {"basis": "原话"}, intro, at).replace(
        "（AI 没给出是哪一句，请补上原话或改成概括）", "（标题是人起的：写明引用了哪句原话，或者是对内容的概括）")


def drop_pending(desc: str) -> str:
    return "\n".join(x for x in desc.splitlines() if PENDING not in x)


def _rejected(kind: str, text: str, hits: list[str]) -> str:
    """换说法时告诉模型哪条不能用、含了哪个词（不说的话模型猜不到，会一直写同一个词）。"""
    why = "、".join(f"「{w}」" for w in hits)
    return f"{kind}：{text}（含{why}）"


def _entry(it: dict) -> str:
    where = "、".join(f"#{q['n']}" for q in it.get("quotes", [])) or "没给行号"
    return f"{it['title']}（出处：{it.get('basis', '概括')}，{where}）"


def check(cfg: dict, cast: str, clip_text: str, entries: list[tuple[str, str]], log=print,
          style: dict | None = None, note: str = "", songs: list[dict] | None = None) -> dict[str, dict]:
    """歪曲检查（只提示）：entries = [(编号, 要查的内容)]，返回 {编号: {"ok", "issue"}}；出错返回空。
    cast：本场成员那行（speakers.cast）；note：转写里说话人的说明（speakers.note，没认出成员时写的代号怎么看）；
    songs：认出唱的歌。style：起标题用的风格，它的发挥尺度一起交给检查的模型。"""
    if not entries:
        return {}
    style = style or styles.resolve(cfg, log=log)
    song_line = ("认出唱的歌（按歌词对出来的，比话题背景里写的歌名可靠；歌手是歌词库里写的，不一定是本场唱的人）："
                 + "、".join(f"《{s['name']}》" for s in songs) + "\n") if songs else ""
    prompt = f"""{cast}
{lore.block(cfg, end=chr(10))}片段转写（"#行号 [时间] 说话人：文本"，有错别字和同音字，按意思理解）：
{clip_text}
{note}
{song_line}谁做了什么（谁送、谁收、谁唱）转写里看不出来时，不要判成"人物写反了"；只有转写里明确对不上才算歪曲。

{styles.boundary(cfg, style)}

{prompts.get(cfg, "check", log=log)}

要检查的内容（每行一条，方括号里是编号）：
{chr(10).join(f"[{k}] {' ／ '.join(x.strip() for x in v.splitlines() if x.strip())}" for k, v in entries)}

逐条输出：id 填方括号里的编号；ok = 没有歪曲事实；有问题时 ok = false，issue 用一句话说清哪里和转写对不上（ok 时 issue 留空）。每个编号都要有。
输出格式：{{"results": [{{"id": "编号", "ok": true 或 false, "issue": "..."}}]}}"""
    try:
        llm = make_llm(cfg, "check")
        res = llm.chat_json(CHECK_SYSTEM, prompt, CHECK_SCHEMA, temperature=0)
    except Exception as e:  # noqa: BLE001 — 检查只是提示，出错不挡起标题
        log(f"  歪曲检查失败，跳过：{e}")
        return {}
    keys = [k for k, _ in entries]
    alias = {"封面": "cover", "封面字": "cover", "简介": "desc", "标题": "title"}
    out, rest = {}, []
    results = [r for r in res.get("results", []) if isinstance(r, dict)]
    for r in results:
        k = str(r.get("id", "")).strip("【】[]# ").lower()
        k = alias.get(k, f"t{k}" if k.isdigit() else k)  # 模型会把 t1 写成 1、把 desc 写成 简介
        if k in keys and k not in out:
            out[k] = {"ok": bool(r.get("ok", True)), "issue": str(r.get("issue") or ""), "model": llm.label}
        else:
            rest.append(r)
    # 编号对不上、但条数一样：按顺序对应（10-19 实测多行的简介被拆成好几条，编号写成 1~5）
    missing = [k for k in keys if k not in out]
    if missing and len(results) == len(keys):
        for k, r in zip(missing, rest):
            out[k] = {"ok": bool(r.get("ok", True)), "issue": str(r.get("issue") or ""), "model": llm.label}
    elif missing:
        log(f"  歪曲检查有 {len(missing)} 条没对上编号，跳过：{'、'.join(missing)}")
    return out


# ---------- 标题里的数字核对 ----------

_CN_DIG = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_BIG = {"万": 10_000, "亿": 100_000_000}
_CN_NUM = "零〇一二两三四五六七八九十百千万亿"
# 中文数字后面跟着量词才算数（「一起」「一下」不算）；前面有「第」的也算
_UNITS = "个次回遍首年月天日周号岁小时分钟秒块元毛斤公里米人位名场期集级倍件只条句页章层把张部台辆碗杯瓶口箱包份顿声招局轮"
_NUM_RE = re.compile(rf"(\d+(?:\.\d+)?)|第([{_CN_NUM}]+)|([{_CN_NUM}]+)(?=[{_UNITS}])")
_ANY_CN = re.compile(rf"[{_CN_NUM}]+")


def _cn_int(s: str) -> int | None:
    """中文数字 → 整数（二十、十五、一百二十、两千、三万）；「两三」「二〇二六」这种连着的几个数字（约数、年份）返回 None。"""
    total = section = num = 0
    prev_digit = False
    for ch in s:
        if ch in _CN_DIG:
            if prev_digit:
                return None
            num, prev_digit = _CN_DIG[ch], True
        elif ch in _CN_UNIT:
            section += (num or 1) * _CN_UNIT[ch]
            num, prev_digit = 0, False
        else:
            section += num
            total += section * _CN_BIG[ch]
            section = num = 0
            prev_digit = False
    return total + section + num


def _values(text: str, strict: bool) -> list[tuple[str, float]]:
    """text 里的数：(原文, 数值)。strict（标题）：中文数字要跟量词或前面有「第」；不 strict（原话）：中文数字连着的都算。"""
    out = []
    if strict:
        for m in _NUM_RE.finditer(text):
            raw = m.group(1) or m.group(2) or m.group(3)
            v = float(raw) if m.group(1) else _cn_int(raw)
            if v is not None:
                out.append((m.group(0), float(v)))
    else:
        out += [(m.group(0), float(m.group(0))) for m in re.finditer(r"\d+(?:\.\d+)?", text)]
        for m in _ANY_CN.finditer(text):
            v = _cn_int(m.group(0))
            if v is not None:
                out.append((m.group(0), float(v)))
            # 「两三个」这种连着写的：每个字单独也算（标题写「三个」也对得上）
            out += [(ch, float(_CN_DIG[ch])) for ch in m.group(0) if ch in _CN_DIG]
    return out


def number_issues(text: str, source: str, date: str = "") -> list[str]:
    """标题 / 简介里的数字在这段的原话（和弹幕）里找不到的，返回提示（只提示，不拦）。
    不查 0 和 1（「一个」「第一次」太常见）、年份、直播日期里的数。"""
    have = {v for _, v in _values(source, strict=False)}
    skip = {float(x) for x in re.findall(r"\d+", date)}
    text = re.sub(r"\d{1,2}:\d{2}(?::\d{2})?", " ", text)  # 简介里标题出处那行的直播时间
    out = []
    for raw, v in _values(text, strict=True):
        if v in (0.0, 1.0) or v in have or v in skip or (1990 <= v <= 2100 and v == int(v)):
            continue
        parts = [float(x) for x in re.findall("[0-9]+", raw)]
        if len(parts) > 1 and all(x in skip for x in parts):  # 「11.05」这种写直播日期的
            continue
        out.append(f"「{raw}」")
    return [f"{'、'.join(dict.fromkeys(out))}在这段说的话里没找到，核对一下是不是编的"] if out else []


def number_source(clip: "Clip", c: dict) -> str:
    """核对数字用的原文：这段的转写（不带行号、时间）+ 代表弹幕 + 念到的 SC + 直播标题（「叶问3」这种片名在直播标题里）。"""
    sig = c.get("signals") or {}
    dm = " ".join(str(x[0]) for x in (sig.get("rep") or sig.get("top") or []))
    live = " ".join(roomlog.titles(clip.rec))  # 直播中途改过标题的，几个标题都算
    return " ".join(s["t"] for s in clip.segs) + " " + dm + " " + " ".join(sig.get("sc") or []) + " " + live


def danmaku_line(sig: dict) -> str:
    """起标题时给模型看的这段弹幕：有代表弹幕（danmaku.representative，反应和有内容的分开）用它，
    老候选只有按条数的前几条。"""
    rep = sig.get("rep")
    if rep:
        react = "、".join(f"{t}({n})" for t, n, kind in rep if kind == "反应")
        said = "、".join(f"{t}({n})" for t, n, kind in rep if kind == "内容")
        return "；".join(x for x in (f"反应：{react}" if react else "", f"说的内容：{said}" if said else "") if x) or "无"
    return "、".join(t for t, _ in sig.get("top", [])) or "无"


def _background(rec: Recording, c: dict) -> str:
    """起标题、歪曲检查时片段以外的背景：话题（回扣了前面什么梗）+ 这段在念 / 回应的 SC、念的观众弹幕
    （念出来的是观众的话，sc.title_block / dmread.title_block）。"""
    return "\n".join(x for x in (topics.clip_background(rec, c, _offsets(rec)), sc.title_block(rec, c),
                                 dmread.title_block(rec, c)) if x)


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def generate(rec: Recording, c: dict, force: bool = False, log=print, model: str | None = None,
             prompt: str | None = None, style: str | None = None) -> dict:
    """model：临时换模型（[models] 里的名字），prompt：临时换起标题的提示词，
    style：给这一条临时换风格（只影响标题语气和发挥尺度），都是审核界面的下拉框；
    默认看 llm.title、风格指定的提示词 / [prompts] title、这一场的风格。"""
    if c.get("titles") and not force:
        return c["titles"]
    if cut.transcribed_sec(rec, c) <= 0:  # 只看得到直播标题和弹幕，模型只能编
        raise NoTranscript(NO_TRANSCRIPT)
    cfg = rec.cfg
    st = styles.resolve(cfg, style or styles.of_rec(rec), log)
    info = rec.meta.get("record_info", {})
    member = short_name(rec)
    clip = Clip(rec, c, log)
    top = danmaku_line(c.get("signals") or {})
    date = info.get("start_time", "")[:10]
    samples = load_samples(cfg)
    sample_block = ("参考这些高播放量切片标题的风格（不要照抄）：\n" + "\n".join(samples)) if samples else ""
    song_block = ""
    if clip.songs:
        names = "、".join(f"《{s['name']}》{f"（{s['artist']}）" if s['artist'] else ''}" for s in clip.songs)
        song_block = (f"片段里唱了：{names}。行首 ♪ 的是歌词原文。歌手不一定是原唱，也不一定是本场唱的人；"
                      f"唱歌片段的标题要写上歌名。\n")
    # 转写很短时摘要多半是定位阶段编的（10-04 有一条转写 42 个字、摘要写了一大段「点餐被拒」，8 个模型全照着编）
    chars = sum(len(s["t"]) for s in clip.segs)
    short_note = "注意：这段转写很短，片段摘要可能不准，以转写原文为准，不要写转写里没有的情节。\n" if chars < 80 else ""
    pieces, _, _ = cut.layout(rec, c)
    where = "、".join(f"{media.fmt_ts(p.s)}–{media.fmt_ts(p.e)}" for p in pieces)
    if len(pieces) > 1:
        where = f"由 {len(pieces)} 段拼成：{where}"
    bg = _background(rec, c)
    # 人在审核页面标过说话人：以转写里标的名字为准（选片时的摘要是标之前猜的，常把人写反）
    if any(s.get("member_src") for s in clip.segs):
        guessed = "（说话人是人工标过的：谁做了什么以转写里标的名字为准，摘要是标之前写的，人物可能不对）"
    else:
        guessed = "（选片时也没认出说话人，摘要里谁做了什么可能是猜的）" if clip.who.coded else ""
    base = f"""{clip.cast}　直播标题：{roomlog.title_text(rec, c['start'], c['end'])}　直播日期：{date}
片段时长：{cut.total(pieces):.0f} 秒（直播内 {where}）
片段摘要（选片时写的，说的范围可能比这个片段宽；和转写对不上的地方以转写为准，转写里没有的不要写进标题和简介）{guessed}：{c.get('summary', '')}
观众弹幕（观众发的，不是主播说的；要用进标题、简介就写成观众 / 弹幕说的）：{top}
{song_block}{short_note}{bg + chr(10) if bg else ""}{lore.block(cfg, end=chr(10))}
片段转写（"#行号 [片段内时间] 说话人：文本"，有错别字和同音字，理解意思即可；认出的成员写名字，没认出的写代号，没有说话人信息的不写）：
{clip.text}
{clip.note}

{sample_block}

{styles.boundary(cfg, st)}

起标题的要求：
{styles.title_req(cfg, st, prompt, log=log)}"""

    # 团播（本场成员标了好几位）：前缀写这段的主角，不默认写直播间主播
    prefix = (f"以「【成员名】」开头（写这段的主角：本场成员里的一位，几个人都是主角就写【A-SOUL】；"
              f"看不出是谁时写【A-SOUL】，不要默认写直播间主播【{member}】）" if len(clip.lineup) > 1 else f"以「【{member}】」开头")
    # 封面字几种写法都要（COVER_FORMS，审核页面点选切换）：模型写的概括（cover_summary）、简短大字（cover_text），
    # 程序照搬的关键原话（cover_keys → key_cover）、原话复述（cover_lines → quote_cover，「摞原话」样式默认用它）。
    # 照搬的原话含违禁词改不了字：这条封面默认用的就是那种时让模型换几行，不是就不为它多问（记下 quote_banned / key_banned，页面提醒）
    from . import cover as cover_mod

    dform = cover_mod.default_form(rec, c)
    cover_ask = f"""- 封面字：下面几种写法都要，审核时挑一种（模型写的用 "/" 分行；起标题的要求、风格里另说了封面字怎么写的，用在和它对得上的那种写法上）
  · cover_summary：概括，2～4 行、每行 6～12 个字，讲清这段的前因后果（谁、怎么了、结果如何），最后一行可以是反转或吐槽，
    如 "手机没电了/走路回家快迷路/碰到驼驼帮打车/差点晚开播"
  · cover_keys：关键原话，挑这段最关键的 2～{KEY_LINES} 句原话（可以不挨着），填它们的行号 [行号, 行号, ...]
  · cover_lines：原话复述（几句原话一句一行摞在画面上）：转写里连续的 3～{QUOTE_LINES} 行，填 [第一行的行号, 最后一行的行号]，
    挑不看视频也能看懂发生了什么的那几句（有铺垫、有笑点或反转），加起来不超过 {QUOTE_CHARS} 个字
  · cover_text：简短大字，不超过 12 个字，最有冲击力的一句；超过 6 个字时用 "/" 在语义断点处分成两行，如 "两箱牛奶/办成大事"
  cover_keys、cover_lines 由程序按行号把原话照搬上封面，你不用写字；挑主播自己说的话（〔念SC〕的行是在念观众写的字，别挑）；唱歌、跳舞的片段这两个填 []"""
    fmt_cover = '"cover_summary": "...", "cover_keys": [行号, ...], "cover_lines": [第一行, 最后一行], "cover_text": "..."'
    members = [m for m in cfg["subtitle"]["colors"] if m != "通用"]
    # 标题写法（FORMS）：每种 per_form 条，一次一起要；[title] forms 写 [] 时照原来不分写法、要 count 条
    forms = title_forms(cfg)
    want = {f: max(1, int(cfg["title"].get("per_form") or PER_FORM)) for f in forms}
    n = sum(want.values()) if forms else max(1, int(cfg["title"]["count"]))

    def ask_block(need) -> str:
        if forms:
            ks = [f for f in forms if need.get(f)]
            spec = "\n".join(f"  · {FORMS[f][0]}：{FORMS[f][1]}" for f in ks)
            head = f"""- titles：{sum(need.values())} 个候选标题，按写法分：{"、".join(f"{FORMS[f][0]} {need[f]} 个" for f in ks)}，{prefix}。
  form 填这条是哪种写法（{"／".join(FORMS[f][0] for f in ks)}），各种写法怎么写：
{spec}
  同一种写法的几条换不同的角度。起标题的要求、风格里说的长短，只用在和它对得上的那种写法上（比如"短一点"用在简短、"讲清发生了什么"用在概括），
  字数以这里每种写法说的为准（最多 80 字）。每个标题注明出处："""
            fmt_t = '"title": "...", "form": "写法", "basis": "原话|概括", "lines": [行号]'
        else:
            head = f"- titles：{need} 个候选标题，{prefix}，总长不超过 40 字（起标题的要求里另说了标题多长的照那个来，最多 80 字）。每个标题注明出处："
            fmt_t = '"title": "...", "basis": "原话|概括", "lines": [行号]'
        return f"""
请生成：
{head}
  · basis = "原话"：标题直接引用或截取了某句原话，lines 填那句话的行号
  · basis = "概括"：标题是对内容的总结、提炼，lines 填最能支撑这个说法的 1~3 个行号
{cover_ask}
- description：视频简介正文，1~2 句话介绍这段发生了什么（直播日期、直播间、标题出处由程序补在后面，不用写）
- tags：5 到 8 个标签，包含成员名、A-SOUL、虚拟偶像和内容关键词
输出格式：{{"titles": [{{{fmt_t}}}], {fmt_cover}, "description": "...", "tags": ["..."]}}"""

    llm = make_llm(cfg, "title", model)
    items: list[dict] = []
    cover = summ = desc = None   # 简短大字（cover_text）、概括封面字（cover_summary）、简介
    use_intro = "intro" in desc_parts(cfg)  # 简介里放不放 AI 写的介绍（不放照样让模型写，设置里勾上以后起的标题就有）
    picked = keyp = None   # 「原话复述」（quote_cover）、「关键原话」（key_cover）封面选中的那几句
    quote_done = key_done = False   # 原话问完了：挑好了、或者模型没给能用的行号（唱歌、跳舞填 []）、或者不需要为它再问
    quote_bad: list[str] = []  # 原话里有违禁词又没再问（这条封面默认用的不是它）
    key_bad: list[str] = []
    tags: list[str] = []
    dropped: list[dict] = []   # 含违禁词被换掉的（审核界面显示"换掉了几条"）
    rejected: list[str] = []   # 告诉模型哪些不能用
    rounds = max(1, cfg["title"].get("banned_rounds", 10))
    used = stale = 0

    def have(f: str) -> int:
        return sum(1 for it in items if it.get("form") == f)

    def missing() -> dict | int:
        """还差几条标题：分写法时 {写法: 几条}（只列还差的），不分写法时一个数。"""
        if forms:
            return {f: want[f] - have(f) for f in forms if want[f] > have(f)}
        return n - len(items)

    for rnd in range(1, rounds + 1):
        need = missing()
        k = sum(need.values()) if forms else max(need, 0)
        if k <= 0 and cover is not None and summ is not None and desc is not None and quote_done and key_done:
            break
        used = rnd
        ask = (need or {forms[0]: 1}) if forms else max(need, 1)  # 标题够了、只差封面字 / 简介时 titles 照常填一条（不会用）
        p = base + ask_block(ask)
        if rnd > 1:
            if rejected:
                p += ("\n\n上一轮写的这些内容含违禁词（括号里是含了什么），不能用。请换个说法重新写，"
                      "不要再出现括号里的词（不要只换标点、加空格，也不要用谐音字、拆字绕开）：\n"
                      + "\n".join(f"- {x}" for x in rejected[-12:]))
            if items:
                p += "\n已经定下来的标题（不要重复）：\n" + "\n".join(f"- {it['title']}" for it in items)
            redo = "、".join(x for x, bad in (("简短封面字", cover is None), ("概括封面字", summ is None),
                                              ("封面原话的行号", not quote_done), ("封面关键原话的行号", not key_done),
                                              ("简介", desc is None)) if bad)
            if k > 0:
                what = "、".join(f"{FORMS[f][0]} {m} 个" for f, m in need.items()) if forms else ""
                p += f"\n这次需要 {k} 个新标题" + (f"（{what}）" if what else "") + (f"，{redo}也要重写" if redo else "") + "（其他字段照常填）。"
            else:
                p += f"\n标题已经够了（titles 照常填一条，不会用），这次要重写的是{redo}。"
        runtime.progress("起标题" if rnd == 1 else f"起标题（第 {rnd} 轮，换掉违禁词）")
        try:
            res = llm.chat_json(SYSTEM, p, _schema(sum(ask.values()) if forms else ask), temperature=0.8)
        except Exception as e:  # noqa: BLE001 — 换说法那几轮出错时，已经起好的标题照样用
            if rnd == 1:
                raise
            log(f"  第 {rnd} 轮请求失败，用已有的：{e}")
            break
        got_n, rej_n = len(items), len(rejected)
        for it in res.get("titles", []) if isinstance(res.get("titles"), list) else []:
            if not isinstance(it, dict):
                it = {"title": it, "basis": "概括", "lines": []}
            t = _fix_title(it.get("title"), member)
            if not t or any(t == x["title"] for x in items):
                continue
            f = None
            if forms:
                # 没写写法、写的认不出：放进还缺的第一种（照格式写的模型不会走到这里）；那种写法已经够了的不要
                f = _form_key(it.get("form")) or next((x for x in forms if want[x] > have(x)), None)
                if f not in want or have(f) >= want[f]:
                    continue
            elif len(items) >= n:
                continue
            hits = rules.banned_hits(cfg, t)
            if hits:
                dropped.append({"title": t, "words": hits, "round": rnd})
                rejected.append(_rejected("标题", t, hits))
                continue
            basis = it.get("basis") if it.get("basis") in BASES else "概括"
            items.append({"title": t, "basis": basis, "quotes": clip.quotes(it.get("lines")), **({"form": f} if f else {})})
        if cover is None:
            cv = str(res.get("cover_text") or "").strip()
            hits = rules.banned_hits(cfg, cv) if cv else []
            if hits:
                rejected.append(_rejected("封面字", cv, hits))
            else:
                cover = cv
        if summ is None:  # 模型没给（老提示词、小模型漏了）就空着，不为它多问
            sv = str(res.get("cover_summary") or "").strip()
            hits = rules.banned_hits(cfg, sv) if sv else []
            if hits:
                rejected.append(_rejected("概括封面字", sv, hits))
            else:
                summ = sv
        if not quote_done:
            got = quote_cover(clip, res.get("cover_lines"), members)
            hits = rules.banned_hits(cfg, got["text"]) if got else []
            if hits and dform == "retell":  # 原话里有违禁词改不了字：这条封面默认用它时告诉模型换几行挑
                rejected.append(_rejected("封面原话（换别的几行）", got["text"], hits))
            else:
                quote_done = True
                if hits:
                    quote_bad = hits
                elif got:
                    picked = got
        if not key_done:
            got = key_cover(clip, res.get("cover_keys"), members)
            hits = rules.banned_hits(cfg, got["text"]) if got else []
            if hits and dform == "key":
                rejected.append(_rejected("封面关键原话（换别的几句）", got["text"], hits))
            else:
                key_done = True
                if hits:
                    key_bad = hits
                elif got:
                    keyp = got
        if desc is None:
            d = str(res.get("description") or "").strip()
            hits = rules.banned_hits(cfg, d) if d else []
            if hits and use_intro:
                rejected.append(_rejected("简介", d, hits))
            else:  # 简介里不放 AI 的介绍（desc_parts）时含违禁词也不为它重问，丢掉就是
                desc = "" if hits else d
        if not tags:
            tags = [t.strip("#＃ ")[:20] for t in res.get("tags", []) if isinstance(t, str) and t.strip("#＃ ")]
            tags = [t for t in tags if not rules.banned_hits(cfg, t)]
        # 这一轮既没多出标题、也没有被违禁词换掉的：模型就是给不出缺的那几种写法，连着两轮这样就不再问了（别白花 10 轮）
        stale = 0 if len(items) > got_n or len(rejected) > rej_n else stale + 1
        if stale >= 2:
            log(f"  连着两轮没给出缺的标题，不再问了（已有 {len(items)}/{n} 条）")
            break
        if dropped and rnd < rounds and (missing() or cover is None or summ is None or desc is None or not quote_done or not key_done):
            log(f"  第 {rnd} 轮有内容含违禁词，换个说法重来（已有 {len(items)}/{n} 条标题）")

    if forms:  # 按写法的顺序排：第一种的第一条是默认选上的
        order = {f: i for i, f in enumerate(forms)}
        items.sort(key=lambda it: order.get(it.get("form"), len(order)))
    out = {"titles": [it["title"] for it in items], "items": items, "cover_text": cover or "",
           "description": desc or "", "tags": tags, "banned": dropped, "rounds": used,
           "model": llm.label, "prompt": styles.title_prompt_label(cfg, st, prompt), "style": styles.label(st),
           "songs": [{"name": x["name"], "artist": x["artist"]} for x in clip.songs]}  # 审核界面出片区显示
    # 「摞原话」封面的字（cover.default_text）、是哪几行（审核页面显示）、描边用谁的颜色（cover.look_of）；没挑出来是空的
    out["cover_quote"] = picked["text"] if picked else ""
    if picked:
        out.update(cover_lines=picked["lines"], cover_who=picked["who"])
    if quote_bad:
        out["quote_banned"] = True
    if key_bad:
        out["key_banned"] = True
    # 几种写法的封面字（COVER_FORMS 的顺序），审核页面点一条换上；照搬的带行号（marks：鼠标移上去在转写里标出来）
    covers = []
    if summ:
        covers.append({"form": "summary", "text": summ})
    if keyp:
        covers.append({"form": "key", "text": keyp["text"], "lines": keyp["lines"], "who": keyp["who"],
                       "marks": clip.marks(keyp["lines"])})
    if picked:
        covers.append({"form": "retell", "text": picked["text"], "lines": picked["lines"], "who": picked["who"],
                       "marks": clip.marks(range(picked["lines"][0], picked["lines"][1] + 1))})
    if cover:
        covers.append({"form": "short", "text": cover})
    out["covers"] = covers
    if not items:
        out["need_manual"] = f"问了 {used} 轮，起的标题都含违禁词，请自己起标题"
        log(f"  {out['need_manual']}")
    elif dropped:
        log(f"  {len(dropped)} 条含违禁词的标题已换掉（{used} 轮）")
    if cover is None:
        out["cover_banned"] = True
    if summ is None:
        out["summary_banned"] = True
    src = number_source(clip, c)
    for it in items:
        it["desc"] = compose_desc(rec, it, out["description"], c["start"])
        nums = number_issues(it["title"], src, date)  # 标题里的数字原话里有没有（只提示）
        if nums:
            it["nums"] = nums
        else:
            it.pop("nums", None)
    for cv in covers:  # 模型写的封面字也核对数字（照搬的原话不用）
        if cv["form"] in ("summary", "short"):
            nums = number_issues(cv["text"], src, date)
            if nums:
                cv["nums"] = nums
    # 人自己起标题（或改得和哪条都对不上）时用的简介：出处那行留【待确认】，不写清不让投
    out["desc_manual"] = manual_desc(rec, out["description"], c["start"])

    if cfg["title"].get("check") and items:
        # 话题背景也给检查的看：简介里"接前面××的梗"说的是片段外的事，不算编造。封面字只查模型写的两种（照搬的原话不用查）
        runtime.progress("歪曲检查")
        got = check(cfg, clip.cast, clip.text + (f"\n\n{bg}" if bg else ""),
                    [(f"t{i}", "标题：" + _entry(it)) for i, it in enumerate(items, 1)]
                    + ([("cover", f"封面字：{out['cover_text']}")] if out["cover_text"] else [])
                    + ([("cover_s", f"封面字：{summ}")] if summ else [])
                    + ([("desc", f"简介：{out['description']}")] if out["description"] and use_intro else []), log=log, style=st,
                    note=clip.note, songs=clip.songs)
        for i, it in enumerate(items, 1):
            if f"t{i}" in got:
                it["check"] = got[f"t{i}"]
        for cv in covers:
            k = {"short": "cover", "summary": "cover_s"}.get(cv["form"])
            if k in got:
                cv["check"] = got[k]
        out["checks"] = {k: got[k] for k in ("cover", "desc") if k in got}
        names = ({f"t{i}": f"标题「{it['title']}」" for i, it in enumerate(items, 1)}
                 | {"cover": "简短封面字", "cover_s": "概括封面字", "desc": "简介"})
        bad = [(k, v) for k, v in got.items() if not v["ok"]]
        if bad:
            log(f"  歪曲检查：{len(bad)} 条可能有问题（只提示，审核页面里标黄的就是）：")
            for k, v in bad:
                log(f"    {names.get(k, k)}：{v.get('issue', '')}")

    c["titles"] = out
    save_json(rec.p("clips", c["id"], "titles.json"), out)
    return out


SIMILAR = 0.5  # 和最像的那条 AI 标题相似度到这么多算"改了 AI 的"，不到算自己起的


def drop_prefix(t: str) -> str:
    """去掉标题开头的【成员】。审核页面「开头换成【…】」只换前缀，出处没变：按去掉前缀后一样认是哪条 AI 标题。"""
    return re.sub(r"^\s*【[^】]*】\s*", "", t or "").strip()


def _bare(t: str) -> str:
    """比相似度前去掉【成员】前缀和标点、空格：前缀都一样，不去掉随便两条都显得像。"""
    return re.sub(r"[\W_]+", "", re.sub(r"^\s*【[^】]*】", "", t or ""))


def classify(chosen: str, ai_titles: list[str]) -> tuple[str, float]:
    """最后用的标题是直接用了 AI 的（ai）、改了 AI 的（ai_edited）还是自己起的（human），和最像那条 AI 标题的相似度。"""
    if chosen in ai_titles:
        return "ai", 1.0
    sim = max((SequenceMatcher(None, _bare(chosen), _bare(t)).ratio() for t in ai_titles), default=0.0)
    return ("ai_edited" if sim >= SIMILAR else "human"), round(sim, 3)


def _closest(text: str, cands: list[tuple[str, str]]) -> tuple[str, str, float]:
    """最后用的字和 AI 给的哪条最像：(ai / ai_edited / human, 那条的写法, 相似度)；cands = [(写法, 字)]。比的时候去掉标点、分行符。"""
    if not cands:
        return "human", "", 0.0
    best = max(cands, key=lambda x: (_bare(x[1]) == _bare(text), SequenceMatcher(None, _bare(text), _bare(x[1])).ratio()))
    sim = 1.0 if _bare(best[1]) == _bare(text) else SequenceMatcher(None, _bare(text), _bare(best[1])).ratio()
    src = "ai" if sim == 1.0 else "ai_edited" if sim >= SIMILAR else "human"
    return src, (best[0] if src != "human" else ""), round(sim, 3)


def ai_covers(titles: dict | None) -> list[dict]:
    """AI 给的几种写法的封面字 [{form, text}]；改版前起的标题只有简短大字 cover_text 和原话 cover_quote。"""
    titles = titles or {}
    if isinstance(titles.get("covers"), list):
        return [{"form": x.get("form", ""), "text": x.get("text", "")} for x in titles["covers"] if isinstance(x, dict) and x.get("text")]
    return [x for x in ({"form": "retell", "text": titles.get("cover_quote") or ""},
                        {"form": "short", "text": titles.get("cover_text") or ""}) if x["text"]]


@usage.scoped  # 调模型的用量记在这场录播（这条候选）名下
def review_check(rec: Recording, c: dict, title: str, desc: str, log=print) -> dict:
    """审核界面「检查」按钮：人改过（或自己起）的标题和简介，查违禁词和有没有歪曲事实。"""
    cfg = rec.cfg
    if not source_on(cfg):  # 简介不写标题出处：页面上还留着的那行不查
        desc = strip_source(desc)
    out = {"title_banned": rules.banned_hits(cfg, title), "desc_banned": rules.banned_hits(cfg, desc),
           "pending": PENDING in desc, "desc_empty": not desc.strip()}
    no_text = {"title": None, "desc": None, "title_numbers": [], "desc_numbers": [], "no_text": True}
    if cut.transcribed_sec(rec, c) <= 0:  # 整条还没转写（直播中切得早）：没东西可比，歪曲、数字都不查，不调模型
        return {**out, **no_text}
    clip = Clip(rec, c, log)
    if not clip.rows:  # 转写跟上了但这段一句都没有（开场、纯音乐，或者火山漏了）：一样没东西可比
        return {**out, **no_text}
    src, date = number_source(clip, c), rec.meta.get("record_info", {}).get("start_time", "")[:10]
    out["title_numbers"], out["desc_numbers"] = number_issues(title, src, date), number_issues(desc, src, date)
    bg = _background(rec, c)
    st = styles.resolve(cfg, (c.get("titles") or {}).get("style") or styles.of_rec(rec), log)  # 按起标题时用的风格查
    got = check(cfg, clip.cast, clip.text + (f"\n\n{bg}" if bg else ""), [x for x in (("title", f"标题：{title}"), ("desc", f"简介：{desc}"))
                                                   if x[1].split("：", 1)[1].strip()], log=log, style=st, note=clip.note,
                songs=clip.songs)
    out.update({k: got.get(k) for k in ("title", "desc")})
    return out


def tags_of(c: dict) -> list[str]:
    """这条片段的标签：人在审核页面改过的（c["tags"]）优先，没改过用 AI 起标题时给的。"""
    return list(c["tags"] if c.get("tags") is not None else (c.get("titles") or {}).get("tags") or [])
