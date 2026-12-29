"""审核页面里点「通过」「驳回」（可选一个驳回原因）就记进候选（status、reject_reason、reviewed_at），

- 通过 = 1；驳回且原因是「不精彩」或没写原因 = 0
- 别的驳回原因（看不懂、开头晚、结尾早、重复、不能发、其他）不算 0：片段本身可能是好的，只是边界、重复、能不能发的问题
- 没审过（待定）不算 0：没看过不等于不好；落选的也一样
"""

from __future__ import annotations

import time


# 驳回原因：代码 → 页面上的字（顺序就是页面上的顺序）
REASONS = {
    "dull": "不精彩",
    "context": "看不懂（缺前因后果）",
    "late": "开头晚了",
    "early": "结尾早了",
    "dup": "重复（前面有 / 别人切了）",
    "nogo": "不能发",
    "other": "其他",
}
NEGATIVE = {"", "dull"}  # 驳回时这些原因算「不好」（标签 0）


def label(c: dict) -> int | None:
    """训练 / 评测用的标签：1 好、0 不好、None 不算（见模块说明）。"""
    st = c.get("status")
    if st == "approved":
        return 1
    if st == "rejected" and (c.get("reject_reason") or "") in NEGATIVE:
        return 0
    return None


def check_reason(reason: str) -> str:
    """接口传来的驳回原因：空 = 不写；不认识的报错。"""
    reason = (reason or "").strip()
    if reason and reason not in REASONS:
        raise ValueError(f"驳回原因只能是 {' / '.join(REASONS)}：{reason}")
    return reason


def on_status(c: dict, old_status: str | None) -> None:
    """候选的状态改了（原地改）：通过 / 驳回记审核时间，改回待定去掉；不是驳回就去掉驳回原因。"""
    st = c.get("status")
    if st != "rejected":
        c.pop("reject_reason", None)
    if st in ("approved", "rejected"):
        if st != old_status or "reviewed_at" not in c:
            c["reviewed_at"] = round(time.time(), 3)
    else:
        c.pop("reviewed_at", None)


