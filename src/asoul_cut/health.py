"""体检：现在可能出了什么问题、怎么修（运行状态页「可能出了什么问题」）。

很多问题看到的现象和原因离得很远（比如录播中途缺了一段，看到的是「弹幕和画面对不上」），各处又各记各的日志。
这里把能自己查出来的都列在一起，每条写清楚：
是什么（title）、为什么 / 在哪（detail）、怎么修（fix）、常见问题页里哪一条（faq，/faq#<id>），能一键做的带 action。

查什么（都不联网、不花钱、不解码音视频）：
- 每个最近的录播文件（check_rec）：
  - 录播中途和直播服务器断开重连（.txt）、大约缺了几秒（dmtime.lost）
  - 进度 / 转写 / 候选文件读不了（断电时没写完）
  - 跟直播等不到新数据当成录完了、录播后来又写了一段（follow.grown_after_idle）
  - 转写没盖住整个文件
  - 有声音、补漏也没转出字的段（unheard）
  - 字幕挪了、人动过的片段没跟着挪（候选的 retime）
  - 没有弹幕 XML / 弹幕用户名打码（录播姬没登录）
  - audio.wav 比录播短一截
  - 有说话人编号、开着声纹却没认人
- 这台电脑（check_machine）：VAD 能不能用
运行状态页上已经有的（服务、任务、API 没钱、磁盘）不在这里重复。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from .config import resolve_path
from .session import Recording, load_json

RECENT_DAYS = 3        # 看最近几天的录播
MAX_RECS = 40
BREAK_SEC = 2.0        # 断开重连前后画面缺了 / 重复了不到这么多秒的不算（录播姬刚开录那几秒常记几条，画面没缺）
COVER_SLACK = 60.0     # 转写比录播短这么多以上才说


def _item(level: str, code: str, title: str, detail: str = "", fix: str = "", faq: str = "", action: dict | None = None,
          rec: Recording | None = None, t: float | None = None) -> dict:
    out = {"level": level, "code": code, "title": title, "detail": detail, "fix": fix, "faq": faq}
    if action:
        out["action"] = action
    if rec is not None:
        out["rid"] = rec.id
        out["file"] = rec.src.name if rec.src else rec.id
    if t is not None:
        out["t"] = round(t, 1)
    return out


def _fmt(sec: float) -> str:
    """时:分:秒（和审核页面一样，一场几个文件时是这场开播以来的时间）。"""
    sec = max(0, int(round(sec)))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def _dur(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 60} 分 {sec % 60:02d} 秒" if sec >= 60 else f"{sec} 秒"


def _read(rec: Recording, name: str):
    """(内容, 读不了的原因)；没有这个文件是 (None, "")。"""
    p = rec.p(name)
    if not p.exists():
        return None, ""
    try:
        return load_json(p), ""
    except ValueError:  # 断电时没写完（session.BrokenFile）：说「不完整」就够了，JSON 报错给人看没用
        return None, "文件不完整"
    except OSError as e:
        return None, str(e)[:120] or "读不了"


def _masked(xml: Path) -> bool:
    """弹幕 XML 开头一段里的普通弹幕都没有发送人 UID（p 第 7 项是 0）：录播姬没登录 B 站，用户名也是打码的。"""
    try:
        with open(xml, "rb") as f:
            head = f.read(256 * 1024).decode("utf-8", errors="replace")
    except OSError:
        return False
    ps = re.findall(r'<d p="([^"]+)"', head)
    if len(ps) < 30:
        return False
    return all((p.split(",") + [""] * 8)[6].strip() in ("", "0") for p in ps)


def check_rec(rec: Recording, prev: tuple | None = None, base: float = 0.0) -> list[dict]:
    """一个录播文件的问题（从重到轻排好）。prev = (同一场的上一个文件, 它的开录时间, 这个文件的开录时间)：两个文件之间缺了多久。
    base：这个文件在这场里从第几秒开始（一场几个文件时审核页面按整场的时间显示，这里写的时间也按整场的，
    不然同一处两边写的不一样）；action 里的 t 还是文件里的秒数。"""
    from . import dmtime, stream, voiceprint
    from .follow import grown_after_idle

    out: list[dict] = []
    cfg = rec.cfg
    following = stream.following(rec)
    # 文件读不了（断电时没写完）
    for name, what, fix in (("live.json", "跟直播的进度", "重启切片工具会按已有的转写接着跟；还不行就「处理录播」重新处理这个录播"),
                            ("transcript.json", "转写", "审核页面顶栏「转写」→「重新转写」（要花转写的钱），或者「处理录播」"),
                            ("candidates.json", "候选和审核结果", "先把工作目录里的 candidates.json 另存一份，再「处理录播」重新选片（审过的结果在旧文件里）"),
                            ("transcript_edits.json", "改过的字、标的说话人", "先把这个文件另存一份再删掉，改过的字、标的说话人要重新弄")):
        _, err = _read(rec, name)
        if err:
            out.append(_item("bad", "broken", f"{what}文件读不了（{name}）", f"{err}：可能是断电、强关时没写完", fix, "broken-files", rec=rec))
    # 当成录完了、后来又写了一段
    more = grown_after_idle(cfg, rec.work, rec.src) if rec.has("live.json") and not following else 0.0
    if more:
        out.append(_item("bad", "idle_end", f"跟直播提前收尾了：录播后来又写了 {_dur(more)} 没处理",
                         "跟直播等了一分钟没有新数据（录播姬卡住、硬盘卡住）当成录完了，之后录播姬又往这个文件里写了一段",
                         "点「接着跟」从断点接着转写、选片（只转后面那段）", "idle-end",
                         {"kind": "resume", "label": "接着跟"}, rec=rec))
    t, _ = _read(rec, "transcript.json")
    t = t or {}
    try:
        dur = float(rec.meta.get("duration") or 0)
    except (OSError, ValueError, KeyError):
        dur = 0.0
    # 录播中途断开重连（前后差不到 BREAK_SEC 秒的、文件最后一刻记的不算）
    n_breaks, gone = 0, 0.0
    try:
        m = dmtime.get(rec)
    except Exception:  # noqa: BLE001 — 弹幕、.txt 读不了不挡别的
        m = None
    if m is not None:
        lags = [p["lag"] for p in m.pieces]
        n_breaks = sum(abs(b - a) >= BREAK_SEC for a, b in zip(lags, lags[1:]))
        gone = m.total
    if n_breaks:
        lost = f"一共缺了大约 {_dur(gone)}画面" if gone >= 1 else "画面没怎么缺（可能有几秒重复）"
        out.append(_item("info", "breaks", f"录播中途和直播服务器断开重连了 {n_breaks} 次，{lost}",
                         "录播旁边的 .txt 记了断开重连（「收到直播服务器发送的 onMetaData」），"
                         "也可能是 asoul-cut dmsync 量出来的：那几处的画面没录到、时间被接平了。"
                         "弹幕、SC 已经按断点对齐到画面",
                         "一般不用管。经常这样的话是这台电脑的网络连直播服务器不稳", "breaks", rec=rec))
    # 和同一场上一个文件之间缺了一段（录播姬卡住 / 断流重连，那段哪个文件都没有）
    if prev:
        pr, ta, tb = prev
        try:
            gap = tb - (ta + float(pr.duration) + dmtime.lost(pr)[0])
        except (OSError, ValueError, KeyError):
            gap = 0.0
        if gap > 10:
            out.append(_item("info", "file_gap", f"和同一场上一个文件之间缺了大约 {_dur(gap)}",
                             f"上一个文件 {pr.src.name if pr.src else pr.id} 结束到这个文件开始之间没录到（录播姬卡住、硬盘卡住、断流重连）",
                             "那一段哪个文件都没有，补不回来；跨这两个文件的片段出片时用转场接上", "one-many-files", rec=rec))
    # 转写没盖住
    if t and dur and not following and not t.get("partial"):
        cov = max((s["e"] for s in t.get("segments") or []), default=0.0)
        if t.get("covered"):
            cov = max(cov, float(t["covered"]))
        if dur - cov > COVER_SLACK:
            out.append(_item("warn", "short_tx", f"转写只到 {_fmt(base + cov)}，后面 {_dur(dur - cov)} 没有字",
                             "可能是那之后没人说话；也可能是转写中途断了（跟直播崩了、提前收尾）",
                             "播到那儿听一下有没有人说话；有的话在审核页面「重转这一段」或者「重新转写」", "short-tx", rec=rec))
    uh = t.get("unheard") or []
    if uh:
        sec = sum(b - a for a, b in uh)
        out.append(_item("info", "unheard", f"{len(uh)} 段（{_dur(sec)}）有声音、火山没转出字",
                         "自动补漏也没补回来；也可能只是笑声、音乐、游戏声", "转写列表里在那儿标着，听一下，有人说话的点「重转这一段」",
                         "unheard", {"kind": "open", "label": "去看看", "t": uh[0][0]}, rec=rec, t=uh[0][0]))
    # 字幕挪了、人动过的片段没跟着挪
    cands, _ = _read(rec, "candidates.json")
    rt = [c for c in (cands or {}).get("candidates", []) if c.get("retime")]
    if rt:
        out.append(_item("warn", "retime", f"{len(rt)} 条片段的字幕挪了、范围没跟着挪：{'、'.join(c['id'] for c in rt[:6])}",
                         rt[0]["retime"].get("why", "") + "；这几条你动过（审过、改过起止），所以没自动挪",
                         "打开这几条，「① 剪辑」里点「跟着挪」或者「不挪」", "retime", {"kind": "open", "label": "去看", "cid": rt[0]["id"]}, rec=rec))
    # 弹幕
    if not following and not rec.clip and rec.src and not rec.src.with_suffix(".xml").exists() and not (rec.has("danmaku.json") and (rec.p("danmaku.json").stat().st_size > 10)):
        out.append(_item("info", "no_xml", "这个录播没有弹幕", "录播姬没开「弹幕录制」（默认是关的），或者 .xml 和 .flv 不在一起",
                         "没有弹幕热度、回应 SC、读弹幕候选；以后录的在录播姬设置里打开「弹幕录制」", "no-xml", rec=rec))
    if rec.src and rec.src.with_suffix(".xml").exists() and _masked(rec.src.with_suffix(".xml")):
        out.append(_item("info", "dm_masked", "弹幕里没有发送人（录播姬没登录 B 站）",
                         "用户名是打码的、没有 UID：人群弹幕认不出人，读弹幕数「前后几个人发」会不准",
                         "在录播姬的「高级设置」里填上 B 站的 Cookie（怎么取看录播姬的说明），以后录的就有了", "dm-masked", rec=rec))
    # 音频比录播短
    wav = rec.p("audio.wav")
    if dur and wav.exists() and not following:
        wsec = max(0, wav.stat().st_size - 44) / 32000
        if wsec and dur - wsec > 30:
            out.append(_item("warn", "short_wav", f"转写用的音频只有 {_fmt(wsec)}，录播有 {_fmt(dur)}",
                             "跟直播中途断了、音频没抽完；后面那段的字可能没转",
                             "「存储空间」里清掉这场的转写音频再「处理录播」，会重新抽音频、补转后面的", "short-wav", rec=rec))
    # 声纹没认
    if t and not t.get("speakers") and any(s.get("spk") for s in (t.get("segments") or [])[:200]) and not following:
        try:
            on = voiceprint.active(cfg)
        except Exception:  # noqa: BLE001
            on = False
        if on:
            out.append(_item("info", "no_names", "开着声纹，这个文件却没认说话人", "上次认人出错了（看日志）",
                             "「处理录播」会再认一次；也可以在审核页面按数字键标", "no-names", rec=rec))
    order = {"bad": 0, "warn": 1, "info": 2}
    out.sort(key=lambda x: order[x["level"]])
    return out


def check_machine(cfg: dict) -> list[dict]:
    """这台电脑的：VAD 能不能用。"""
    out = []
    try:
        from .asr import vad

        if cfg["asr"]["backend"] == "volcengine" and not vad.enabled(cfg):
            out.append(_item("info", "no_vad", "火山漏掉的话不会自动补",
                             "补漏要 VAD（可选模块，CPU 就能跑）；这台电脑没装，或者 [vad] enabled 关了",
                             "装上 VAD：在切片工具的文件夹里运行 .venv\\Scripts\\python -m pip install -e \".[voice]\"；不装的话，漏了的用「重转这一段」或者「＋补」", "no-vad"))
    except Exception:  # noqa: BLE001
        pass
    return out


def recent(cfg: dict, days: float = RECENT_DAYS) -> list[Recording]:
    """最近 days 天动过的录播文件（工作目录里有 meta.json 的），新的在前，最多 MAX_RECS 个。"""
    root = resolve_path(cfg["paths"]["work_dir"])
    if not root.is_dir():
        return []
    cut = time.time() - days * 86400
    got = []
    for d in root.iterdir():
        m = d / "meta.json"
        if not m.exists():
            continue
        try:
            at = max(p.stat().st_mtime for p in (m, d / "transcript.json", d / "live.json", d / "candidates.json") if p.exists())
        except OSError:
            continue
        if at >= cut:
            got.append((at, d))
    out = []
    for _, d in sorted(got, reverse=True)[:MAX_RECS]:
        try:
            out.append(Recording.from_work(cfg, d))
        except Exception:  # noqa: BLE001 — meta 坏了的：自己报
            continue
    return out


def broken_meta(cfg: dict, days: float = RECENT_DAYS) -> list[Path]:
    """最近动过、meta.json 读不了的工作目录（断电时没写完）：Recording 都建不起来，审核页面里不显示这个文件。"""
    root = resolve_path(cfg["paths"]["work_dir"])
    if not root.is_dir():
        return []
    cut = time.time() - days * 86400
    out = []
    for d in root.iterdir():
        m = d / "meta.json"
        try:
            if not m.exists() or m.stat().st_mtime < cut:
                continue
            load_json(m)
        except ValueError:
            out.append(d)
        except OSError:
            continue
    return out


def check_all(cfg: dict, days: float = RECENT_DAYS) -> dict:
    """运行状态页用：{"machine": [...], "recs": [{rid, file, title, at, items: [...]}], "n_bad", "n_warn"}。"""
    recs = recent(cfg, days)
    prevs: dict[str, tuple] = {}  # 同一场里每个文件的上一个文件（两个文件之间缺了多久）
    where: dict[str, tuple] = {}  # 同一场里第几个文件、一共几个、从这场第几秒开始（和审核页面一样按整场的时间写）
    try:
        from . import stream

        ids = {r.id for r in recs}
        for g in stream.groups(cfg):
            for n, (r, t) in enumerate(g, 1):
                where[r.id] = (n, len(g), t - g[0][1])
            for (ra, ta), (rb, tb) in zip(g, g[1:]):
                if rb.id in ids:
                    prevs[rb.id] = (ra, ta, tb)
    except Exception:  # noqa: BLE001 — 归组出错不挡体检
        pass
    rows = []
    for r in recs:
        try:
            items = check_rec(r, prevs.get(r.id), where.get(r.id, (1, 1, 0.0))[2])
        except Exception as e:  # noqa: BLE001 — 一个文件查不了不挡别的
            items = [_item("warn", "check_failed", "这个文件体检没做完", str(e)[:200], "", "", rec=r)]
        if items:
            info = r.meta.get("record_info") or {}
            n, of, _ = where.get(r.id, (1, 1, 0.0))
            rows.append({"rid": r.id, "file": r.src.name if r.src else r.id, "name": info.get("name", ""),
                         "title": info.get("title", ""), "items": items, "part": n, "parts": of})
    for d in broken_meta(cfg, days):
        rows.append({"rid": d.name, "file": d.name, "name": "", "title": "", "part": 1, "parts": 1, "items": [_item(
            "bad", "broken", "录播信息文件读不了（meta.json）：审核页面里不显示这个文件",
            "可能是断电、强关时没写完；候选、转写这些都还在",
            "把这个工作目录里的 meta.json 删掉，再「处理录播」选这个录播文件：会重新生成，已经做好的转写、候选不重做",
            "broken-files")]})
    machine = check_machine(cfg)
    allx = machine + [i for x in rows for i in x["items"]]
    return {"machine": machine, "recs": rows, "n_bad": sum(i["level"] == "bad" for i in allx),
            "n_warn": sum(i["level"] == "warn" for i in allx), "at": round(time.time(), 1), "days": days}


def summary(cfg: dict) -> dict:
    """左侧导航「运行状态」上的标记用（只看最近一天、有没有 bad / warn），结果缓存 5 分钟（运行状态页点开时重算）。"""
    now = time.time()
    if _memo.get("at", 0) > now - 300 and _memo.get("root") == cfg["paths"]["work_dir"]:
        return _memo["d"]
    try:
        d = check_all(cfg, days=1)
        s = {"bad": d["n_bad"], "warn": d["n_warn"]}
    except Exception:  # noqa: BLE001
        s = {"bad": 0, "warn": 0}
    _memo.update(at=now, d=s, root=cfg["paths"]["work_dir"])
    return s


_memo: dict = {}
