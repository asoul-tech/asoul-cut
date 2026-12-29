"""自己定的文本规则：选片原则、违禁词、标题样本、热词、标题发挥边界、成员常识，都是纯文本文件。

放在 assets/<种类>.txt（标题样本、违禁词、成员常识的位置在配置里能改，见 _local_file）。
每行一条，空行和 # 开头的行不算（选片原则、发挥边界是整段文字，原样用）。文件没有就用代码里内置的。
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from .config import resolve_path

KINDS = {
    "principle": "选片原则",          # 加进 AI 定位的提示词
    "banned_words": "违禁词",
    "title_samples": "标题样本",      # 高播放量切片标题，给模型参考风格
    "hotwords": "热词",               # 加进云端转写的固定热词
    "title_boundary": "标题发挥边界",  # 起标题和歪曲检查都按它
    "lore": "成员常识",               # 成员和圈内背景，选片、话题、起标题、歪曲检查当背景知识（lore.py）
}

LOCAL_BANNED = "data/banned_words.txt"


def _local_file(cfg: dict, kind: str) -> Path:
    if kind == "title_samples":
        return resolve_path(cfg["title"]["samples_file"])
    if kind == "banned_words":
        return resolve_path(cfg["title"].get("banned_file") or LOCAL_BANNED)
    if kind == "lore":
        from .lore import local_file
        return local_file(cfg)
    return resolve_path(f"assets/{kind}.txt")


def _read(p: Path | None) -> str:
    if p is None or not p.exists():
        return ""
    return p.read_text(encoding="utf-8")


def text(cfg: dict, kind: str) -> str:
    """整段文字（选片原则、发挥边界）。"""
    return _read(_local_file(cfg, kind)).strip()


def lines(cfg: dict, kind: str) -> list[str]:
    """逐行的规则（标题样本、热词、成员常识、违禁词）：去掉空行、# 开头的，去重。"""
    src = _read(_local_file(cfg, kind))
    return list(dict.fromkeys(x.strip() for x in src.splitlines() if x.strip() and not x.strip().startswith("#")))


_SKIP = re.compile(r"[\s​-‏⁠﻿]")
def norm(text: str) -> str:
    """违禁词和待查文本都这样规范化：全角半角统一（NFKC）、英文不分大小写、去掉空白。"""
    return _SKIP.sub("", unicodedata.normalize("NFKC", text).casefold())


def banned_hits(cfg: dict, s: str, words: list[str] | None = None) -> list[str]:
    """s 里命中的违禁词（不分大小写、全半角，忽略夹在中间的空格和标点）。"""
    words = lines(cfg, "banned_words") if words is None else words
    ns = norm(s)
    return [w for w in words if norm(w) and norm(w) in ns]


def banned_checker(cfg: dict):
    """查一大堆短文本（弹幕版的弹幕）用：词表只读一次，同样的文本只查一次。
    返回 f(文本) -> 有没有命中。"""
    words = [w for w in (norm(x) for x in lines(cfg, "banned_words")) if w]
    seen: dict[str, bool] = {}

    def hit(s: str) -> bool:
        if s not in seen:
            ns = norm(s)
            seen[s] = any(w in ns for w in words)
        return seen[s]

    return hit
