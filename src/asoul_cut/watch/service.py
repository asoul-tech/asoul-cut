"""看直播服务进程（asoul-cut watch）：看直播页面 + 接口。放的东西都是 flvtail 从录播目录的文件里读出来的。

- /api/rooms：录播目录里最近录过的房间（正在录的排前面），每个房间最近录的文件一个个列出来，各自录到哪了；页面上人自己选看哪个文件。

- /api/seek：要看哪（最新 = 正在写的最新那个文件 / 某个文件的某个时间点）→ 哪个文件、从哪个关键帧起、对应的时间。
- /api/flv：从那个关键帧起发 FLV（mpegts.js 当直播流放）。
  看最新的页面接着要最新的（断流重连的新文件接上），往回看的停在文件结尾，要不要放下一个文件人点。往回看的按播放速度发（最多多发 AHEAD 秒），看最新的有多少发多少。浏览器断开马上停（自己盯 http.disconnect，
  同 review/fileresp.py：uvicorn 在连接断了以后 send 不报错）。
- /api/dm、/api/subs：画面上叠弹幕、字幕。弹幕读录播旁边边录边写的 .xml（danmaku.XmlTail 增量读），有工作目录的按断点换成画面时间
  （dmtime）；字幕读跟直播的工作目录里的转写（叠了人工改字，跟直播时比画面晚一块转写的时间）。/api/search：按字幕、弹幕找时间点（search.py）。
- 单独一个命令行窗口（watch.launch / start_watch.cmd），关掉它 = 停止；页面上「停止看直播服务」也行。
  [watch] idle_min 设了的话没人看（没有页面开着、也没在放）这么多分钟自己退出，默认 0 不自己退。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from bisect import bisect_left
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlparse

import anyio
from starlette.requests import Request  # 路由参数的注解要在模块里找得到（文件开头有 from __future__ import annotations）
from starlette.responses import Response

from ..config import resolve_path
from . import SERVICE, flvtail

PAGE = Path(__file__).with_name("page.html")
UI_DIR = Path(__file__).parents[1] / "ui"
UI_FILES = {"theme.css": "text/css", "theme.js": "text/javascript", "icon.svg": "image/svg+xml"}

# 看最新的：从「录到的最后往前至少留这么多」的最后一个关键帧起。B 站 HLS 约 2 秒到一批，留 2.5 秒下一批到之前不卡；
# 关键帧平均 3 秒一个（11-24 贝拉原画），原来「往前 3 秒以前的关键帧」实测比录到的晚 5.5 秒，多出来的由页面稍微快放追回来
LEAD_MS = 2500
AHEAD = 10.0       # 往回看时最多比按播放速度该发的多发几秒（别把几 GB 一下塞给浏览器）
POLL = 0.3         # 追到文件末尾以后隔多久再看有没有新写进来的
WRITING_CHECK = 1.0  # 没新数据时隔多久问一次文件还在不在写
RECENT_H = 12      # 最近这么多小时内录过的房间、文件列出来（下播了也能回看）
MAX_FILES = 60     # 一个房间最多列这么多个文件（最新的）
ROOMS_TTL = 1.5    # 房间列表几秒内重复问用上次的
DM_FILES = 12      # 弹幕最多在内存里留几个文件的（搜索会把这个房间最近的文件都读一遍）
DM_MAX = 4000      # 一次最多给页面多少条弹幕


def _uname(p: Path) -> str:
    m = re.match(r"\d+-(.+)$", p.parent.name)
    return m[1] if m else ""


class Watch:
    def __init__(self, cfg: dict, log=print):
        self.cfg, self.log = cfg, log
        self.started = time.time()
        self.last_seen = time.time()
        self.streams = 0
        self.closing = False  # 要退了：正在发的流自己结束（不然 uvicorn 等 3 秒强行取消，日志里一大段报错）
        self.lock = threading.Lock()
        self._rooms: tuple[float, list[dict]] = (0.0, [])
        self._dur: dict[str, tuple[int, float, int]] = {}
        self.dm_lock = threading.Lock()
        self._dm: dict[str, dict] = {}       # 录播路径 → {tail, stamp, evs, times, used}
        self._segs: dict[str, tuple] = {}    # 工作目录 → (修改时间, 转写句子)

    def touch(self) -> None:
        self.last_seen = time.time()

    # ---------------------------------------------------------------- 房间、文件
    def _rec_status(self) -> dict[str, dict]:
        if not self.cfg.get("recorder"):
            return {}
        try:
            from .. import recorder

            st = recorder.probe(self.cfg)
        except Exception:  # noqa: BLE001 — 问不到就按录播目录
            st = None
        return {str(r.get("room")): r for r in (st or {}).get("rooms") or []}

    def _dur_ms(self, p: Path, size: int, mtime: float) -> int:
        key = str(p)
        hit = self._dur.get(key)
        if hit and hit[0] == size and hit[1] == mtime:
            return hit[2]
        try:
            r = flvtail.last(p, size)
        except (OSError, ValueError):
            r = None
        ms = r[1] if r else 0
        self._dur[key] = (size, mtime, ms)
        return ms

    def _files(self) -> dict[str, list[tuple[float, str, Path]]]:
        """录播目录里按录播姬默认格式命名的录播（只看一层子目录，同接收端）：{房间号: [(开始, 文件名, 路径)]}。
        开始按文件名带上毫秒；最近 RECENT_H 小时建的或改过的才要（老的不 stat，目录里几百个文件也不慢）。"""
        from ..session import _NAME_RE

        rd = self.cfg["hook"].get("recorder_dir") or ""
        if not rd:
            return {}
        root, since = resolve_path(rd), time.time() - RECENT_H * 3600
        try:
            with os.scandir(root) as it:
                subs = [d.path for d in it if d.is_dir()]
        except OSError:
            return {}
        by: dict[str, list[tuple[float, str, Path]]] = {}
        for sd in subs:
            try:
                with os.scandir(sd) as it:
                    for f in it:
                        if not f.name.lower().endswith(".flv"):
                            continue
                        m = _NAME_RE.match(f.name[:-4])
                        if not m:
                            continue
                        try:
                            start = datetime.strptime(m[2] + m[3], "%Y%m%d%H%M%S").timestamp() + int(m[4]) / 1000
                            if start < since and f.stat().st_mtime < since:
                                continue
                        except (ValueError, OSError):
                            continue
                        by.setdefault(m[1], []).append((start, f.name, Path(f.path)))
            except OSError:
                continue
        return by

    def _scan(self) -> list[dict]:
        from .. import stream
        from ..hook import recorder_writing

        rec = self._rec_status()
        now = time.time()
        out = []
        for room, fl in self._files().items():
            fl.sort(key=lambda x: (x[0], x[1]))
            rs = rec.get(room) or {}
            rec_file = (rs.get("file") or {}).get("name") if rs.get("writing") else None
            views = []
            for start, name, p in fl[-MAX_FILES:]:
                try:
                    st = p.stat()  # 正在写的文件目录项里的大小、时间不准（Windows），单独 stat
                except OSError:
                    continue
                writing = name == rec_file or (now - st.st_mtime < stream.GROWING_SEC and recorder_writing(p))
                ms = self._dur_ms(p, st.st_size, st.st_mtime)
                try:
                    title = stream._file_title_cached(p)
                except Exception:  # noqa: BLE001
                    title = ""
                views.append({"name": name, "start": round(start, 3), "end": round(start + ms / 1000, 3),
                              "writing": writing, "size": st.st_size, "title": title, "_path": p, "_mtime": st.st_mtime})
            if not views:
                continue
            last = max(x["_mtime"] for x in views)
            out.append({"room": room, "uname": rs.get("uname") or _uname(views[-1]["_path"]),
                        "title": rs.get("title") or views[-1]["title"],
                        "label": (rs.get("stream") or {}).get("label", "") if rec_file else "",
                        "live": any(x["writing"] for x in views), "files": views,
                        "end": max(x["end"] for x in views), "last": last})
        out.sort(key=lambda r: (not r["live"], -r["last"]))
        return out

    def rooms(self, fresh: bool = False) -> list[dict]:
        with self.lock:
            t, data = self._rooms
            if fresh or time.time() - t >= ROOMS_TTL:
                if fresh:
                    from .. import stream

                    stream._scan.clear()  # 刚断流重连的新文件别等录播目录的缓存过期
                data = self._scan()
                self._rooms = (time.time(), data)
            return data

    def room(self, room: str, fresh: bool = False) -> dict | None:
        return next((r for r in self.rooms(fresh) if r["room"] == str(room)), None)

    def find(self, room: str, name: str) -> dict | None:
        """只认录播目录里这个房间最近的文件（浏览器传来的文件名不直接拼路径）。"""
        for fresh in (False, True):
            r = self.room(room, fresh)
            f = next((x for x in (r or {}).get("files", []) if x["name"] == name), None)
            if f:
                return f
        return None

    # ---------------------------------------------------------------- 弹幕、字幕
    def rec_of(self, p: Path):
        """跟直播 / 处理录播给这个文件建的工作目录（有 meta.json 才算）：转写、断点换算都在里面；没有返回 None（只有弹幕）。"""
        from ..session import Recording, work_dir_for

        try:
            work = work_dir_for(self.cfg, p)
        except (OSError, ValueError):
            return None
        return Recording(src=p, work=work, cfg=self.cfg) if (work / "meta.json").exists() else None

    def events(self, p: Path) -> tuple[list[dict], list[float]]:
        """有工作目录、.txt 里记过断点的按断点换成画面时间（dmtime.fix_events，和审核页面一样）。"""
        from ..danmaku import XmlTail
        from ..dmtime import fix_events

        key = str(p)
        with self.dm_lock:
            hit = self._dm.get(key)
            if hit is None:
                hit = self._dm[key] = {"tail": XmlTail(p.with_suffix(".xml")), "stamp": None, "evs": [], "times": []}
                if len(self._dm) > DM_FILES:  # 最久没用的扔掉
                    old = min((k for k in self._dm if k != key), key=lambda k: self._dm[k].get("used", 0))
                    self._dm.pop(old, None)
            hit["used"] = time.time()
            evs = hit["tail"].poll()
            try:
                st = p.with_suffix(".txt").stat()
                txt = (st.st_mtime_ns, st.st_size)
            except OSError:
                txt = None
            rec = self.rec_of(p) if txt else None
            stamp = (len(evs), txt, rec is not None)
            if stamp != hit["stamp"]:
                fixed = list(evs)
                if rec is not None:
                    try:
                        fixed = fix_events(rec, fixed)
                    except Exception:  # noqa: BLE001 — 换算不了就按收到的时间
                        fixed = list(evs)
                hit["evs"], hit["times"], hit["stamp"] = fixed, [float(e["t"]) for e in fixed], stamp
            return hit["evs"], hit["times"]

    def segs(self, p: Path) -> tuple[list[dict] | None, float | None]:
        """这个文件的转写句子（叠了人工改字、补的句、标的说话人、本场成员）和转写到第几秒（转写完的是 None = 整个文件都有）；
        没有转写返回 (None, 0)。"""
        from .. import transcript

        rec = self.rec_of(p)
        if rec is None or not rec.has("transcript.json"):
            return None, 0.0

        def stamp(f: Path):
            try:
                st = f.stat()
            except OSError:
                return None
            return st.st_mtime_ns, st.st_size

        key = (stamp(rec.work / "transcript.json"), stamp(rec.work / "transcript_edits.json"))
        hit = self._segs.get(str(rec.work))
        if hit and hit[0] == key:
            return hit[1], hit[2]
        try:
            segs = transcript.load_edited(rec)
            cov = transcript.covered(rec)
        except (OSError, ValueError, KeyError):
            return (hit[1], hit[2]) if hit else (None, 0.0)
        cov = None if cov == float("inf") else cov
        if len(self._segs) > DM_FILES:
            self._segs.clear()
        self._segs[str(rec.work)] = (key, segs, cov)
        return segs, cov

    def dm_offset(self, p: Path) -> float:
        """弹幕时间往后推几秒的默认值：这场在审核页面调过的（dm_offset.json），没调过用设置页的全局值（和弹幕版一样）。"""
        from .. import danmaku_render

        rec = self.rec_of(p)
        try:
            v = danmaku_render.stream_offset(rec) if rec is not None else None
        except Exception:  # noqa: BLE001
            v = None
        return float(v if v is not None else self.cfg["render"]["danmaku"].get("offset", 0.0))

    def search(self, room: str, q: str) -> dict:
        """这个房间最近录的每个文件里按字幕、弹幕找（search.py）：每条带 file（哪个文件）、abs（跳到的绝对时间）、
        lv（原字 / 拼音相同 / 拼音缩写 / 读音相近）、hl（标哪几段）。"""
        from .. import search

        qy = search.Query(q)
        r = self.room(room)
        if not qy or r is None:
            return {"items": [], "total": {}, "lv": {}, "terms": qy.terms, "notx": []}
        delay = float(self.cfg["danmaku"]["delay_sec"])
        items: list[dict] = []
        notx: list[str] = []
        for f in r["files"]:
            p = f["_path"]
            segs, _ = self.segs(p)
            if segs is None:
                notx.append(f["name"])
            try:
                evs, _ = self.events(p)
            except OSError:
                evs = []
            for x in search.tx_hits(segs or [], qy) + search.dm_hits(evs, qy, delay):
                items.append({**x, "file": f["name"], "off": f["start"], "abs": round(f["start"] + x["at"], 3)})
        keep, total, lvn = search.trim(items)
        return {"items": keep, "total": total, "lv": lvn, "terms": qy.terms, "notx": notx}

    @staticmethod
    def public(r: dict) -> dict:
        return {**r, "files": [{k: v for k, v in x.items() if not k.startswith("_")} for x in r["files"]]}

    # ---------------------------------------------------------------- 从哪放
    def seek(self, room: str, file: str | None = None, at: float | None = None, live: bool = False) -> dict:
        """live：正在写的最新那个文件的最新处；否则 file 这个文件里 at（绝对时间，没给就从头）那里。"""
        r = self.room(room, fresh=True)
        if r is None:
            raise KeyError(room)
        files = r["files"]
        pace = True
        if live:
            cur = next((x for x in reversed(files) if x["writing"]), None)
            if cur is None:
                return {"ok": False, "ended": True, "wait": True,
                        "msg": "现在没在录：断流了或者下播了。断流的话主播回来、新文件出来就接着放；也可以在上面选一个文件回看"}
            lt = flvtail.last(cur["_path"])
            if lt is None:
                return {"ok": False, "wait": True, "msg": "刚开始录，还没有画面，等几秒", "file": cur["name"]}
            part, target, pace = cur, lt[1] - LEAD_MS, False
        else:
            part = next((x for x in files if x["name"] == file), None)
            if part is None:
                return {"ok": False, "msg": "录播目录里没有这个文件了（挪走了、删了，或者超过 12 小时）：在上面重新选一个"}
            at = part["start"] if at is None else float(at)
            if at >= part["end"]:  # 拖到了这个文件录到的最后面
                if part["writing"] and part is next((x for x in reversed(files) if x["writing"]), None):
                    return self.seek(room, live=True)
                target = max(0, int((part["end"] - part["start"]) * 1000) - 10000)
            else:
                target = max(0, int((at - part["start"]) * 1000))
        try:
            loc = flvtail.locate(part["_path"], target)
        except (OSError, ValueError) as e:
            return {"ok": False, "msg": f"读不了 {part['name']}：{e}", "file": part["name"]}
        # 只有声音：不是刚开始录的文件，目标附近到末尾
        # 一个关键帧都没有；或者找到的关键帧比目标早了十几秒（B 站一般 1～4 秒一个，二分停下的那 4 MB 只有声音时能盖住一百来秒）
        audio_only = {"ok": False, "wait": True, "file": part["name"], "msg": "这里往后只有声音、没有画面（B 站这一路没发画面）。"
                      "新文件出来就接着放；也可以把进度条拖回前面看"}
        if loc is None:
            lt = flvtail.last(part["_path"])
            if lt and lt[1] > 2 * flvtail.KEY_BACK_MS:
                return audio_only
            if not part["writing"]:  # 写完了的（比如开头另起文件剩下的 0 秒那个）：等也不会有
                return {"ok": False, "file": part["name"],
                        "msg": f"这个文件没录到画面（已经写完了，{part['end'] - part['start']:.0f} 秒）：在上面选别的文件"}
            return {"ok": False, "wait": True, "msg": "这个文件里还没有画面，等几秒", "file": part["name"]}
        pos, ts = loc
        if target - ts > 2 * flvtail.KEY_BACK_MS:
            return audio_only
        q = urlencode({"room": room, "file": part["name"], "pos": pos, "ts": ts, "pace": int(pace)})
        return {"ok": True, "file": part["name"], "abs": round(part["start"] + ts / 1000, 3), "live": live,
                "writing": part["writing"], "url": f"/api/flv?{q}"}


class FlvStream(Response):
    """把 Tail 读出来的发给浏览器（FastAPI 接口直接返回它）。文件还在写就追着读；写完了发完就结束；
    浏览器断开马上停。pace：往回看的按播放速度发。"""

    def __init__(self, w: Watch, path: Path, head: bytes, tail: flvtail.Tail, writing, pace: bool):
        super().__init__(media_type="video/x-flv")
        self.w, self.path, self.head, self.tail, self.writing, self.pace = w, path, head, tail, writing, pace

    async def __call__(self, scope, receive, send) -> None:
        self.w.streams += 1
        try:
            async with anyio.create_task_group() as tg:
                async def watch() -> None:
                    while (await receive())["type"] != "http.disconnect":
                        pass
                    tg.cancel_scope.cancel()

                tg.start_soon(watch)
                await self._run(send)
                tg.cancel_scope.cancel()
        finally:
            self.w.streams -= 1
            self.w.touch()
        if self.background is not None:
            await self.background()

    async def _run(self, send) -> None:
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"video/x-flv"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": self.head, "more_body": True})
        t0 = ts0 = None
        checked = 0.0
        step = 1 << 20 if self.pace else 4 << 20
        while not self.w.closing:
            try:
                data = await anyio.to_thread.run_sync(self.tail.step, step)
            except OSError:
                break  # 文件被删了、挪走了
            if data:
                ts = self.tail.first_ts
                if self.pace and ts is not None:
                    if t0 is None:
                        t0, ts0 = time.monotonic(), ts
                    ahead = (ts - ts0) / 1000 - (time.monotonic() - t0)
                    if ahead > AHEAD:
                        await anyio.sleep(ahead - AHEAD)
                await send({"type": "http.response.body", "body": data, "more_body": True})
                self.w.touch()
                continue
            now = time.monotonic()
            if now - checked >= WRITING_CHECK:
                checked = now
                if not await anyio.to_thread.run_sync(self.writing):
                    data = await anyio.to_thread.run_sync(self.tail.step, step)  # 关文件前最后写进去的
                    if data:
                        await send({"type": "http.response.body", "body": data, "more_body": True})
                    break
            await anyio.sleep(POLL)
        await send({"type": "http.response.body", "body": b"", "more_body": False})


class _Guard:
    """只许这台电脑上打开（Host 也要是本机的，挡 DNS 重绑定），或者输过访问密码的设备（[web] listen 听了局域网时，webauth.gate；
    和审核页面共用一个访问密码）；会改东西的请求只认看直播自己的页面。顺便记最后一次有人来的时间。
    写成纯 ASGI 的（不用 @app.middleware）：那种中间件包着长时间的流，浏览器断开时不好及时停。"""

    def __init__(self, app, w: Watch):
        self.app, self.w = app, w

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            self.w.touch()
            from .. import webauth

            if not await webauth.gate(self.w.cfg, scope, receive, send, "看直播"):
                return
            hdr = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
            why = ""
            if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                origin = hdr.get("origin")
                if (origin is not None and urlparse(origin).netloc != hdr.get("host")) \
                        or hdr.get("sec-fetch-site") in ("cross-site", "same-site"):
                    why = "只能在看直播自己的页面上操作"
            if why:
                body = json.dumps({"detail": why}, ensure_ascii=False).encode("utf-8")
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json; charset=utf-8")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def create_app(w: Watch, quit_fn=None):
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse, HTMLResponse, Response

    app = FastAPI(title="asoul-cut watch")
    app.add_middleware(_Guard, w=w)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return PAGE.read_text(encoding="utf-8")

    @app.get("/ui/{name}")
    def ui_file(name: str):
        if name not in UI_FILES:
            raise HTTPException(404)
        return FileResponse(UI_DIR / name, media_type=UI_FILES[name], headers={"Cache-Control": "no-cache"})

    @app.get("/vendor/mpegts.js")
    def mpegts_js():
        """同审核页面：本机放了 assets/vendor/mpegts.js 用本机的，没有给一段空脚本，页面去 CDN 拿。"""
        f = resolve_path("assets/vendor/mpegts.js")
        if not f.exists():
            return Response("/* 本机没有 assets/vendor/mpegts.js，页面去 CDN 拿 */", media_type="text/javascript",
                            headers={"Cache-Control": "no-store"})
        return FileResponse(f, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/api/ping")
    def ping():
        return {"service": SERVICE, "started": w.started, "streams": w.streams}

    @app.get("/api/rooms")
    def rooms(request: Request):
        from .. import runtime, webauth
        from ..transcript import other_style

        rv = w.cfg["review"]
        rd = w.cfg["hook"].get("recorder_dir") or ""
        # 「回切片工具」的链接：别的设备上打开的换成同一个主机名的审核端口
        review = webauth.sibling(request.scope, rv["port"], runtime._url(rv["host"], rv["port"]))
        return {"rooms": [Watch.public(r) for r in w.rooms()], "now": time.time(), "recorder_dir": bool(rd),
                "idle_min": w.cfg["watch"].get("idle_min") or 0, "lead": LEAD_MS / 1000,
                "review": review, "can_quit": quit_fn is not None,
                "sub": {"colors": w.cfg["subtitle"]["colors"], "other": other_style(w.cfg)["color"]},
                "dm_offset": float(w.cfg["render"]["danmaku"].get("offset", 0.0))}

    @app.get("/api/seek")
    def seek(room: str, file: str | None = None, at: float | None = None, live: int = 0):
        try:
            return w.seek(room, file=file, at=at, live=bool(live))
        except KeyError:
            raise HTTPException(404, "录播目录里没有这个房间最近录的文件") from None

    @app.get("/api/flv")
    def flv(room: str, file: str, pos: int, ts: int = 0, pace: int = 0):
        part = w.find(room, file)
        if part is None:
            raise HTTPException(404, "没有这个文件（只能看录播目录里这个房间最近录的）")
        p = part["_path"]
        if pos < 0 or not flvtail.tag_ok(p, pos):
            raise HTTPException(400, "起播位置不对，重新拖一下")
        try:
            hd = flvtail.head(p)
        except (OSError, ValueError) as e:
            raise HTTPException(400, f"读不了 {file}：{e}") from None
        from ..hook import recorder_writing

        return FlvStream(w, p, hd.flv(ts), flvtail.Tail(p, pos, hd), lambda: recorder_writing(p), bool(pace))

    def part_of(room: str, file: str) -> dict:
        part = w.find(room, file)
        if part is None:
            raise HTTPException(404, "没有这个文件（只能看录播目录里这个房间最近录的）")
        return part

    @app.get("/api/dm")
    def dm(room: str, file: str, t0: float, t1: float):
        """画面上叠的弹幕：这个文件第 t0～t1 秒（画面时间）发的普通弹幕 [[秒, 字, 颜色, 模式]]（模式 5 = 顶部，别的都滚动）。
        抽奖这类自动发的、表情弹幕（字只是表情名）不给。end：现在录到的最后一条弹幕在第几秒（之前的都齐了）；offset：默认往后推几秒。"""
        p = part_of(room, file)["_path"]
        try:
            evs, times = w.events(p)
        except OSError as e:
            raise HTTPException(400, f"读不了弹幕：{e}") from None
        items = []
        for e in evs[bisect_left(times, t0):bisect_left(times, t1)]:
            if e.get("k") != "dm" or e.get("auto") or e.get("emo") or not e.get("x"):
                continue
            items.append([round(float(e["t"]), 2), e["x"], e.get("col") or "", 5 if e.get("m") == 5 else 1])
            if len(items) >= DM_MAX:
                break
        return {"items": items, "end": times[-1] if times else 0.0, "offset": w.dm_offset(p),
                "full": len(items) >= DM_MAX}

    @app.get("/api/subs")
    def subs(room: str, file: str, t0: float, t1: float):
        """画面上叠的字幕：这个文件第 t0～t1 秒的转写句子 [{s, e, t（上屏的字）, m（成员 / 空）}]。
        has：有没有转写（没跟直播、没处理过的没有）；covered：转写到第几秒（跟直播中；转写完的是 null）。"""
        from ..transcript import display_text

        p = part_of(room, file)["_path"]
        segs, cov = w.segs(p)
        if segs is None:
            return {"has": False, "segs": [], "covered": 0}
        out = [{"s": round(x["s"], 2), "e": round(x["e"], 2), "t": display_text(x["t"]), "m": x.get("member") or ""}
               for x in segs if not x.get("deleted") and x.get("t") and x["e"] > t0 and x["s"] < t1]
        return {"has": True, "segs": out, "covered": cov}

    @app.get("/api/search")
    def search_(room: str, q: str = ""):
        return w.search(room, q)

    @app.post("/api/quit")
    def quit_():
        if quit_fn is None:
            raise HTTPException(400, "这里停不了：在运行它的命令行窗口里按 Ctrl+C")
        quit_fn()
        return {"message": "看直播服务停了；要再看，在切片工具左边导航点「看直播」"}

    return app


def serve(cfg: dict, host: str | None = None, port: int | None = None, open_browser: bool = True) -> int:
    """asoul-cut watch：在当前窗口里跑看直播服务，阻塞到退出（关窗口、Ctrl+C、页面上「停止」、设了 idle_min 时没人看那么久）。"""
    import webbrowser

    from .. import runtime
    from . import probe

    runtime.install()
    runtime.set_source("看直播")
    host = host or cfg["watch"].get("host") or "127.0.0.1"
    port = int(port or cfg["watch"]["port"])
    url = runtime._url(host, port)
    if not runtime.port_free(host, port):
        if probe(cfg, ttl=0) is not None:
            print(f"看直播服务已经在运行了：{url}/")
            if open_browser:
                webbrowser.open(f"{url}/")
            return 0
        print(f"看直播服务的端口 {port} 被别的程序占着，起不来：关掉占用它的程序，或者在 config.toml 的 [watch] 改 port")
        return 1
    w = Watch(cfg)
    server = None

    def quit_all() -> None:
        w.closing = True
        if server:
            server.should_exit = True

    app = create_app(w, quit_fn=quit_all)
    server = runtime.make_server(app, host, port)
    idle = float(cfg["watch"].get("idle_min") or 0) * 60

    def watchdog() -> None:
        deadline = time.time() + 30
        while not server.started and time.time() < deadline and not server.should_exit:
            time.sleep(0.05)
        if server.started:
            print()
            print(f"看直播服务起来了：{url}/" + (f"（没人看 {idle / 60:g} 分钟自己退出）" if idle > 0 else ""))
            from .. import webauth

            if tip := webauth.hint(cfg, host, port):
                print(tip)
            print("关掉这个窗口 = 停止看直播；读的是录播目录里正在录的文件，录播姬、切片工具都不受影响。")
            print()
            if open_browser:
                webbrowser.open(f"{url}/")
        while True:
            time.sleep(0.5)
            if server.should_exit:  # Ctrl+C 也走这里：正在发的流先自己结束
                w.closing = True
                return
            if idle > 0 and w.streams == 0 and time.time() - w.last_seen > idle:
                print(f"看直播服务 {idle / 60:g} 分钟没人看，自己退出了（再看时在切片工具左边导航点「看直播」）")
                quit_all()

    threading.Thread(target=watchdog, daemon=True, name="watch-idle").start()
    try:
        server.run()
    except (KeyboardInterrupt, SystemExit):
        pass
    print("看直播服务已停止。")
    return 0
