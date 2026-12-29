"""给模型看的「谁在说话」：声纹 / 人工标出的成员写名字；没认出的写代号（甲、乙、丙……，按转写服务给的说话人编号，
同一次识别里同一个编号是同一个人），再在提示词里交代本场成员和称呼对照，别让模型把没标名字的话默认成直播间主播说的。

结果乃琳唱的歌写成贝拉唱、贝拉送外卖写成乃琳送，歪曲检查也跟着判反。
"""

from __future__ import annotations

CODES = "甲乙丙丁戊己庚辛壬癸"

# 直播间名 → 成员名（标题前缀、提示词里用）。
# （心宜不是心仪 房间 30849777，思诺snow 房间 30858592）
SHORT_NAMES = {"乃琳Queen": "乃琳", "贝拉kira": "贝拉", "嘉然今天吃什么": "嘉然",
               "心宜不是心仪": "心宜", "思诺snow": "思诺"}
NICKS = {v: k for k, v in SHORT_NAMES.items()}  # 成员名 → B 站昵称（直播间名就是昵称）

# 双人（CP）标题前缀 → 哪两个人。审核页面「开头换成」的 CP_PREFIX 是同一份名单；
CP_PREFIX = {"乃贝": ("乃琳", "贝拉"), "嘉贝": ("嘉然", "贝拉"), "琳嘉": ("乃琳", "嘉然")}

# （和 vtbs.moe 存档的一样）；
# 再拿名片（x/web-interface/card）核对过昵称的
UIDS = {"嘉然": 672328094, "乃琳": 672342685, "贝拉": 672353429, "心宜": 3537115310721181, "思诺": 3537115310721781}

# 称呼对照：转写里靠这些判断是谁在说、在叫谁（只写常用、不容易认错的）。
# data/work 8 场转写里 5 处、写对的 0 处）；宜宝 / 诺宝 按 3 个直播间弹幕里出现的次数挑的（836 / 438 次，
# 「诺诺」多半是刷屏的「尤诺诺」，没收）
NICKNAMES = {
    "嘉然": ["然然", "小然", "然比"],
    "贝拉": ["拉拉", "贝贝", "拉姐"],
    "乃琳": ["乃宝", "奶宝", "琳宝", "奶淇琳", "乃老师"],
}


def short_name(rec) -> str:
    """这场是谁的直播间（成员名；不认识的直播间原样返回）。"""
    name = rec.meta.get("record_info", {}).get("name", "")
    return SHORT_NAMES.get(name, name)


class Labeler:
    """一份提示词里给每句标说话人：认出成员的写「成员：」，没认出的写代号「甲：」。
    同一个说话人编号（spk，「块起点秒:编号」）在同一份提示词里一直是同一个代号，按第一次出现的顺序编。"""

    def __init__(self):
        self.codes: dict[str, str] = {}

    def __call__(self, seg: dict) -> str:
        m = seg.get("member")
        if m and m != "待定":
            return f"{m}："
        spk = seg.get("spk")
        if not spk:
            return ""
        if spk not in self.codes:
            n = len(self.codes)
            self.codes[spk] = CODES[n] if n < len(CODES) else f"人{n + 1}"
        return f"{self.codes[spk]}："

    @property
    def coded(self) -> bool:
        """有没有句子用了代号（用了才需要在提示词里解释代号）。"""
        return bool(self.codes)


def cast(host: str, lineup: list[str] | None) -> str:
    """提示词开头的「本场成员」：人工标了本场成员（审核页面顶栏）就写成员；没标就只说直播间主播是谁。"""
    lineup = [m for m in (lineup or []) if m]
    if len(lineup) > 1:
        return f"本场成员：{'、'.join(lineup)}（团播；直播间是{host}的）"
    if lineup:
        return f"本场成员：{lineup[0]}"
    return f"直播间主播：{host}（本场成员没标，3D 场、团播时会有别的成员）"


def note(host: str, lineup: list[str] | None, coded: bool) -> str:
    """转写前面的说话人说明。coded：转写里用了代号。都认出来了（或者根本没有说话人信息）时只提醒别默认是主播。"""
    who = [m for m in (lineup or []) if m] or list(NICKNAMES)
    names = "；".join(f"{'、'.join(NICKNAMES[m])} = {m}" for m in who if m in NICKNAMES)
    head = ("没认出是哪位成员的句子写的是代号（甲、乙、丙……）：同一个代号在相邻几分钟里是同一个人"
            "（转写服务每隔几分钟重新编号，隔开了同一个人可能换了代号）。代号不是名字，" if coded else
            "没写说话人的句子不知道是谁说的，")
    sing = ("唱歌的段落转写里只有歌词，看不出是谁唱的：没有别的依据（唱之前报了是谁唱、唱完被叫名字夸）就不写是谁唱的，"
            "写「演唱《歌名》」就行。" if coded else "")
    return (head + f"要靠称呼和上下文判断是谁（{names}；被叫到名字的往往是听的那个人）。"
            f"判断不了就不要写具体是谁，不要默认是直播间主播{host}说的、唱的。{sing}")
