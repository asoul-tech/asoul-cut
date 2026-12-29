"""name              名字（当文件名用，1~40 个字，不能有 \\ / : * ? " < > |）
  note              一句说明：适合什么内容、什么场合
  highlight_prompt  选片标准用提示词库里的哪份（"" = 跟随设置里的 [prompts] highlight）

  title_prompt      起标题要求用提示词库里的哪份（"" = 跟随设置里的 [prompts] title）
  title             标题语气：接在起标题要求后面

封面怎么排不归风格管，是每条候选的封面样式（asoul_cut/cover.py 的 LAYOUTS）；
那天一度加过的 cover 字段（"quote" = 摞原话）没上线就去掉了，老文件里有也当不认识的字段丢掉
"""

from __future__ import annotations

import re

NAME = re.compile(r'^[^\\/:*?"<>|\x00-\x1f]{1,40}$')
TEXTS = ("note", "highlight_prompt", "highlight", "title_prompt", "title", "boundary")
FIELDS = ("name",) + TEXTS + ("hotwords",)
MAX_TEXT = 4000      # 每一部分最多这么多字（提示词太长会挤掉转写）
MAX_NOTE = 200
MAX_HOTWORDS = 200
MAX_HOTWORD = 20


def check_name(name: str) -> str:
    name = str(name or "")
    if not NAME.match(name) or name.strip() != name:
        raise ValueError('风格的名字 1~40 个字，不能有 \\ / : * ? " < > | 和首尾空格')
    return name


def split_hotwords(v) -> list[str]:
    """热词可以是列表，也可以是一段文字（每行一个，或用逗号、顿号、空格隔开）。"""
    if isinstance(v, str):
        v = re.split(r"[\n,，、;；\s]+", v)
    out = []
    for w in v or []:
        w = str(w).strip()
        if w and not w.startswith("#"):
            out.append(w)
    return list(dict.fromkeys(out))


def normalize(d: dict, name: str | None = None) -> dict:
    """校验并整理成标准格式（只留认识的字段）；不合格抛 ValueError（说明哪里不对）。"""
    if not isinstance(d, dict):
        raise ValueError("风格要是一个 JSON 对象")
    out = {"name": check_name(name if name is not None else d.get("name"))}
    for k in TEXTS:
        v = d.get(k) or ""
        if not isinstance(v, str):
            raise ValueError(f"{k} 要是文字")
        v = v.strip()
        limit = MAX_NOTE if k == "note" else 40 if k.endswith("_prompt") else MAX_TEXT
        if len(v) > limit:
            raise ValueError(f"{k} 太长了（最多 {limit} 个字）")
        out[k] = v
    words = split_hotwords(d.get("hotwords"))
    if len(words) > MAX_HOTWORDS:
        raise ValueError(f"热词最多 {MAX_HOTWORDS} 个")
    long = [w for w in words if len(w) > MAX_HOTWORD]
    if long:
        raise ValueError(f"热词每个最多 {MAX_HOTWORD} 个字：{long[0]}")
    out["hotwords"] = words
    return out
