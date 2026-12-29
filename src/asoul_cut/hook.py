"""录播姬 Webhook 接收端：录播姬一开始写新文件就自动启动实时模式，文件写完就通知它立刻收尾。

录播姬 设置 → Webhook V2 填 http://127.0.0.1:8766/bililive（地址见配置的 [hook]）。
事件格式见录播姬源码 BililiveRecorder.Core/SimpleWebhook：
  {"EventType": "FileOpening", "EventId": "...", "EventTimestamp": "...",
   "EventData": {"RoomId": 22625027, "Name": "...", "Title": "...", "SessionId": "...",
                 "RelativePath": "22625027-乃琳Queen/录制-....flv", ...}}

要点（都来自录播姬源码）：
- 只给相对录播姬工作目录的路径（RelativePath），完整路径要用 hook.recorder_dir 拼
- FileOpening 在文件真正创建之前就发出，收到时文件可能还不存在，要等它出现
- 一场直播可能有好几个文件（断流重连、分段、直播流编码变化都会新开文件），每个文件单独跟随
- 云端转写时同时最多跟 [hook] max_jobs 个文件（默认 3）；本地转写显存只够一个，同一时间只跑一个（follow_limit）。
  多出来的排队，轮到时从文件开头追上来；审核界面「运行状态」里排着的能挪到最前面、取消，正在跟的能暂停 / 继续（Runner.act）
- 接收端重启时，把 live.json 里还是 running 的录播接着跑（follow 自己会从断点继续）
- asoul-cut start（start_live.cmd）时和审核界面在同一个进程里跑（runtime.serve_all），GET / 跳到审核界面的「运行状态」页；
  asoul-cut hook 单独跑时仍用 hook.html
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import outage, runtime, stream
from .config import ROOT, resolve_path
from .session import _NAME_RE, load_json, rec_id_for, rec_start, save_json, work_dir_for
from .stream import STREAM_END

EVENT_NAMES = {
    "SessionStarted": "录制开始",
    "SessionEnded": "录制结束",
    "FileOpening": "新建文件",
    "FileClosed": "文件写完",
    "StreamStarted": "开播",
    "StreamEnded": "下播",
}


def _tail(path: Path, n: int = 3) -> list[str]:
    """follow.log 的最后几行（状态页显示进度）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [x for x in lines if x.strip()][-n:]


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Logger:
    """打印到控制台，同时追加到 data/hook.log，并记进运行日志（来源「接收端」，审核页面「运行状态」里看）。"""

    def __init__(self, path: Path | None = None, src: str = "接收端"):
        self.path = path
        self.src = src
        self.lock = threading.Lock()
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)  # data/ 不进仓库，新克隆时可能还没有

    def __call__(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self.lock:
            runtime.emit(msg, self.src, console=line)
            if self.path:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(f"{_now()} {msg}\n")


def wait_for_file(path: Path, timeout: float = 120, min_bytes: int = 256 * 1024) -> bool:
    """等录播姬把文件建出来并写进一些数据（ffprobe 要能读到音视频头）。超时但文件已存在也算成功。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and path.stat().st_size >= min_bytes:
            return True
        time.sleep(0.5)
    return path.exists()


ACTIVE_SEC = 120  # 试不出录播姬开没开着文件时（不是 Windows）：这么多秒内改过的算还在写
MIN_PART_BYTES = 256 * 1024  # 比这还小的录播（刚开就断了）不提示补


def recorder_writing(path: Path) -> bool:
    """录播姬是不是还开着这个文件在写。Windows：录播姬写的时候只许别人读（FileShare.Read），这边用「只读、不许别人写」打开试一下，
    被拒（共享冲突）就是还有人开着写；这样打开不改文件，马上关掉。别的系统看最近 ACTIVE_SEC 秒有没有改过。"""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)  # GENERIC_READ、FILE_SHARE_READ、OPEN_EXISTING
        if h != wintypes.HANDLE(-1).value:
            k32.CloseHandle(h)
            return False
        if ctypes.get_last_error() == 32:  # ERROR_SHARING_VIOLATION
            return True
        # 别的错（文件不在了、没权限）：退回去看修改时间
    try:
        return time.time() - path.stat().st_mtime < ACTIVE_SEC
    except OSError:
        return False


def follow_limit(cfg: dict) -> int:
    """同时最多跟几个录播文件。本地转写（asr.backend 是本地模型，或者云端失败时用本地兜底）显存只够一个；
    云端转写不占显存，按 [hook] max_jobs：同一场断流重连、几个房间同时开播时，新文件不用等前一个收尾。"""
    a = cfg["asr"]
    if a["backend"] != "volcengine" or a.get("volcengine", {}).get("fallback"):
        return 1
    try:
        return max(1, int(cfg["hook"].get("max_jobs", 3)))
    except (TypeError, ValueError):
        return 3


def follow_limit_why(cfg: dict) -> str:
    """为什么只能同时跟一个（给排队提示用）；没有被本地转写限成一个时是空串。"""
    a = cfg["asr"]
    if a["backend"] != "volcengine":
        return f"转写用的本地模型（asr.backend = {a['backend']}），显存只够跟一个"
    if a.get("volcengine", {}).get("fallback"):
        return ("配了火山失败时用本地模型兜底（[asr.volcengine] fallback），显存只够跟一个；"
                "要同时跟几个就去掉这一行")
    return ""


class Runner:
    """跑 follow 子进程：同时最多 follow_limit 个，多的排队。运行状态页上能把排着的挪到最前面、取消，
    正在跟的能暂停（停掉子进程；转写到哪、问过哪些窗口 follow 都存着），点「继续」重新排上、从断点接着跟。

    用子进程而不是线程：模型显存随进程退出彻底释放；接收端被关掉时子进程一起结束，下次从断点续跑。
    暂停的只记在内存里：程序重启时它的 live.json 还是 running，会和别的没跑完的一样自动接着跟。
    """

    def __init__(self, cfg: dict, config_path: str | None, log):
        self.cfg = cfg
        self.config_path = config_path
        self.log = log
        self.q = runtime.TaskQueue()  # 排着的；它的 cv 也管 jobs 的状态和 procs
        self.jobs: dict[str, dict] = {}
        self.procs: dict[str, subprocess.Popen] = {}
        self.stopping = False
        threading.Thread(target=self._dispatch, daemon=True).start()

    @property
    def idle_sec(self) -> float:  # 每次都读 cfg：设置页改了马上生效
        return self.cfg["hook"]["idle_sec"]

    def limit(self) -> int:
        return follow_limit(self.cfg)

    def busy(self) -> int:
        """正在跟（含等文件出现）的有几个。"""
        with self.q.cv:
            return sum(j["state"] in ("waiting", "running") for j in self.jobs.values())

    def submit(self, src: Path, reason: str) -> dict:
        key = str(src)
        with self.q.cv:
            job = self.jobs.get(key)
            if job and job["state"] in runtime.FOLLOW_ACTIVE:
                return job
            job = {
                "src": key, "work": str(work_dir_for(self.cfg, src)), "reason": reason, "state": "queued",
                "created": _now(), "started": None, "ended": None, "code": None, "error": None,
            }
            self.jobs[key] = job
            busy, ahead, limit = self.busy(), len(self.q.items), self.limit()
            self.q.put(job)
        if busy >= limit:
            more = f"，前面还有 {ahead} 个排着" if ahead else ""
            why = follow_limit_why(self.cfg) if limit == 1 else ""
            self.log(f"  排队：已经在跟 {busy} 个（同时最多 {limit} 个）{more}；"
                     + (f"只能跟一个是因为{why}；" if why else "")
                     + "急的话在「运行状态」里把它挪到最前面，或者暂停正在跟的")
        return job

    def resume_unfinished(self) -> None:
        """接收端重启时，把上次没跑完的录播重新排上（follow 会从断点继续）。因为云端服务没钱 / 失败停下的（blocked）
        不自动接着跟，列成「等恢复」，等人在运行状态页点「继续」。"""
        root = resolve_path(self.cfg["paths"]["work_dir"])
        for p in sorted(root.glob("*/live.json"), key=lambda p: p.stat().st_mtime):
            try:
                st = load_json(p)
            except (OSError, ValueError):
                st = self._rebuild_live(p)  # 原来读坏了直接跳过、又被当成处理过：不续跑也不提示
                if st is None:
                    continue
            src = Path(st.get("src", ""))
            if st.get("status") == "running" and src.is_file():
                self.log(f"发现上次没跑完的录播，排队续跑：{src.name}")
                self.submit(src, "续跑")
            elif st.get("status") == "blocked" and src.is_file():
                with self.q.cv:
                    job = {"src": str(src), "work": str(work_dir_for(self.cfg, src)), "reason": "续跑", "created": _now(),
                           "started": None, "ended": _now(), "code": outage.BLOCKED_EXIT}
                    self._blocked(job, st.get("blocked") or {})
                    self.jobs[str(src)] = job

    def _rebuild_live(self, p: Path) -> dict | None:
        """live.json 读不了（断电时没写完）：转写还在就重写一份「没跑完」的，按转写接着跟（问过哪些选片窗口丢了，要重新问一遍）；
        转写也读不了的说一声怎么办（运行状态页「可能出了什么问题」里也会列出来，health.py）。"""
        work = p.parent
        try:
            src = load_json(work / "meta.json")["source"]
            if (work / "transcript.json").exists():
                load_json(work / "transcript.json")
        except (OSError, ValueError, KeyError, TypeError):
            self.log(f"[{work.name}] 跟直播的进度（live.json）和转写都读不了（断电时没写完？）：在审核页面「转写」里「重新转写」，"
                     "或者在「处理录播」里重新处理这个录播")
            return None
        if not Path(src).is_file():
            return None
        st = {"src": src, "status": "running", "updated": _now(), "done_windows": [], "raw": [], "rebuilt": _now()}
        save_json(p, st)
        self.log(f"[{work.name}] 跟直播的进度（live.json）读不了（断电时没写完？），按已有的转写接着跟：选片的窗口要重新问一遍")
        return st

    def _blocked(self, job: dict, info: dict) -> None:
        """记成「等恢复」：云端服务没钱 / 失败，follow 存好断点退出了（live.json 的 blocked 记着哪家、什么问题、停在哪）。"""
        prov, kind = info.get("provider", ""), info.get("kind", "")
        job.update(state="blocked", blocked=info,
                   error=f"{outage.service(prov)}{outage.KINDS.get(kind, '出问题')}，{info.get('where') or '停下了'}；"
                         f"{outage.help_text(kind, prov)}，弄好后点「{outage.BUTTON.get(kind, '继续')}」从断点接着跟")

    def resume_blocked(self, provider: str | None = None) -> list[str]:
        """把因为云端服务停下的（provider 给了就只要这家的）重新排上，返回录播文件名。运行状态页「已充值，继续」用。"""
        names = []
        with self.q.cv:
            for job in self.jobs.values():
                if job["state"] == "blocked" and (provider is None or (job.get("blocked") or {}).get("provider") == provider):
                    job.update(state="queued", reason="继续", created=_now(), ended=None, code=None, error=None)
                    job.pop("blocked", None)
                    self.q.put(job)
                    names.append(Path(job["src"]).name)
        for n in names:
            self.log(f"继续 {n}：重新排上了，从断点接着跟")
        return names

    def positions(self) -> dict[str, int]:
        """排着的各是第几个（从 0 数），key 是 src。"""
        with self.q.cv:
            return {j["src"]: i for i, j in enumerate(self.q.items)}

    def _find(self, key: str) -> dict:
        """运行状态页传来的 key 是工作目录名。"""
        for j in self.jobs.values():
            if Path(j["work"]).name == key:
                return j
        raise LookupError("没有这个跟随任务（可能已经结束了，或者接收端重启过）")

    def act(self, key: str, action: str) -> str:
        """运行状态页上的按钮：first 挪到最前面、cancel 取消排着的、pause 暂停正在跟的、resume 继续暂停了的。
        做不了 raise（LookupError 没有这个任务，ValueError 现在不能这么做）。"""
        proc = None
        with self.q.cv:
            job = self._find(key)
            st, name = job["state"], Path(job["src"]).name
            if action in ("first", "cancel"):
                if st != "queued" or self.q.index(job) < 0:
                    raise ValueError("已经开始跟了，要停下来用「暂停」" if st in ("waiting", "running") else "它已经不在排队了")
                if action == "first":
                    self.q.first(job)
                    msg = f"把 {name} 挪到最前面了：有空位就先跟它"
                else:
                    self.q.remove(job)
                    job.update(state="cancelled", ended=_now())
                    half = (Path(job["work"]) / "live.json").exists()
                    msg = (f"取消了排队的 {name}：这次不跟了；它之前跟到一半，下次启动程序会自动接着跟" if half
                           else f"取消了排队的 {name}：这次不跟了，之后要切片在审核页面「处理录播」里选它")
            elif action == "pause":
                if st not in ("waiting", "running"):
                    raise ValueError("它没在跟，不用暂停")
                job["pause"] = True
                proc = self.procs.get(job["src"])
                msg = f"暂停 {name}：转写到哪、问过哪些窗口都记着，点「继续」从断点接着跟"
            elif action == "resume":  # 暂停的、云端服务出问题停下的（blocked）、出错退出的，都是从断点接着跟
                if st not in ("paused", "blocked", "error"):
                    raise ValueError("它没暂停，也没停下")
                job.update(state="queued", reason="继续", created=_now(), ended=None, code=None, error=None)
                job.pop("paused_at", None)
                self.q.put(job)
                msg = f"继续 {name}：重新排上了，有空位就从断点接着跟"
            else:
                raise ValueError(f"不认识的操作：{action}")
        if proc is not None and proc.poll() is None:
            proc.terminate()  # 读输出的线程看到子进程退出，按 job["pause"] 记成暂停
        with runtime.source("接收端", Path(job["work"]).name):
            self.log(msg)
        return msg

    def _dispatch(self):
        """有排着的、而且正在跟的不到 limit 个，就开一个线程去跟。limit 跟着配置变（设置页改了，隔几秒再看一次）。"""
        while True:
            job = self.q.get(ready=lambda: self.busy() < self.limit(), on_take=lambda j: j.update(state="waiting"),
                             poll=5)
            if job is None:
                return
            threading.Thread(target=self._job, args=(job,), daemon=True).start()

    def _job(self, job: dict) -> None:
        runtime.set_source("跟随直播", Path(job["work"]).name)  # 这个任务的日志都带上工作目录名
        try:
            self._run(job)
        except Exception as e:  # noqa: BLE001 — 一个任务出错不能把接收端带崩
            job["state"] = "error"
            job["error"] = str(e)
            job["ended"] = _now()
            self.log(f"任务出错：{Path(job['src']).name}：{e}")
        finally:
            self.q.wake()  # 空出一个位子

    def command(self, src: Path) -> list[str]:
        cmd = [sys.executable, "-m", "asoul_cut"]
        if self.config_path:
            cmd += ["--config", self.config_path]
        return cmd + ["follow", str(src), "--idle", str(self.idle_sec)]

    def _paused(self, job: dict) -> None:
        with self.q.cv:
            job.pop("pause", None)
            job.update(state="paused", paused_at=_now(), ended=None)
        self.log(f"已暂停 [{Path(job['work']).name}]：点「继续」从断点接着跟")

    def _run(self, job: dict) -> None:
        src, work = Path(job["src"]), Path(job["work"])
        if not wait_for_file(src):
            raise RuntimeError("等了 2 分钟文件还没出现，检查 hook.recorder_dir 是否和录播姬的工作目录一致")
        if job.get("pause"):  # 等文件的时候点了暂停
            self._paused(job)
            return
        work.mkdir(parents=True, exist_ok=True)
        env = os.environ | {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
        tag = work.name
        with open(work / "follow.log", "a", encoding="utf-8") as logf:
            logf.write(f"\n===== {_now()} 由 Webhook 接收端启动（{job['reason']}）=====\n")
            proc = subprocess.Popen(
                self.command(src), cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            with self.q.cv:
                self.procs[job["src"]] = proc
                job["state"], job["started"] = "running", _now()
                stop = job.get("pause") or self.stopping
            if stop:  # 刚开起来就点了暂停 / 正在退出
                proc.terminate()
            self.log(f"开始跟随 [{tag}] {src.name}")
            level = runtime.LineLevel()  # 子进程的 traceback 整段算错误
            for line in proc.stdout:  # 子进程输出同时写 follow.log（每行带时间，方便事后对照直播进度）、运行日志、控制台
                logf.write(f"{time.strftime('%H:%M:%S')} {line}")
                logf.flush()
                line = line.rstrip()
                if not line.strip():
                    continue
                runtime.emit(line.strip(), "跟随直播", level(line), tag,
                             console=line if line.startswith(f"[{tag}]") else f"  [{tag}] {line}")
            code = proc.wait()
            with self.q.cv:
                self.procs.pop(job["src"], None)
            if job.get("pause") and not self.stopping:
                logf.write(f"===== {_now()} 在「运行状态」里暂停，点「继续」从断点接着跟 =====\n")
        job["code"], job["ended"] = code, _now()
        if self.stopping:
            job["state"] = "stopped"
            return
        if job.get("pause"):
            self._paused(job)
            return
        if code == outage.BLOCKED_EXIT:  # 云端服务没钱 / 失败：断点存好了，等人点「继续」
            try:
                info = load_json(work / "live.json").get("blocked") or {}
            except (OSError, ValueError):
                info = {}
            with self.q.cv:
                self._blocked(job, info)
            self.log(f"跟随停下了 [{tag}]：{job['error']}")
            return
        job["state"] = "done" if code == 0 else "error"
        if code == 0:
            self.log(f"跟随结束 [{tag}]，候选已生成，打开审核界面查看")
        else:
            job["error"] = f"follow 退出码 {code}，详见 {work / 'follow.log'}"
            self.log(f"跟随异常退出 [{tag}]：{job['error']}")

    def shutdown(self) -> None:
        self.stopping = True
        self.q.close()
        with self.q.cv:
            procs = [p for p in self.procs.values() if p.poll() is None]
        if procs:
            self.log(f"停止正在跟的 {len(procs)} 个任务（下次启动接收端会从断点继续）")
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()


ADOPT_EVERY = 300.0  # 接收端开着时每隔这么多秒看一眼录播姬目录有没有漏跟的正在录的文件


class Hook:
    """解析录播姬 Webhook V2 事件：FileOpening → 排队跟随；FileClosed → 写 closed.json 通知收尾；其余只记录。"""

    def __init__(self, cfg: dict, runner, log=print):
        self.cfg = cfg
        self.runner = runner
        self.log = log
        self.seen: deque[str] = deque(maxlen=500)
        self.events: deque[dict] = deque(maxlen=100)
        self.opened: dict[int, Path] = {}  # 每个房间最近新建的录播文件（下播时记到它的工作目录里）
        # 同一场之前录好、还没处理过的文件（接收端没开的时候录的）：只提示，人在「运行状态」页点「补上」才跟（占转写费用和 CPU）
        # {工作目录名: {key, src, room, name, title, start, end, bytes, cur}}，只在内存里：点了「不用」、重启以后还在播的再提示一次
        self.missed: dict[str, dict] = {}
        self.skipped: set[str] = set()  # 点了「不用」的：开着时每 5 分钟看一眼录播姬目录（ADOPT_EVERY）不再提示，重启以后再问
        self.lock = threading.Lock()

    # 每次都读 cfg：和审核界面在同一个进程里时，「设置」页改了录播姬目录马上生效（setup.reload 原地换 cfg）
    @property
    def recorder_dir(self) -> Path | None:
        rd = self.cfg["hook"]["recorder_dir"]
        return resolve_path(rd) if rd else None

    @property
    def rooms(self) -> set[int]:
        return {int(r) for r in self.cfg["hook"]["rooms"]}

    def handle(self, ev: dict) -> str:
        eid = ev.get("EventId")
        if eid and eid in self.seen:  # 录播姬发送失败会重试，同一个事件可能来两次
            return "重复事件，已忽略"
        if eid:
            self.seen.append(eid)
        typ = ev.get("EventType")
        d = ev.get("EventData") or {}
        if typ is None:
            result = "不是 Webhook V2 格式：请把地址填在录播姬设置里的「Webhook V2」一栏"
        else:
            try:
                result = self._dispatch(typ, d)
            except Exception:
                # 处理出错（比如写不进工作目录）：这个事件不算收过，录播姬重试过来照样处理
                if eid and eid in self.seen:
                    self.seen.remove(eid)
                raise
        name = EVENT_NAMES.get(typ, typ or "未知事件")
        self.events.appendleft({
            "time": _now(), "event": typ, "room": d.get("RoomId"), "name": d.get("Name"),
            "title": d.get("Title"), "path": d.get("RelativePath"), "result": result,
        })
        who = f"{d.get('RoomId', '')} {d.get('Name', '')}「{d.get('Title', '')}」" if d else ""
        self.log(f"{name} {who} → {result}")
        return result

    def _stream_ended(self, d: dict) -> str:
        """下播：记到这个房间正在录的文件的工作目录（stream.STREAM_END），审核界面靠它把之后接着开的一场分开。
        接收端中途重启过、不知道正在录哪个文件时，用这个房间最近开始、不晚于现在的那个工作目录。"""
        room = d.get("RoomId")
        if room is None:
            return "已记录"
        now = time.time()
        src = self.opened.get(room)
        work = work_dir_for(self.cfg, src) if src else None
        if work is None or not work.is_dir():
            root = resolve_path(self.cfg["paths"]["work_dir"])
            dirs = [(rec_start(w.name, {}), w) for w in root.glob(f"{room}-*") if w.is_dir()]
            dirs = [x for x in dirs if 0 < x[0] <= now]
            work = max(dirs, key=lambda x: x[0])[1] if dirs else None
        if work is None:
            return "已记录"
        try:
            save_json(work / STREAM_END, {"at": now, "time": _now(), "title": d.get("Title")})
        except OSError as e:
            return f"已记录（下播时间没写进 {work.name}：{e}）"
        return f"已记录，记到 {work.name}（之后再开播算新的一场）"

    def _dispatch(self, typ: str, d: dict) -> str:
        if typ == "StreamEnded":
            return self._stream_ended(d)
        if typ not in ("FileOpening", "FileClosed"):
            return "已记录"
        room = d.get("RoomId")
        if self.rooms and room not in self.rooms:
            return "房间不在 hook.rooms 里，忽略"
        rel = d.get("RelativePath")
        if not rel:
            return "事件里没有 RelativePath，忽略"
        if self.recorder_dir is None:
            return "没有配置 hook.recorder_dir（录播姬工作目录），找不到文件"
        src = (self.recorder_dir / rel).resolve()
        if src.suffix.lower() != ".flv":
            return f"不是 FLV 文件（{src.suffix}），忽略"
        if typ == "FileOpening":
            self.opened[room] = src
            job = self.runner.submit(src, "Webhook")
            more = self._find_missed(src)
            note = f"；同一场之前录好的 {len(more)} 个文件还没处理，在「运行状态」里确认要不要补" if more else ""
            return f"加入跟随队列（{job['state']}）：{src}{note}"
        work = work_dir_for(self.cfg, src)
        work.mkdir(parents=True, exist_ok=True)
        save_json(work / "closed.json", {
            "file_size": d.get("FileSize"), "duration": d.get("Duration"), "received": _now(),
        })
        # 跟直播先前 idle_sec 秒没等到新数据、当成录完收了尾（硬盘 / 网络卡住），录播姬之后又往这个文件写了一大段：接着跟后面的
        from .follow import grown_after_idle

        more = grown_after_idle(self.cfg, work, src, d.get("Duration"))
        if more:
            job = self.runner.submit(src, "录制卡住后又写了一段")
            return f"已通知实时任务收尾；之前当成录完了、后来又录了 {more:.0f} 秒，接着跟（{job['state']}）"
        return "已通知实时任务收尾"

    # ---------- 接收端没开的时候录的：正在录的接着跟，同一场之前录好的提示人确认 ----------

    def _room_files(self) -> dict[int, list[Path]]:
        """录播姬目录里每个房间的 FLV（文件名是录播姬默认格式的才认，按 hook.rooms 筛）。"""
        out: dict[int, list[Path]] = {}
        rd = self.recorder_dir
        if rd is None or not rd.is_dir():
            return out
        for p in rd.glob("*/*.flv"):
            m = _NAME_RE.match(p.stem)
            if not m:
                continue
            room = int(m[1])
            if self.rooms and room not in self.rooms:
                continue
            out.setdefault(room, []).append(p)
        return out

    def _handled(self, src: Path) -> bool:
        """这个录播已经在跟 / 跟过 / 处理过（有 live.json：没跑完的由 resume_unfinished 续跑；有候选：处理录播做过）。"""
        if str(src) in self.runner.jobs:
            return True
        work = work_dir_for(self.cfg, src)
        return (work / "live.json").exists() or (work / "candidates.json").exists()

    def _find_missed(self, cur: Path, files: list[Path] | None = None) -> list[dict]:
        """cur 那一场之前录好、还没处理过的文件记进 missed（不跟，等人确认），返回这次新记的。"""
        m = _NAME_RE.match(cur.stem)
        if not m:
            return []
        if files is None:
            files = self._room_files().get(int(m[1]), [])
        new = []
        for p in stream.earlier_parts(self.cfg, files, cur):
            key = work_dir_for(self.cfg, p).name
            if key in self.missed or key in self.skipped or self._handled(p) or recorder_writing(p):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size < MIN_PART_BYTES:
                continue
            pm = _NAME_RE.match(p.stem)
            start = rec_start(key, {})
            item = {"key": key, "src": str(p), "room": int(pm[1]), "name": p.parent.name.split("-", 1)[-1],
                    "title": stream.file_title(p), "start": start, "end": st.st_mtime, "bytes": st.st_size,
                    "cur": cur.name, "found": _now()}
            with self.lock:
                self.missed[key] = item
            new.append(item)
        if new:
            mins = sum(max(i["end"] - i["start"], 0) for i in new) / 60
            self.log(f"同一场之前录好、还没处理的 {len(new)} 个文件（约 {mins:.0f} 分钟）：{'、'.join(Path(i['src']).name for i in new)}；"
                     "补上要从头转写、选片（花云端转写的钱、占 CPU），在「运行状态」页点「补上」才做")
        return new

    def adopt(self) -> list[str]:
        """接收端启动时：录播姬正在写、却没收到「新建文件」通知的文件（接收端没开的时候开播 / 断流重连的）直接接着跟，
        同一场之前录好、还没处理的记进 missed 等人确认。返回接着跟的文件名。"""
        started = []
        for room, files in self._room_files().items():
            live = sorted((p for p in files if recorder_writing(p)), key=lambda p: rec_start(rec_id_for(p), {}))
            if not live:
                continue
            self.opened.setdefault(room, live[-1])
            for p in live:
                if self._handled(p):
                    continue
                self.log(f"录播姬正在录、没收到通知的文件，接着跟：{p.name}")
                self.runner.submit(p, "启动时发现正在录")
                started.append(p.name)
            self._find_missed(live[-1], files)
        return started

    def act(self, key: str, action: str) -> str:
        """「运行状态」页上的按钮：同一场之前录好的文件「补上」（adopt）/「不用」（skip）；体检里「跟直播提前收尾了」的「接着跟」
        （continue，key 是工作目录名，health.py）；别的交给 Runner.act（跟随任务的按钮）。"""
        if action == "continue":
            from .follow import grown_after_idle

            work = resolve_path(self.cfg["paths"]["work_dir"]) / key
            try:
                src = Path(load_json(work / "meta.json")["source"])
            except (OSError, ValueError, KeyError) as e:
                raise LookupError(f"找不到这个录播：{key}") from e
            if not src.is_file():
                raise LookupError(f"录播文件不在了：{src}")
            if not grown_after_idle(self.cfg, work, src):
                raise ValueError("这个录播后面没有新录的了（或者已经在接着跟）")
            job = self.runner.submit(src, "录制卡住后又写了一段")
            self.log(f"接着跟：{src.name}（{runtime.FOLLOW_STATES.get(job['state'], job['state'])}）")
            return f"接着跟：{src.name}"
        if action not in ("adopt", "skip"):
            return self.runner.act(key, action)
        with self.lock:
            item = self.missed.pop(key, None)
        if item is None:
            raise LookupError("这个文件已经不在待补的列表里了")
        src = Path(item["src"])
        if action == "skip":
            self.skipped.add(key)
            self.log(f"不补：{src.name}")
            return f"不补了：{src.name}"
        if not src.is_file():
            raise LookupError(f"录播文件不在了：{src}")
        work = work_dir_for(self.cfg, src)
        work.mkdir(parents=True, exist_ok=True)
        if not recorder_writing(src) and not (work / "closed.json").exists():  # 早就录完了：读完就收尾，不用等没有新数据
            save_json(work / "closed.json", {"received": _now(), "note": "接收端补的：录播姬已经不在写这个文件"})
        job = self.runner.submit(src, "补上本场之前录好的")
        self.log(f"补上：{src.name}（{runtime.FOLLOW_STATES.get(job['state'], job['state'])}）")
        return f"补上了：{src.name}"


def status_of(hook: Hook, runner: Runner) -> dict:
    """接收端的状态（/api/status，审核界面「运行状态」页也用）：录播姬目录、跟随任务（带 follow.log 最后几行；
    排着的带 pos = 排第几个）、同时最多跟几个（limit）、最近收到的通知。"""
    jobs = sorted(list(runner.jobs.values()), key=lambda j: j["created"], reverse=True)
    pos = runner.positions()
    rv = hook.cfg["review"]
    rd = hook.recorder_dir
    return {
        "recorder_dir": str(rd) if rd else None,
        "recorder_dir_ok": bool(rd and rd.is_dir()),
        "rooms": sorted(hook.rooms),
        "review": f"http://{rv['host']}:{rv['port']}/",
        "jobs": [{**j, "pos": pos.get(j["src"]), "tail": _tail(Path(j["work"]) / "follow.log")} for j in jobs],
        "limit": runner.limit(),
        "limit_why": follow_limit_why(hook.cfg) if runner.limit() == 1 else "",
        "events": [{**e, "event_name": EVENT_NAMES.get(e["event"], e["event"])} for e in list(hook.events)],
        "missed": sorted(list(hook.missed.values()), key=lambda i: i["start"]),
    }


def create_app(hook: Hook, runner: Runner, status_url: str | None = None) -> FastAPI:
    """status_url：和审核界面在同一个进程里跑时，GET / 跳到审核界面的「运行状态」页，不再用单独的 hook.html。"""
    app = FastAPI(title="asoul-cut hook")
    app.add_middleware(runtime.SourceMiddleware, src="接收端")

    @app.post("/")
    @app.post("/bililive")
    def receive(ev: dict = Body(...)):
        return {"ok": True, "result": hook.handle(ev)}

    page = (Path(__file__).parent / "hook.html").read_text(encoding="utf-8")

    @app.get("/", response_class=HTMLResponse)
    def index():
        """状态页：这个服务是干什么的、录播姬怎么配、正在跟哪场直播、最近收到的通知。"""
        if status_url:
            return RedirectResponse(status_url)
        return page

    @app.get("/api/status")
    def status():
        return status_of(hook, runner)

    @app.post("/api/jobs/act")
    def job_act(request: Request, body: dict = Body(...)):
        """审核界面「运行状态」页上跟随任务的按钮（接收端单独开着时由审核界面转过来）：
        {"key": 工作目录名, "action": first / cancel / pause / resume，同一场之前录好的文件 adopt（补上）/ skip（不用）}。只收程序之间直接发的：
        浏览器发的都带 Origin（别的网站藏个表单也能往 127.0.0.1 发），一律不收。"""
        if request.headers.get("origin") is not None or request.headers.get("sec-fetch-site") not in (None, "none"):
            raise HTTPException(403, "只能在审核页面的「运行状态」里操作")
        try:
            return {"ok": True, "message": hook.act(str(body.get("key", "")), str(body.get("action", "")))}
        except LookupError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    return app


class Service:
    """接收端用到的全部对象（Logger、Runner、Hook）。asoul-cut hook 单独跑、asoul-cut start 和审核界面放在
    同一个进程里跑（runtime.serve_all）都用它：先建对象，端口起来了再 start()。"""

    def __init__(self, cfg: dict, config_path: str | None = None, host: str | None = None, port: int | None = None):
        h = cfg["hook"]
        self.cfg = cfg
        self.host = host or h["host"]
        self.port = port or h["port"]
        self.log = Logger(resolve_path("data") / "hook.log")
        self.runner = Runner(cfg, config_path, self.log)
        self.hook = Hook(cfg, self.runner, self.log)
        self.heartbeat: threading.Event | None = None
        self.room_watch: threading.Event | None = None

    def banner(self, review_status: str | None = None) -> None:
        """启动时打印的说明。review_status：和审核界面在一起时，状态看审核界面的「运行状态」页。"""
        hook = self.hook
        with runtime.source("接收端"):
            print(f"录播姬 Webhook 接收端：http://{self.host}:{self.port}/bililive")
            if review_status:
                print("  录播姬 设置 → Webhook V2 填上面这个地址；收到的通知、跟随任务在审核页面的「运行状态」里看")
                print(f"  {review_status}")
            else:
                print("  录播姬 设置 → Webhook V2 填上面这个地址；浏览器打开下面的地址看状态和最近收到的事件")
                print(f"  http://{self.host}:{self.port}/")
            if hook.recorder_dir is None:
                print("  警告：没有配置 hook.recorder_dir（录播姬工作目录），收到事件也找不到文件")
            elif not hook.recorder_dir.is_dir():
                print(f"  警告：hook.recorder_dir 不存在：{hook.recorder_dir}")
            else:
                print(f"  录播姬工作目录：{hook.recorder_dir}")
            print(f"  跟随的房间：{'、'.join(map(str, sorted(hook.rooms))) or '全部'}")

    def start(self) -> None:
        runner = self.runner
        with runtime.source("接收端"):
            runner.resume_unfinished()
            self.hook.adopt()  # 接收端没开的时候开播的：正在录的接着跟，之前录好的等人确认

        # 开着的时候也每隔几分钟看一眼录播姬目录：录播姬的「新建文件」通知没收到（发送失败、网络抖了一下、接收端刚好在重启），
        # 正在写的文件照样接着跟
        def rescan() -> None:
            while not self._stop_scan.wait(ADOPT_EVERY):
                try:
                    with runtime.source("接收端"):
                        self.hook.adopt()
                except Exception as e:  # noqa: BLE001 — 看不了录播姬目录别让线程死掉
                    self.log(f"  看录播姬目录出错：{e}")

        self._stop_scan = threading.Event()
        threading.Thread(target=rescan, daemon=True, name="adopt-scan").start()

    def status(self) -> dict:
        return status_of(self.hook, self.runner)

    def shutdown(self) -> None:
        if self.heartbeat:
            self.heartbeat.set()
        if self.room_watch:
            self.room_watch.set()
        self.runner.shutdown()


def serve(cfg: dict, config_path: str | None = None, host: str | None = None, port: int | None = None) -> None:
    import uvicorn

    runtime.install()  # print 的东西也记进 data/logs
    svc = Service(cfg, config_path, host, port)
    svc.banner()
    svc.start()
    runtime.set_source("接收端")
    try:
        uvicorn.run(create_app(svc.hook, svc.runner), host=svc.host, port=svc.port, log_level="warning")
    finally:
        svc.shutdown()
