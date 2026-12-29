"""加急转写：直播中切的片段不等转写攒满一块。

跟直播时每 live_chunk_sec 秒转一块，刚切的那段要等这一块录满再识别。审核页面点「现在转写这段」就往工作目录写
asr_rush.json：{upto: 转到这个文件的第几秒, at: 什么时候点的}，跟直播的进程读到以后录到那儿就提前切一块送去转，转到了删掉。
"""

from __future__ import annotations

import time

from .session import Recording, load_json, save_json

FILE = "asr_rush.json"
TAIL_SEC = 3.0       # 录到片段结尾后再多等这么多秒音频，在这几秒里找最安静处切
WAIT_SEC = 20.0      # 点了这么久音频还没录到「结尾 + TAIL_SEC」（录播姬一批写得慢、断流了），录到多少转多少（每次请求只这样一次）
MIN_SEC = 1.0        # 还差不到这么多秒不值得单独转一块
TTL_SEC = 900.0      # 请求这么久还没转到就不要了（跟直播停着、那段一直没录到）


def _save(rec: Recording, data: dict) -> None:
    """写 asr_rush.json；Windows 上 follow 正开着读时换文件会「拒绝访问」，等一下再试几次。"""
    for i in range(6):
        try:
            save_json(rec.p(FILE), data)
            return
        except PermissionError:
            if i == 5:
                raise
            time.sleep(0.05 * (i + 1))


def load(rec: Recording) -> dict:
    p = rec.work / FILE
    try:
        return load_json(p) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def pending(rec: Recording, covered: float, now: float | None = None) -> dict | None:
    """还要加急的请求（转到的比 covered 晚 MIN_SEC 以上、没过期），没有返回 None。"""
    r = load(rec)
    try:
        upto, at = float(r["upto"]), float(r["at"])
    except (KeyError, TypeError, ValueError):
        return None
    if upto <= covered + MIN_SEC or (now or time.time()) - at > TTL_SEC:
        return None
    return {**r, "upto": upto, "at": at}


def request(rec: Recording, upto: float) -> dict:
    """记一次加急：转到这个文件的第 upto 秒。之前的还没转到就取晚的结尾，时间从这次算。"""
    old = pending(rec, -1.0)
    upto = max(upto, old["upto"]) if old else upto
    r = {"upto": round(upto, 2), "at": round(time.time(), 3)}
    _save(rec, r)
    return r


def clear(rec: Recording, covered: float) -> bool:
    """转写到了 covered：请求转到的不比它晚（或者过期了）就删掉文件。删了返回 True。"""
    p = rec.work / FILE
    if not p.exists():
        return False
    r = load(rec)
    try:
        done = float(r.get("upto", 0)) <= covered + 0.5 or time.time() - float(r.get("at", 0)) > TTL_SEC
    except (TypeError, ValueError):
        done = True
    if not done:
        return False
    for i in range(6):
        try:
            p.unlink(missing_ok=True)
            return True
        except PermissionError:  # 审核页面正开着读
            time.sleep(0.05 * (i + 1))
    return False


def state(rec: Recording, covered: float | None) -> dict | None:
    """给审核页面看的（/api/streams 每个文件带）：在等的加急请求，没有返回 None。"""
    if covered is None:
        return None
    r = pending(rec, covered)
    if not r:
        return None
    return {"upto": r["upto"], "at": r["at"]}
