"""转写热词：固定热词（成员名、昵称、圈内词）+ 弹幕动态热词（这段时间附近观众刷得多的词）。

弹幕里常有画面里正在说的专有名词（如 10-04 团播里观众刷「运镜驼」「翻跳」，识别把「驼」听成「坨」「托」），
把它们作为热词送给识别服务。中文弹幕没有分词，这里直接数 2~6 字的片段：

- 每条弹幕只算一次、同一个人刷同一条只算一次；表情（[xxx]）、纯标点、过长的复制粘贴不算
- 去掉语气词、笑声、「伟大」「好好好」这类反应词（反应不会出现在主播的话里，送进去只会误导识别）
- 去掉以虚词开头 / 结尾的片段（「的驼」「驼了」），短片段几乎都出现在某个更长片段里时只留长的
- 至少 min_count 个不同的人刷过；和固定热词合起来不超过 max_total 个（热词太多会把普通词误认成热词）
"""

from __future__ import annotations

import re
from collections import Counter

from .danmaku import REACTIONS

_EMOTE = re.compile(r"\[[^\]]{1,30}\]")
_HAN = re.compile(r"[一-鿿]+")
_LATIN = re.compile(r"[a-z][a-z0-9\-]{2,}")
# 片段首尾不能是这些字（虚词、代词、语气词）
_EDGE = set("的了吗呢吧啊呀哦噢嗯哈捏啦嘛呗哇是我你他她它们这那就都也在有不和与还很太好真么个几一被把给让跟")
# 片段中间也不能有这些字（「然的记忆」「可靠的拉姐」是句子不是词）
_INNER = set("的了")
# 本身就是反应 / 口头禅的词，不当热词
_STOP = {
    "伟大", "好好", "好好好", "辛苦了", "可爱", "可爱捏", "厉害", "好强", "神了", "真好", "还真是", "原来如此",
    "什么", "怎么", "为什么", "为啥", "没有", "知道", "不是", "就是", "可以", "现在", "今天", "已经", "还是",
    "感谢", "谢谢", "辛苦", "确实", "喜欢", "特别", "原来", "通过", "早说", "晚上好", "晚安", "来了", "爆了", "难绷", "笑死", "没绷住", "绷不住", "好听", "好看", "超好看",
    "哈哈", "哈哈哈", "呜呜", "啊啊", "草草", "牛的", "帅帅", "帅帅帅", "这么", "那么", "这个", "那个", "所以",
}


def fixed(cfg: dict, style: bool = True) -> list[str]:
    """风格的热词只走这里进转写服务的热词表，不进 dialog_ctx（见 styles.py）。"""
    from . import styles
    from .rules import lines

    words = cfg["asr"].get("hotwords", []) + lines(cfg, "hotwords")
    if style:
        words += styles.hotwords(cfg)  # 风格的再接在后面，不替换
    return list(dict.fromkeys(words))


def _messages(events: list[dict], t0: float, t1: float, max_len: int) -> list[str]:
    """时间窗里的弹幕正文：每人每种内容只留一条，去掉表情，过长的（复制粘贴的小作文）不要。"""
    seen = set()
    out = []
    for e in events:
        if e.get("k") not in ("dm", "sc") or not (t0 <= e["t"] < t1):
            continue
        x = _EMOTE.sub(" ", e.get("x") or "").strip().lower()
        if not x or len(x) > max_len:
            continue
        key = (e.get("u"), x)
        if key in seen:
            continue
        seen.add(key)
        out.append(x)
    return out


# 统计前先从弹幕里挖掉的反应词（「运镜驼伟大」→「运镜驼」，「可爱捏」→「捏」）：长的先挖
_STRIP = re.compile("|".join(sorted((re.escape(w) for w in _STOP if len(w) >= 2), key=len, reverse=True))
                    + r"|哈{2,}|h{3,}|w{3,}|2333*|笑死|xswl|awsl|可爱", re.I)


def _grams(msg: str, n_min: int = 2, n_max: int = 6) -> set[str]:
    out = set()
    for run in _HAN.findall(_STRIP.sub(" ", msg)):
        for n in range(n_min, min(n_max, len(run)) + 1):
            for i in range(len(run) - n + 1):
                g = run[i : i + n]
                if g[0] in _EDGE or g[-1] in _EDGE or _INNER & set(g) or len(set(g)) == 1:
                    continue
                out.add(g)
    out.update(_LATIN.findall(msg))
    return out


def _is_reaction(g: str) -> bool:
    return g in _STOP or any(rx.search(g) for rx in REACTIONS.values())


def from_danmaku(events: list[dict], t0: float, t1: float, delay: float = 6.0, k: int = 30,
                 min_count: int = 3, exclude: list[str] | tuple[str, ...] = (), max_len: int = 30) -> list[str]:
    """[t0, t1) 这段音频对应的弹幕热词，最多 k 个，按刷的人数从多到少。弹幕比画面滞后 delay 秒，窗口往后挪。"""
    msgs = _messages(events, t0 + delay * 0.5, t1 + delay * 2, max_len)
    cnt: Counter[str] = Counter()
    for m in msgs:
        cnt.update(_grams(m))
    cand = {g: c for g, c in cnt.items() if c >= min_count}
    # 短片段大多出现在某个长片段里（「江地」⊂「枝江地狱」）：
    # 长片段的次数达到短片段的 70% 就只留长的；反过来长片段只是偶尔出现时留短的
    keep = {}
    for g, c in cand.items():
        longer = [h for h, ch in cand.items() if len(h) > len(g) and g in h and ch >= 0.7 * c]
        if not longer:
            keep[g] = c
    keep = {g: c for g, c in keep.items() if not _is_reaction(g)}
    ex = set(exclude)
    ranked = sorted(keep.items(), key=lambda x: (-x[1], -len(x[0])))
    return [g for g, _ in ranked if g not in ex and not any(g in e for e in ex)][:k]


def for_window(cfg: dict, events: list[dict] | None, t0: float, t1: float) -> list[str]:
    """一段音频要送的全部热词：固定热词在前，弹幕热词补到 hotword_max 个为止。"""
    a = cfg["asr"]
    base = fixed(cfg)
    if not events or not a.get("danmaku_hotwords", True):
        return base
    room = max(0, min(a.get("danmaku_hotword_k", 30), a.get("hotword_max", 100) - len(base)))
    dyn = from_danmaku(events, t0, t1, delay=cfg["danmaku"]["delay_sec"], k=room, exclude=base)
    return base + dyn
