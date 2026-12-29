"""允许自定义、客户端自己选择组合、
"

一份风格 = 选片偏好 + 标题语气 + 标题发挥尺度 + 热词，还可以指定选片标准 / 起标题要求用提示词库里的哪份。

- 标题：起标题要求（审核页面临时选的 > 风格指定的 > [prompts] title）+ 风格的标题语气
违禁词检查不变
不进火山的 dialog_ctx（2026-10 实测词表进
  dialog_ctx 会被硬插进没说的地方），也不进 AI 修正的词表

三个来源：内置 7 套（不能改，复制一份再改）、本机自定义、

用哪个：设置里的默认（[style] default）；处理录播时给这一场换（记在 meta.json 的 style，影响选片和转写热词）；
审核页面起标题时给这一条临时换。
"""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from .styledoc import check_name, normalize

from . import prompts, rules
from .config import resolve_path

DEFAULT = "纯良温和"
SOURCES = {"builtin": "内置", "local": "本机"}

# 内置的 7 套。选片标准、起标题要求都跟随设置（[prompts]），只在后面补这个风格自己的偏好；「纯良温和」最接近原来的默认
BUILTIN: dict[str, dict] = {
    "纯良温和": {
        "note": "温和友善、实话实说，最接近原来的默认提示词，适合日常切片。",
        "highlight": "",
        "title": """- 语气温和友善，像老观众分享可爱、温馨的瞬间：多用原话和平实的概括，少用夸张的形容词
- 不阴阳怪气，不拿成员开涮，不制造对立和争议""",
        "boundary": "",
    },
    "搞笑幽默": {
        "note": "选好笑的片段，标题玩梗、抓笑点。",
        "highlight": """- 优先选好笑的：爆笑发言、整活、玩梗、翻车、反差萌、和观众或其他成员斗嘴
- 同样好笑时选笑点更集中、不用前情也能看懂的；结尾收在笑点之后，别拖
- 纯感人、纯唱歌的片段分数往低打一些，除非本身就有笑点""",
        "title": """- 标题要好笑：抓住最好笑的那一句或那个反差，玩梗、夸张的反应、吐槽都可以
- 可以用网络流行语和「笑死」「绷不住了」这类反应词
- 不要冷笑话，不要硬凹谐音梗""",
        "boundary": """- 夸张只用在语气和反应上（笑疯了、绷不住），发生了什么照实写
- 玩梗不能拿人的外貌、身材、家人开玩笑""",
    },
    "凸显感情": {
        "note": "选真情流露的片段，标题突出情绪和来由。",
        "highlight": """- 优先选真情流露的片段：感谢观众、聊心路历程和成长、感动、成员之间的关心、纪念日和里程碑
- 把情绪的来龙去脉切完整：从引起情绪的那句话开始，到情绪落下来为止，宁可长一点也不要掐断
- 刻意煽情、只有一句客套话的不算""",
        "title": """- 标题突出情感：用原话里最打动人的那句，或者点出这段情绪的来由（为什么感动、在感谢什么）
- 语气真诚克制，可以用「破防」「泪目」，但不要煽情过度，不要卖惨""",
        "boundary": """- 情绪照实写：没哭就不写哭了，没说告别就不写告别
- 不能给正常的感慨加上没有的暗示""",
    },
    "吸睛引流": {
        "note": "选有话题度的片段，标题抓眼球；不歪曲事实，边界和违禁词照样管。",
        "highlight": """- 优先选有话题度、外人一眼能看懂的：名场面、强反差、出人意料的发言、高能操作、和其他成员的联动
- 开头几秒就要有看点；铺垫太长、要看很久才进入正题的分数低一点""",
        "title": """- 标题要让人忍不住点进来：悬念（话说一半）、反差、数字、提问、最炸的那句原话放前面
- 最关键的信息放在前 15 个字里，整体短一点；可以用感叹号和流行语""",
        "boundary": """- 吸睛不等于造谣：悬念的答案必须在视频里，问句不能暗示没发生的事
- 不用「震惊」「出事了」「官宣」「实锤」这类让人以为出了大事的词
- 标题发挥边界和违禁词照样适用，夸张只能用在语气上""",
    },
    # 梗会过时，要更新就复制一份改
    "梗点叙事": {
        "note": "认梗、切名场面，标题「情绪前缀 + 一句话讲清发生了什么」，封面主字 + 吐槽副字；带各成员常见的梗。",
        "highlight": """- 优先选粉丝熟悉的梗点和名场面：成员自嘲、玩梗、反差、突发状况和临场应对、和队友或粉丝的有趣互动、
  聊到自己的生活经历或其他成员的事、情绪起伏明显的瞬间；梗和意外状况可以适当提高分数
- 对话梗以 15～90 秒为宜：一句短梗往前补上铺垫（念到的弹幕问题、话题是怎么起的），往后补上反应（找补、笑声），
  意思完整了再收尾；唱歌、游戏这类完整的段落不受这个时长限制
- 下面是各成员常见的梗，只看本场成员的。它们只是帮你认出「这是个梗」，转写里真提到、真发生了才算，不要硬套：
  嘉然：身高（自嘲）、记性不好、嘉心糖
  贝拉：和粉丝拉扯对线、贝极星
  乃琳：做饭炸厨房、考驾照、奶淇琳
  团播：成员互怼、集体翻车与救场、互相爆料小秘密、同步整活""",
        "title": """- 标题 = 情绪 / 状态前缀 + 一句话讲清谁做了什么、发生了什么，要有叙事感，例如：
  「绷不住了！然然承认自己已经老了夹不动了！」「乃琳手滑取关嘉然多邻国好友！连胜天数中断破防了！」
- 前缀可以用「绷不住了！」「难绷！」「笑死！」「破防了！」「名场面！」这类反应，但后面一定要有具体的事，不要只写「震惊」
- 这个片段用到了梗，就用粉丝熟悉的说法点出来
- 封面字写成「主字/副字」两行：主字是最核心的事件或梗，副字是补充、吐槽或后续的反转，各 3～8 个字，
  例如「下播忘关直播间/嘉然急忙提醒」「老了夹不动了/回不去了」""",
        "boundary": """- 梗只在转写里真出现、真发生时才用，不把没提到的梗安到这段上
- 成员自己拿来自嘲的梗（身高、记性）可以照着用；她没提起时不拿外貌、身材开玩笑
- 情绪前缀只描述反应，不能让人以为出了什么事""",
    },
    "一眼看懂": {
        "note": "标题、封面都直接写清发生了什么：B 站客户端会把长标题省略掉，封面上的字常常显示得更全，所以封面字写长一点、分两三行。",
        "highlight": "",
        "title": """- 标题直接讲清这段发生了什么：谁、做了什么、结果怎样，像一句完整的话，不卖关子、不留悬念
- 最要紧的事放在前 20 个字里（B 站手机首页一般只显示标题前两行、二十来个字，后面的会被省略），后面再补原因、原话和后续
- 标题可以长：30～60 个字，用逗号把两三件事接起来，例如「乃琳牙齿竟咬不动饼干，咬得牙疼，前天又去补牙了，八颗蛀牙补牙材料轮番脱落」
- 封面字和标题互相补充，别把标题照抄一遍：封面写这段最有冲击力的原话或事实（可以用主播第一人称的原话），
  写成 2～3 行、每行 6～10 个字，用 "/" 分行，最多 30 个字，例如「连饼干都咬得我牙疼/八颗蛀牙补牙材料/轮番脱落」
- 信息量优先，少堆感叹号、语气词和流行语""",
        "boundary": """- 写得长也只写转写里有的事：原因、后续、数字都要在这段里说过，不为了讲完整补上没说的
- 封面上主播第一人称的话要是她自己说过的（意思一致就行），不编成她没说过的话""",
    },
    "详细预览": {
        "note": "标题用切片员的口吻讲前因后果、再加一句吐槽：不点进来也知道是什么内容。配封面样式「摞原话」（封面直接摞几句原话）最合适。",
        "highlight": "",
        "title": """- 标题用切片员的口吻：用第三人称讲清这段的前因后果，再加上你自己的反应或吐槽；别整句照抄原话（封面可能就摞着那几句原话）
- 开头可以是一个反应（难绷、笑麻、绷不住了、玛雅！、标记！、完辣！），后面一定要接具体发生了什么；
  也可以写成对话：「弹幕：…… 乃琳：……」，或者用引号引一句最炸的原话
- 写长一点：40～75 个字，用逗号把两三件事接起来；结尾可以接一句吐槽，再带一个表情（🤣😭😎😆🫠），整条最多两个表情
- 用粉丝熟悉的叫法（上面称呼对照里有的），不自己造昵称
- 唱歌的片段（上面写了「片段里唱了」）换成这个格式：【A-SOUL/成员名】《歌名》一句最有感觉的歌词 + 一个表情（直播翻唱），跳舞的写（直播翻跳）""",
        "boundary": """- 写得长也只写转写里有的事：前因、后续、对话都要在这段里说过，吐槽只是语气，不能变成没发生的事
- 对话体里每句话要是那个人说的：弹幕说的写成弹幕、观众 SC 写成观众，不把观众的话安到主播头上
- 表情只表达语气，不用会让人以为真出了什么事的""",
    },
}

_warned: set[str] = set()


def local_dir(cfg: dict) -> Path:
    return resolve_path(cfg.get("style", {}).get("dir") or "data/styles")


def _builtin(name: str) -> dict:
    d = BUILTIN[name]
    return {**normalize({**d, "name": name}), "source": "builtin", "key": name}


def _read(f: Path) -> dict | None:
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load(f: Path, source: str, extra: dict | None = None) -> dict | None:
    d = _read(f)
    if not isinstance(d, dict):
        return None
    try:
        st = normalize(d, name=f.stem)
    except ValueError:
        return None
    st.update(source=source, key=st["name"], **(extra or {}))
    if source == "local" and d.get("based_on"):
        st["based_on"] = d["based_on"]
    return st


def local_styles(cfg: dict) -> list[dict]:
    d = local_dir(cfg)
    if not d.exists():
        return []
    return [st for f in sorted(d.glob("*.json")) if (st := _load(f, "local"))]


def listing(cfg: dict) -> list[dict]:
    return [_builtin(n) for n in BUILTIN] + local_styles(cfg)


def find(cfg: dict, ref: str) -> dict | None:
    """找不到返回 None。"""
    ref = (ref or "").strip()
    if not ref:
        return None
    if ref in BUILTIN:
        return _builtin(ref)
    f = local_dir(cfg) / f"{ref}.json"
    if f.exists() and (st := _load(f, "local")):
        return st
    return None


def default_ref(cfg: dict) -> str:
    return cfg.get("style", {}).get("default") or DEFAULT


def current_ref(cfg: dict) -> str:
    """cfg 现在用的风格：绑定了某一场的（bind）就是那场的，否则是设置里的默认。"""
    return cfg.get("style", {}).get("active") or default_ref(cfg)


def resolve(cfg: dict, ref: str | None = None, log=print) -> dict:
    """ref 对应的风格（None / "" = cfg 现在用的）；找不到就用设置里的默认，再找不到用内置的「纯良温和」，并提示一次。"""
    ref = ref or current_ref(cfg)
    st = find(cfg, ref)
    if st:
        return st
    if ref not in _warned:
        _warned.add(ref)
        log(f"  没找到风格「{ref}」，先用{'默认的' if find(cfg, default_ref(cfg)) else '内置的'}")
    return find(cfg, default_ref(cfg)) or _builtin(DEFAULT)


def label(st: dict) -> str:
    """记进产物里的风格名。"""
    return st["key"]


# ---------- 一场录播用哪个风格 ----------

def of_rec(rec) -> str:
    """这一场用的风格：绑定了的 > meta.json 里记的（处理录播时选的）> 设置里的默认。"""
    return rec.cfg.get("style", {}).get("active") or rec.meta.get("style") or default_ref(rec.cfg)


def set_rec(rec, ref: str) -> None:
    """记下这一场用的风格（"" = 跟随默认）。"""
    from .session import save_json

    meta = rec.meta
    if ref:
        meta["style"] = ref
    else:
        meta.pop("style", None)
    save_json(rec.p("meta.json"), meta)


def bind(cfg: dict, ref: str) -> dict:
    """复制一份 cfg，标上现在用的风格：转写热词（hotwords.fixed 只拿得到 cfg）跟着这一场的风格走。"""
    out = dict(cfg)
    out["style"] = {**cfg.get("style", {}), "active": ref}
    return out


def bind_rec(rec):
    """把录播的 cfg 换成绑定了这一场风格的（处理录播、实时跟随、出片开头调一次）。"""
    rec.cfg = bind(rec.cfg, of_rec(rec))
    return rec


# ---------- 拼提示词（定位、起标题、歪曲检查、页面上的「完整提示词」都走这里） ----------

def highlight_rules(cfg: dict, st: dict, log=print) -> str:
    base = prompts.get(cfg, "highlight", st["highlight_prompt"] or None, log=log)
    out = [base]
    if st["highlight"]:
        out.append(f"这一场的选片风格「{st['name']}」：\n{st['highlight']}")
    principle = rules.text(cfg, "principle")
    if principle:
        out.append(f"选片原则（和上面冲突时以这里为准）：\n{principle}")
    return "\n".join(out)


def title_req(cfg: dict, st: dict, prompt: str | None = None, log=print) -> str:
    """起标题的要求：提示词（prompt 是审核页面临时选的，None = 风格指定的 / 设置里的）+ 风格的标题语气。"""
    if prompt is None:
        prompt = st["title_prompt"] or None
    out = prompts.get(cfg, "title", prompt, log=log)
    if st["title"]:
        out += f"\n这一批标题的风格「{st['name']}」（和上面冲突时以这里为准，但不能越过标题发挥边界）：\n{st['title']}"
    return out


def title_prompt_label(cfg: dict, st: dict, prompt: str | None = None) -> str:
    return prompts.label(cfg, "title", prompt if prompt is not None else (st["title_prompt"] or None))


def boundary(cfg: dict, st: dict) -> str:
    out = prompts.boundary(cfg)
    if st["boundary"]:
        out += f"\n这个风格「{st['name']}」另外要注意（只能比上面更严，不能放宽）：\n{st['boundary']}"
    return out


def hotwords(cfg: dict, st: dict | None = None) -> list[str]:
    """风格自己的热词。"""
    return list((st or resolve(cfg, log=lambda s: None))["hotwords"])


def full(cfg: dict, st: dict) -> dict:
    """页面上「模型实际看到的」各部分完整提示词。"""
    from . import hotwords as hw

    quiet = lambda s: None  # noqa: E731 — 页面预览不刷提示
    return {"highlight": highlight_rules(cfg, st, quiet), "title": title_req(cfg, st, log=quiet),
            "boundary": boundary(cfg, st), "hotwords_team": hw.fixed(cfg, style=False), "hotwords_style": st["hotwords"],
            "highlight_base": prompts.label(cfg, "highlight", st["highlight_prompt"] or None),
            "title_base": title_prompt_label(cfg, st)}


# ---------- 本机自定义的增删改 ----------

def _strip(st: dict) -> dict:
    return {k: st[k] for k in ("name", "note", "highlight_prompt", "highlight", "title_prompt", "title", "boundary", "hotwords")}


def _write(f: Path, data: dict) -> None:
    from .session import save_json

    f.parent.mkdir(parents=True, exist_ok=True)
    save_json(f, data)


def save_local(cfg: dict, data: dict, old: str = "") -> dict:
    """保存一份本机风格（old = 改名前的名字）。内置的名字不能用；改名时同名的已有就不让。"""
    st = normalize(data)
    name = st["name"]
    if name in BUILTIN:
        raise ValueError(f"「{name}」是内置风格的名字，换一个")
    d = local_dir(cfg)
    f = d / f"{name}.json"
    if old and old != name and f.exists():
        raise ValueError(f"本机已经有叫「{name}」的风格了")
    prev = _read(d / f"{old or name}.json") or {}
    keep = {k: prev[k] for k in ("based_on", "created_at") if k in prev}
    _write(f, {**st, **keep, "created_at": keep.get("created_at", time.time()), "updated_at": time.time()})
    if old and old != name:
        (d / f"{check_name(old)}.json").unlink(missing_ok=True)
    return find(cfg, name)


def delete_local(cfg: dict, name: str) -> None:
    f = local_dir(cfg) / f"{check_name(name)}.json"
    if not f.exists():
        raise ValueError(f"本机没有叫「{name}」的风格")
    f.unlink()


def copy_to_local(cfg: dict, ref: str, name: str) -> dict:
    src = find(cfg, ref)
    if not src:
        raise ValueError(f"没有风格「{ref}」")
    name = check_name(name)
    if name in BUILTIN or (local_dir(cfg) / f"{name}.json").exists():
        raise ValueError(f"已经有叫「{name}」的风格了，换个名字")
    d = {**_strip(src), "name": name}
    _write(local_dir(cfg) / f"{name}.json", {**d, "based_on": label(src), "created_at": time.time(), "updated_at": time.time()})
    return find(cfg, name)


def public(st: dict) -> dict:
    """给网页的一份。"""
    return copy.deepcopy(st)
