"""同一场直播的多个录播文件：断流重连、录播姬分段都会新开文件，每个文件时间从 0 开始。

归组（groups）看的是一条时间线：工作目录里的录播，加上录播姬目录里还没处理的录播（recorder_files）。
中间有几个文件没处理（接收端没开、Webhook 没触发、自动分段切出来的只处理了几个）不再把一场拆成几场：
没处理的文件在时间线上把前后接上，场次里列的仍然只有处理过的。没处理的那几个由 timeline / others_of 给出，
审核页面提示「N 个录播文件没处理」、一键排进处理录播。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import resolve_path
from .session import _NAME_RE, Recording, load_json, read_record_info, rec_id_for, rec_start, room_for, work_dir_for

# 接收端收到「下播」（录播姬的 StreamEnded：B 站直播间状态变成没在播；断流重连只有录制结束 / 开始，没有它）时，
# 写进这个房间正在录的那个文件的工作目录：{"at": epoch 秒, "time", "title"}
STREAM_END = "stream_end.json"
GROWING_SEC = 120  # 录播姬目录里两分钟内还在写的录播算正在录（和「处理录播」列表一样）
SCAN_TTL = 5.0  # 录播姬目录几秒内重复扫用缓存（场次列表、每个接口找这一场都要走一遍时间线）


def _title(r: Recording) -> str:
    return (r.meta.get("record_info", {}).get("title") or "").strip()


def _end_in(work: Path) -> float | None:
    try:
        return float(load_json(work / STREAM_END)["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ended_at(r: Recording) -> float | None:
    """这个文件录着的时候直播间下播的时间（接收端记的），没记过返回 None。"""
    return _end_in(r.work)


def new_stream(cfg: dict, a: Recording, ta: float, b: Recording, tb: float) -> bool:
    """同一房间、间隔在 merge_gap_sec 以内的前后两个文件是不是两场直播：标题变了，而且 a 录着的时候下播过，
    或者两个文件之间空了 title_split_gap_sec 秒以上（没开接收端、处理老录播时靠这条）。
    标题没变的不拆：同一场中途下播又开播（技术事故）还算一场；中途改了标题又断流重连的，一般几秒到两三分钟就接上了。"""
    from .dmtime import lost

    return _split(cfg, _title(a), ended_at(a), ta, ta + a.duration + lost(a)[0], _title(b), tb)


def _split(cfg: dict, title_a: str, ended_a: float | None, ta: float, end_a: float, title_b: str, tb: float) -> bool:
    """new_stream 的规则，前后两个文件只给标题、下播时间、起止（时间线上没处理的录播也用它）。"""
    if not title_a or not title_b or title_a == title_b:
        return False
    if ended_a is not None and ta <= ended_a <= tb + 60:  # 下播的 Webhook 可能比新文件的事件晚到一点
        return True
    sec = cfg["review"].get("title_split_gap_sec", 0)
    return sec > 0 and tb - end_a >= sec


def file_title(src: Path) -> str:
    """录播姬文件的直播标题：XML 头部的 RecordInfo（和工作目录 meta 里的一样），读不到用文件名里的。"""
    try:
        t = (read_record_info(src.with_suffix(".xml")).get("title") or "").strip()
    except OSError:
        t = ""
    if t:
        return t
    m = _NAME_RE.match(src.stem)
    return m[5].strip() if m else ""


def earlier_parts(cfg: dict, files: list[Path], cur: Path) -> list[Path]:
    """录播姬目录里同一房间的文件（还没有工作目录也行）里，和 cur 是同一场、在它前面的那几个，从早到晚。
    规则同 groups / new_stream：上一个文件结束（录播姬最后写它的时间）到下一个开始不超过 merge_gap_sec，
    标题变了、并且上一个录着的时候下播过或者空了 title_split_gap_sec 以上的算换了一场。cur 可以还没建出来（Webhook 先到）。"""
    gap_max = cfg["review"]["merge_gap_sec"]
    split = cfg["review"].get("title_split_gap_sec", 0)

    def start(p: Path) -> float:
        return rec_start(rec_id_for(p), {})

    t_cur = start(cur)
    before = sorted((p for p in files if p != cur and 0 < start(p) < t_cur), key=start)
    out: list[Path] = []
    nxt, t_nxt, title_nxt = cur, t_cur, None
    for p in reversed(before):
        try:
            end = p.stat().st_mtime
        except OSError:
            continue
        t = start(p)
        if t_nxt - end > gap_max:
            break
        if title_nxt is None:
            title_nxt = file_title(nxt)
        title = file_title(p)
        if title and title_nxt and title != title_nxt:
            ended = _end_in(work_dir_for(cfg, p))
            if (ended is not None and t <= ended <= t_nxt + 60) or (split > 0 and t_nxt - end >= split):
                break
        out.append(p)
        nxt, t_nxt, title_nxt = p, t, title
    return out[::-1]


def following(r: Recording) -> bool:
    """这个录播文件正在跟直播（实时模式开了、还没收尾）：live.json 在、状态不是 done。"""
    try:
        return r.has("live.json") and load_json(r.p("live.json")).get("status") != "done"
    except (OSError, ValueError):
        return False


@dataclass
class Part:
    """时间线上的一个录播文件。rec：工作目录里的（有 meta.json）；没处理过的只有录播姬目录里的 src。
    shown：这次列进场次（groups 返回的）；没列的是用来把前后接上的。"""
    room: str
    rid: str
    start: float  # 开始录的时间（epoch 秒，按文件名）
    _end: float | None  # 录到哪（处理过的按时长；没处理的按录播姬最后写它的时间）；None = 用到时再量（见 end）
    rec: Recording | None = None
    src: Path | None = None
    shown: bool = False
    _title: str | None = field(default=None, repr=False)

    @property
    def end(self) -> float:
        if self._end is None:  # 列进场次的：r.duration（正在跟直播的要跑 ffprobe 量正在写的录播，接前后时才量）
            self._end = self.start + self.rec.duration
        return self._end

    def title(self) -> str:
        if self._title is None:
            self._title = _title(self.rec) if self.rec else _file_title_cached(self.src)
        return self._title

    def ended(self, cfg: dict) -> float | None:
        return ended_at(self.rec) if self.rec else _end_in(work_dir_for(cfg, self.src))

    def state(self) -> str:
        """没列进场次的这个文件现在是什么情况：recording 录播姬还在写、following 正在跟直播、
        raw 没处理过、partial 处理过但没出候选（处理到一半停了、跟完了没转写结果）。"""
        if self.rec is None:
            try:
                return "recording" if time.time() - self.src.stat().st_mtime < GROWING_SEC else "raw"
            except OSError:
                return "raw"
        return "following" if following(self.rec) else "partial"

    def view(self) -> dict:
        """给审核页面：哪个文件、什么时候到什么时候、什么情况。"""
        src = self.rec.src if self.rec else self.src
        return {"rid": self.rid, "name": src.name if src else self.rid, "path": str(src) if src else "",
                "start": round(self.start, 3), "end": round(self.end, 3), "state": self.state()}


_scan: dict[str, tuple[float, list[tuple[str, str, float, float, Path]]]] = {}
_titles: dict[str, str] = {}


def _file_title_cached(src: Path) -> str:
    """录播姬文件 XML 头里的标题（一个文件的标题不会变；时间线每次都要比标题，读过的记住）。"""
    key = str(src)
    if key not in _titles:
        t = file_title(src)
        if not t:  # 刚建出来、头部还没写好：下次再读
            return t
        _titles[key] = t
    return _titles[key]


def recorder_files(cfg: dict) -> list[tuple[str, str, float, float, Path]]:
    """录播姬目录里按录播姬默认格式命名的录播：[(房间号, 录播编号, 开始, 结束, 路径)]。开始按文件名，
    结束是录播姬最后写它的时间（还在录的就是现在）。没配录播姬目录、目录不在返回 []。SCAN_TTL 秒内重复调用用上次的。"""
    rd = cfg["hook"].get("recorder_dir") or ""
    if not rd:
        return []
    root = resolve_path(rd)
    key, now = str(root), time.monotonic()
    hit = _scan.get(key)
    if hit and now - hit[0] < SCAN_TTL:
        return hit[1]
    out, seen = [], set()
    try:
        with os.scandir(root) as it:
            subs = [d.path for d in it if d.is_dir()]
    except OSError:
        subs = []
    for sd in subs:  # 和接收端一样只看一层子目录（录播姬按房间建：<房间号>-<主播名>/录制-….flv）
        try:
            with os.scandir(sd) as it:
                for f in it:
                    if not f.name.lower().endswith(".flv"):
                        continue
                    p = Path(f.path)
                    m = _NAME_RE.match(p.stem)
                    if not m:
                        continue
                    rid = rec_id_for(p)
                    t0 = rec_start(rid, {})
                    if not t0 or rid in seen:
                        continue
                    try:
                        end = f.stat().st_mtime
                    except OSError:
                        continue
                    seen.add(rid)
                    out.append((m[1], rid, t0, max(t0, end), p))
        except OSError:
            continue
    _scan[key] = (now, out)
    return out


def timeline(cfg: dict, all_recs: bool = False, live: bool = False) -> list[list[Part]]:
    """按场归组的时间线：同一房间、下一个文件在上一个结束后 review.merge_gap_sec 秒内开始，而且不是换了一场（new_stream）。
    列进场次的（shown）：有候选的录播；all_recs 时只转写过、还没定位的也算；live 时正在跟直播、还没出候选的也算。
    没列的（工作目录里没出候选的、录播姬目录里没处理的）也排在时间线上，把前后接上。每段按时间排；
    一个列进场次的都没有的段不返回。"""
    root = resolve_path(cfg["paths"]["work_dir"])
    parts: list[Part] = []
    have = set()
    for d in root.glob("*/meta.json"):
        w = d.parent
        try:
            r = Recording.from_work(cfg, w)
            meta = r.meta
            t = rec_start(r.id, meta)
            # 认不出是哪个房间、什么时候录的（自己剪的片段、改过名的文件）：各算各的一场，按导入的时间排。
            # 原来「粗剪-1」「粗剪-2」按「-」前面当成同一个房间、开始时间都是 0，并成一场、时间还重叠
            room = room_for(r.id, meta)
            if not (t and room.isdigit()):
                room, t = r.id, t or float(meta.get("added") or 0)
            following_now = (w / "live.json").exists() and following(r)
            # 跟完了却没写出候选（出错停了）：和以前一样不列，只在时间线上接前后
            shown = all_recs or (w / "candidates.json").exists() or (live and following_now)
            if shown:
                end = None  # 接前后时才量（Part.end）
            else:  # 不列的不重新量正在写的录播（r.duration 要跑 ffprobe）：按开始跟时记的，正在跟的按录播最后写的时间
                end = t + float(meta.get("duration") or 0)
                if following_now:
                    try:
                        end = max(end, r.src.stat().st_mtime)
                    except OSError:
                        pass
        except (OSError, ValueError, KeyError, TypeError):
            continue  # meta.json 坏了：不在时间线上（存储空间页单列）
        parts.append(Part(room, r.id, t, end, rec=r, shown=shown))
        have.add(r.id)
    rooms = {p.room for p in parts if p.shown}
    for room, rid, t0, t1, src in (recorder_files(cfg) if rooms else []):
        if room in rooms and rid not in have:  # 处理过的（工作目录里有 meta.json）上面已经有了
            parts.append(Part(room, rid, t0, t1, src=src))
    parts.sort(key=lambda p: (p.room, p.start))
    gap_max = cfg["review"]["merge_gap_sec"]
    # 先只按时间接成几段（便宜）；没有一个列进场次的段直接扔掉，不去读那些录播的标题
    # （录播姬目录里没处理的老录播很多，读 XML 头在休眠的机械硬盘上一个就要几十毫秒）
    # 每个房间最后一个文件的结尾不用量（后面没有要接的）：正在跟直播的量一次要跑 ffprobe
    runs: list[list[Part]] = []
    end = 0.0  # 这一段里最后一个之前的最晚结束
    for p in parts:
        if runs and runs[-1][-1].room == p.room:
            cur = max(end, runs[-1][-1].end)
            if p.start - cur <= gap_max:
                runs[-1].append(p)
                end = cur
                continue
        runs.append([p])
        end = 0.0
    out: list[list[Part]] = []
    for run in runs:
        if not any(p.shown for p in run):
            continue
        out.append([run[0]])
        end = 0.0
        for last, p in zip(run, run[1:]):  # 再按换场的规则拆开（标题变了又下播过、空了 title_split_gap_sec 以上）
            cur = max(end, last.end)
            if _split(cfg, last.title(), last.ended(cfg), last.start, cur, p.title(), p.start):
                out.append([p])
                end = 0.0
            else:
                out[-1].append(p)
                end = cur
    return out


def streams(cfg: dict, all_recs: bool = False, live: bool = False) -> list[tuple[list[tuple[Recording, float]], list[Part]]]:
    """每场：(列进场次的 [(录播, 开始时间)], 这一场里没列的文件 [Part])，新的一场在前；没有一个列进场次的段不算一场。"""
    out = []
    for ch in timeline(cfg, all_recs, live):
        g = [(p.rec, p.start) for p in ch if p.shown]
        if g:
            out.append((g, [p for p in ch if not p.shown]))
    return sorted(out, key=lambda x: -x[0][0][1])


def groups(cfg: dict, all_recs: bool = False, live: bool = False) -> list[list[tuple[Recording, float]]]:
    """把已有候选的录播（all_recs：只转写过、还没定位的也算；live：正在跟直播、还没出候选的也算）按场归组（规则见 timeline）。
    返回 [[(录播, 开始时间 epoch 秒), ...], ...]，组内按时间排，新的一场在前。"""
    return [g for g, _ in streams(cfg, all_recs, live)]


def group_of(cfg: dict, rid: str, all_recs: bool = False, live: bool = False) -> list[tuple[Recording, float]] | None:
    for g in groups(cfg, all_recs, live):
        if any(r.id == rid for r, _ in g):
            return g
    return None


def others_of(cfg: dict, rid: str, all_recs: bool = False, live: bool = False) -> list[Part]:
    """rid 那一场里没列进场次的文件（没处理的、处理了没出候选的、正在录的），按时间排。"""
    for g, others in streams(cfg, all_recs, live):
        if any(r.id == rid for r, _ in g):
            return others
    return []


def live_start(rec: Recording) -> float:
    """录制开始的绝对时间（epoch 秒）。XML 的 start_time 带时区，不同人、不同时区的电脑算出来一样；没有再用文件名。
    剪好的片段返回 0（不知道是直播的哪一段）。"""
    if rec.clip:
        return 0.0
    st = rec.meta.get("record_info", {}).get("start_time", "")
    try:  # 录播姬写 7 位小数秒，fromisoformat 只认到 6 位
        dt = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", st))
        if dt.tzinfo:
            return dt.timestamp()
    except ValueError:
        pass
    return rec_start(rec.id, rec.meta)
