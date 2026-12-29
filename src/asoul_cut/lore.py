"""- 本地：[lore] file（默认 assets/lore.txt，随仓库和发布包带的那份；只给自己用的也写这里）。
每行一条，空行和 # 开头的不算；行首的「- 」「· 」去掉（整理时顺手写成列表也认）。

进哪些提示词：选片（highlight.Finder.ask 每个窗口）、话题时间线（topics）、起标题和歪曲检查（title）。
**不进 AI 修正、不进转写热词**：词表进上下文会被硬插进没说这个词的地方，
要转写认得出某个名字，另外写进热词。没有常识（或 [lore] enabled = false）时各处提示词和原来一字不差。

现在是每次都全量带上：常识多了会挤占上下文、每次调模型都多花钱，超过 [lore] warn_chars 个字时提示一次。
以后按相关度只挑可能用得上的几条（关键词 + 拼音 + 语义向量），计划见 docs/成员常识方案.md。
"""

from __future__ import annotations

from pathlib import Path

from . import rules
from .config import resolve_path

DEFAULT_FILE = "assets/lore.txt"
HEAD = ("圈内常识（整理好的成员和圈内背景，帮你看懂转写和弹幕里说的人和事。这里写了不代表这段直播说到了："
        "转写里没说的事不要写进摘要、标题、简介）：")
_BULLET = ("- ", "-", "· ", "·", "• ", "•", "* ")
_warned: set[int] = set()  # 已经提示过太长的字数（同一份常识一个进程只提示一次）


def local_file(cfg: dict) -> Path:
    return resolve_path(cfg.get("lore", {}).get("file") or DEFAULT_FILE)


def _clean(line: str) -> str:
    x = line.strip()
    for b in _BULLET:
        if x.startswith(b):
            return x[len(b):].strip()
    return x


def entries(cfg: dict) -> list[str]:
    """现在生效的成员常识；关了是空的。"""
    if not cfg.get("lore", {}).get("enabled", True):
        return []
    out = [_clean(x) for x in rules.lines(cfg, "lore")]
    return list(dict.fromkeys(x for x in out if x))


def chars(items: list[str]) -> int:
    return sum(len(x) for x in items)


def block(cfg: dict, end: str = "\n\n") -> str:
    """提示词里的「圈内常识」一段，后面接 end；没有常识时是空串（调用处直接拼，提示词和原来一样）。"""
    items = entries(cfg)
    if not items:
        return ""
    n, limit = chars(items), int(cfg.get("lore", {}).get("warn_chars", 2000) or 0)
    if limit and n > limit and n not in _warned:
        _warned.add(n)
        print(f"提醒：成员常识有 {len(items)} 条、{n} 个字（超过 [lore] warn_chars {limit}），每次调模型都全部带上，"
              f"会挤占上下文、多花钱；只留最用得上的几条")
    return HEAD + "\n" + "\n".join(f"- {x}" for x in items) + end


def sources(cfg: dict) -> list[dict]:
    """命令行 asoul-cut lore 用：文件在哪、读到几条。"""
    f = local_file(cfg)
    text = f.read_text(encoding="utf-8") if f.exists() else ""
    items = [_clean(x) for x in text.splitlines() if x.strip() and not x.strip().startswith("#")]
    return [{"label": "成员常识", "path": str(f), "exists": f.exists(), "items": [x for x in items if x]}]


def show(cfg: dict) -> None:
    for s in sources(cfg):
        state = f"{len(s['items'])} 条" if s.get("exists") else "文件还没有"
        print(f"【{s['label']}】{s['path']}（{state}）")
        for x in s["items"]:
            print(f"  - {x}")
    items = entries(cfg)
    if not cfg.get("lore", {}).get("enabled", True):
        print("\n[lore] enabled = false：现在不带给模型")
        return
    limit = int(cfg.get("lore", {}).get("warn_chars", 2000) or 0)
    over = f"，超过 warn_chars {limit}，太多了" if limit and chars(items) > limit else ""
    print(f"\n去重后 {len(items)} 条、{chars(items)} 个字{over}；选片（每个窗口）、话题时间线、起标题、歪曲检查都全部带上，"
          f"AI 修正和转写热词不带")
