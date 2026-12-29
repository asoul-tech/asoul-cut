"""只有"要求 / 标准"这部分能换：数据（转写、弹幕）和输出格式由代码拼，换了提示词也不会把 JSON 格式弄坏。
[prompts] 里每个环节填：
  ""                 用内置的

  "路径.txt"         本机文件
"""

from __future__ import annotations


from . import rules
from .config import resolve_path

STAGES = {
    "highlight": "选片标准",
    "title": "起标题要求",
    "check": "歪曲检查",
    "correct": "AI 修正",
    "topics": "话题分段",
}

DEFAULTS = {
    "highlight": """好切片的标准：
- 内容完整：有头有尾，没看直播的观众也能看懂；开头从话题/梗的起点开始，结尾在笑点或结论之后收住
- 有看点：搞笑发言、和观众互动、整活、唱歌、真情流露、反差萌、名场面、高能游戏操作
- 弹幕热度高通常说明有看点，但"晚安""晚上好""来了"这类打招呼刷屏不算
- 时长 20 秒到 5 分钟，宁短勿拖；平淡的闲聊、念 SC 流水账、等待/调试设备不要选
- 宁缺毋滥：大部分 8 分钟的片段里只有 0-1 个真正值得切的内容
- score 打分要拉开差距：10 = 能爆的名场面，7 = 不错的切片，4 = 一般，平庸内容不要输出""",

    "title": """- 几个标题风格各不相同：引用原话、概括反差、提问悬念、夸张修辞都可以
- 抓住最有梗的一句话或反差点，让没看直播的人想点进来
- 可以用"！""？"和网络用语""",

    "check": """逐条对照转写，按上面的发挥边界判断有没有歪曲事实。夸张、玩梗、悬念本身不算问题，只在这些情况标出来：
- 写了转写里没有的事、没说过的话
- 把玩笑、假设、反话写成了真事
- 说话人张冠李戴（转写里看不出是谁说的，标题却写成某位成员说的）
- 问句暗示了不存在的事
- 截出来的话和原意不同
转写有错别字和同音字，按意思理解，不要因为字面对不上就判有问题。""",

    "correct": """你在校对直播语音识别的转写，只做两件事：
1. 改错字：同音、近音识别错的字词，按上下文改成真正说的词。成员名、圈内词参考下面的词表，但只有读音相近、上下文说得通时才改成词表里的词
2. 补漏字：明显被吞掉的个别字（如"我们去吃饭了"识别成"我们去饭了"）；整句漏掉的不要编
必须保留口语原样，不要润色：
- 不删字：重复的词（"对对对""我我我觉得"）、说一半改口换词（"我想去——不是，我们去"）、多出来的字都保留
- 没说完就接下一句的半句话保留，不要补成完整的句子
- 语气词、口头禅保留（嗯、啊、就是、然后）
- 不改语序，不合并、不拆分句子；的/地/得、他/她/它、标点不用改
- 改字只换成读音相同或相近的字；读音差得远的，哪怕你觉得意思更通顺也不要改
拿不准就不改。""",

    "topics": """把直播按"在聊什么"分成一个个话题：
- 话题 = 在聊的同一件事或同一个环节（聊某件趣事、玩某个游戏、唱歌、念 SC 和观众互动、开场、下播前聊天……）
- 一个话题一般几分钟到十几分钟；中途念一两条 SC、回应几句弹幕又回到原来的事，不算换话题
- 换话题的标志：主播说"接下来…""说回…"、开始新游戏或新歌、聊起不相关的事
- title 15 字以内，说清在聊什么；summary 一两句，只写转写里有的内容，转写太少或看不懂时写"内容不清楚"，不要编
- refs（回扣）：这个话题又提起前面某个已结束话题里的梗、问题、事（前面说的事有了下文、又玩前面的梗），
  记下回扣的是哪个话题、在哪一行、回扣了什么；只是同一类话题（都在聊吃的）不算回扣""",
}

# 标题发挥边界：assets/title_boundary.txt 有就用它，没有就用这份。起标题和歪曲检查都用
BOUNDARY = """标题可以适度发挥，但不能歪曲事实。
可以：
- 夸张的修辞和语气（"笑疯了""破防了""名场面"）
- 截取原话里最有梗的半句放大
- 用问句、悬念吊胃口，只要答案就在视频里
- 网络用语、玩梗、强调反差
不可以：
- 编造视频里没发生的事、没说过的话
- 把玩笑、假设、反话、调侃当成真事写
- 把观众、弹幕、其他成员说的话安到这位成员头上；转写里看不出是谁说的，就不要写成某个人说的
- 用问句暗示不存在的事
- 断章取义：截出来的半句和原意相反或差很多
- 编数字、编时间、编前因后果"""

_warned: set[str] = set()


def _is_file(name: str) -> bool:
    return name.endswith(".txt") or "/" in name or "\\" in name


def get(cfg: dict, stage: str, name: str | None = None, log=print) -> str:
    """stage 环节现在用的提示词。name 给定时临时换（审核界面的下拉框）；找不到就用内置的，并提示一次。"""
    name = cfg.get("prompts", {}).get(stage, "") if name is None else name
    if not name:
        return DEFAULTS[stage]
    f = resolve_path(name if _is_file(name) else f"data/prompts/{stage}/{name}.txt")
    if f.exists():
        return f.read_text(encoding="utf-8").strip() or DEFAULTS[stage]
    if f"{stage}/{name}" not in _warned:
        _warned.add(f"{stage}/{name}")
        log(f"  没找到{STAGES[stage]}提示词「{name}」（{f}），先用内置的")
    return DEFAULTS[stage]


def label(cfg: dict, stage: str, name: str | None = None) -> str:
    """记进产物里：这次用的是哪份提示词。"""
    name = cfg.get("prompts", {}).get(stage, "") if name is None else name
    return name or "内置"


def boundary(cfg: dict) -> str:
    return rules.text(cfg, "title_boundary") or BOUNDARY


def listing(cfg: dict) -> dict:
    """各环节现在用的提示词（命令行 asoul-cut prompts、审核界面下拉框）。"""
    return {s: {"label": STAGES[s], "current": cfg.get("prompts", {}).get(s, "")} for s in STAGES}
