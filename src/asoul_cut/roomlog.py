"""（裁剪试验自动生成：只留本地用得到的部分）"""
from __future__ import annotations
import threading
import time
from pathlib import Path
from . import media
from .session import load_json, save_json


FILE = "room_changes.json"


_lock = threading.Lock()


def _work(x) -> Path:
    return Path(x.work if hasattr(x, "work") else x)


def changes(rec_or_work) -> list[dict]:
    """这个录播记下的改标题，按时间排好；没有文件 / 读坏了是空的。"""
    p = _work(rec_or_work) / FILE
    try:
        out = load_json(p).get("changes") or []
    except (OSError, ValueError, AttributeError):
        return []
    return sorted((c for c in out if isinstance(c, dict) and c.get("title")), key=lambda c: float(c.get("t") or 0))


def _base(rec) -> dict:
    try:
        return dict(rec.meta.get("record_info") or {})
    except (OSError, ValueError, KeyError):
        return {}


def _apply(info: dict, ch: dict) -> dict:
    out = dict(info)
    out["title"] = ch["title"]
    if ch.get("parent"):
        out["areanameparent"] = ch["parent"]
    if ch.get("child"):
        out["areanamechild"] = ch["child"]
    return out


def info_at(rec, t: float | None = None) -> dict:
    """录播第 t 秒时的直播间信息（RecordInfo 那几项：name、title、areanameparent、areanamechild、roomid、start_time…）。
    t 是 None 或者没改过标题：就是开录时的。"""
    info = _base(rec)
    if t is None:
        return info
    for ch in changes(rec):
        if float(ch["t"]) <= t:
            info = _apply(info, ch)
    return info


def title_at(rec, t: float | None = None) -> str:
    return info_at(rec, t).get("title", "")


def titles(rec) -> list[str]:
    """这个录播用过的所有标题（开录时的在前，不重复）。"""
    out = [_base(rec).get("title", "")] + [c["title"] for c in changes(rec)]
    return list(dict.fromkeys(x for x in out if x))


def inside(rec, s: float, e: float) -> list[dict]:
    """[s, e) 中间改的标题（不算正好在 s 之前生效的那次）。"""
    return [c for c in changes(rec) if s < float(c["t"]) < e]


def _area(ch: dict) -> str:
    return ch.get("child") or ch.get("parent") or ""


def header_text(rec, span: tuple[float, float] | None = None, default: str = "未知") -> str:
    """提示词开头的「直播标题：…　分区：…」。span = (起, 止)：这段开始时的标题和分区，这段中间又改了的接着写；
    None = 整场：开录时的，后面改过的都写上。没改过标题时和原来一字不差。"""
    s, e = span if span else (None, None)
    info = info_at(rec, s)
    text = f"直播标题：{info.get('title', default)}　分区：{info.get('areanamechild', default)}"
    later = inside(rec, s, e) if span else changes(rec)
    if later:
        text += "（" + "；".join(f"[{media.fmt_ts(float(c['t']))}] 起改成「{c['title']}」" + (f"，分区 {_area(c)}" if _area(c) else "")
                               for c in later) + "，没断流，还是同一场直播）"
    return text


def title_text(rec, s: float, e: float) -> str:
    """起标题时给模型看的直播标题：片段开始时的，片段中间改了的接在后面。没改过和原来一样。"""
    t = title_at(rec, s)
    mid = inside(rec, s, e)
    if mid:
        t += "（片段中途改成「" + "」「".join(c["title"] for c in mid) + "」）"
    return t


def record(work: Path, t: float, title: str, parent: str = "", child: str = "", src: str = "poll",
           at: float | None = None, base: dict | None = None) -> dict | None:
    """记一条改标题。和 t 那一刻已经是的标题、分区一样就不记（返回 None）。base：开录时的 RecordInfo（没有就读工作目录的 meta）。"""
    title = (title or "").strip()
    if not title:
        raise ValueError("标题是空的")
    work = Path(work)
    with _lock:
        cur = dict(base) if base is not None else _meta_info(work)
        for ch in changes(work):
            if float(ch["t"]) <= t:
                cur = _apply(cur, ch)
        if cur.get("title") == title and (not child or cur.get("areanamechild") == child):
            return None
        ch = {"t": round(float(t), 1), "title": title, "parent": parent or "", "child": child or "",
              "at": round(at if at is not None else time.time(), 1), "src": src}
        doc = {"changes": changes(work) + [ch]}
        doc["changes"].sort(key=lambda c: float(c["t"]))
        save_json(work / FILE, doc)
        return ch


def remove(work: Path, n: int) -> dict:
    """去掉第 n 条（从 1 数，按时间顺序）。"""
    with _lock:
        cs = changes(work)
        if not 1 <= n <= len(cs):
            raise IndexError(f"没有第 {n} 条（一共 {len(cs)} 条）")
        gone = cs.pop(n - 1)
        save_json(Path(work) / FILE, {"changes": cs})
        return gone


def _meta_info(work: Path) -> dict:
    try:
        return dict(load_json(work / "meta.json").get("record_info") or {})
    except (OSError, ValueError):
        return {}

