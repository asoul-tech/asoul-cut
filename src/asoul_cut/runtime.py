"""运行状态：日志汇总、控制台输出分流，以及把审核界面和录播姬接收端放在同一个进程里跑（asoul-cut start）。

日志
- 每条 {id, t, src, level, msg, key}：t 是时间戳（秒），src 是来源（SOURCES 里的），level 是 info / warn / err，
  key 是哪个任务（出片 / 处理录播的任务 key、跟随直播的工作目录名），不属于任务是空字符串。
- 内存里留最近 MAX 条（审核页面「运行状态」按 id 增量拉），同时每天一个文件 data/logs/YYYY-MM-DD.log（给人看），
  每次启动（每个进程）一个文件 data/logs/runs/<启动时间>-<进程号>.jsonl（一行一条，原样带来源、级别、任务 key）。
  重启以后内存里的没了：「运行状态」页日志上面的下拉框切到之前某次启动（runs / history 读 jsonl），
  或者某一天的整个日志文件（解析 YYYY-MM-DD.log，几次启动、同时开着的别的窗口都混在里面）。
- 现有代码大量用 print() / traceback.print_exc()：install() 把 sys.stdout / sys.stderr 换成分流，控制台照旧输出，
  同时按「当前来源」记进日志。当前来源放在 ContextVar 里：普通线程里就等于线程本地（各工作线程开始时 set_source），
  网页请求由 SourceMiddleware 设好（FastAPI 的同步接口在线程池里跑，ContextVar 会跟着带进去）。
- 能显式说清来源和级别的地方用 emit()（打印到控制台 + 记日志，不经过分流去猜）。

一个进程跑两个服务（serve_all）
- 接收端的 uvicorn 放后台线程，审核界面在主线程（只有主线程能接 Ctrl+C）。
- 退出（Ctrl+C、网页上点「退出程序」）时停掉两个服务，再 runner.shutdown()：正在跟的直播下次启动从断点继续。
  优雅退出（审核界面 app.state.exit，见 review/server.py）：不接新任务、排着的取消、等正在做的出片 / 处理录播做完再停；
  Ctrl+C 第一次走它（graceful_sigint），再按一次马上退。直接关窗口拦不住：跟直播没关系（能断点续跑），出片会停在半截。
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx

from .config import bypass_proxy, resolve_path

SOURCES = ("接收端", "跟随直播", "出片", "处理录播", "审核页面", "系统")
LEVELS = ("info", "warn", "err")
MAX = 5000  # 内存里留多少条
RUN_DIR = "runs"  # 每次启动一个 jsonl，在日志文件夹下面
HISTORY_MAX = 10000  # 看之前的日志时一次最多给多少条（多了只给最后的，用来源 / 任务 / 搜索缩小范围）
RUN_LIST_MAX = 100  # 下拉框里最多列多少次启动、多少天
_RUN_RE = re.compile(r"^\d{8}-\d{6}-\d+$")  # 启动的编号 = jsonl 的文件名：20261106-200510-1234
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TEXT_LINE = re.compile(r"^(\d\d):(\d\d):(\d\d) \[([^\]]*)\]( 警告| 错误)? (.*)$")  # LogBook._write 写的一行

_ERR_WORDS = ("错误", "失败", "出错", "异常", "Traceback", "Error", "Exception", "ERROR")
_WARN_WORDS = ("警告", "注意", "WARNING", "Warning")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def guess_level(msg: str, default: str = "info") -> str:
    """按内容猜级别：含「错误」「失败」「Traceback」「Error」之类 → err，含「警告」「注意」→ warn。"""
    if any(w in msg for w in _ERR_WORDS):
        return "err"
    if any(w in msg for w in _WARN_WORDS):
        return "warn"
    return default


class LineLevel:
    """逐行判断级别，认得出 Python 的 traceback：从「Traceback (most recent call last)」到最后那行异常都算 err。"""

    def __init__(self, default: str = "info"):
        self.default = default
        self.tb = False

    def __call__(self, line: str) -> str:
        if line.startswith(("Traceback (most recent call last)", "During handling of the above exception",
                            "The above exception was the direct cause")):
            self.tb = line.startswith("Traceback")
            return "err"
        if self.tb:
            if not line.startswith((" ", "\t")):  # 缩进的是调用栈，顶格的那行是异常本身，到它为止
                self.tb = False
            return "err"
        return guess_level(line, self.default)


# ---------- 当前来源 ----------

_ctx: ContextVar[tuple[str, str]] = ContextVar("asoul_log_source", default=("系统", ""))


def set_source(src: str, key: str = "") -> None:
    """这个线程（或请求）之后 print 的东西记成哪个来源、哪个任务。工作线程开始时调一次。"""
    _ctx.set((src, key))


def current() -> tuple[str, str]:
    return _ctx.get()


# ---------- 正在做的任务现在在哪一步（卡住的时候看得出卡在哪） ----------
# 队列（review/server.py 的 Jobs）开始做一个任务时 bind_job，里面的代码 progress("压片", 0.45, "1:44 / 3:52") 报现在这一步；
# 存在任务的 job["now"]：{text 这一步, frac 进度 0～1（没有是 None）, note 补充, since 这一步开始的时间, moved 进度最后一次往前走的时间}。
# 运行状态页和审核页面的任务那一行显示 now_text（不是日志的最后一行）；不在任务里（命令行、后台补预览）调 progress 什么都不做
_job: ContextVar[dict | None] = ContextVar("asoul_job", default=None)
STALL_SEC = 60.0  # 有进度的那一步（压片、量响度）这么久没往前走：任务那一行标「可能卡住了」
SLOW_SEC = 10.0  # 没有进度的那一步做了这么久：显示做了多久


def bind_job(job: dict | None):
    """这个线程之后 progress 报给哪个任务；返回 token 给 unbind_job。"""
    return _job.set(job)


def unbind_job(token) -> None:
    _job.reset(token)


def progress(text: str, frac: float | None = None, note: str = "", moved: bool = True) -> None:
    """当前任务现在在做哪一步：text 这一步叫什么（换了就算新的一步、重新计时），frac 进度 0～1，note 补充（几秒 / 几秒、几倍速）；
    moved = False：这次进度没往前走（卡住了多久从最后一次往前走算）。"""
    job = _job.get()
    if job is None:
        return
    now = time.time()
    cur = job.get("now")
    if not cur or cur.get("text") != text:
        cur = {"text": text, "since": now, "moved": now}
    cur = {**cur, "frac": None if frac is None else max(0.0, min(float(frac), 1.0)), "note": note}
    if moved:
        cur["moved"] = now
    job["now"] = cur


def stalled(job: dict, now: float | None = None) -> float:
    """正在做的任务有进度的那一步多久没往前走了（秒）；没超过 STALL_SEC、没有进度的步骤、不在做的是 0。"""
    cur = job.get("now")
    if job.get("state") != "running" or not cur or cur.get("frac") is None:
        return 0.0
    idle = (now or time.time()) - cur.get("moved", cur["since"])
    return idle if idle >= STALL_SEC else 0.0


def now_text(job: dict, now: float | None = None) -> str:
    """任务那一行显示的「现在在做什么」：压片 45%（1:44 / 3:52，N 卡编码，2.1 倍速）；
    有进度的那一步不动了加「· 2 分钟没动了，可能卡住了」，没有进度的那一步做久了加「· 已 25 秒」。不在做、没报过是空字符串。"""
    cur = job.get("now")
    if job.get("state") != "running" or not cur:
        return ""
    now = now or time.time()
    s = cur["text"]
    if cur.get("frac") is not None:
        s += f" {cur['frac'] * 100:.0f}%"
    if cur.get("note"):
        s += f"（{cur['note']}）"
    idle = stalled(job, now)
    if idle:
        s += f" · {fmt_dur(idle)}没动了，可能卡住了"
    elif cur.get("frac") is None and now - cur["since"] >= SLOW_SEC:
        s += f" · 已 {fmt_dur(now - cur['since'])}"
    return s


@contextmanager
def source(src: str, key: str = ""):
    token = _ctx.set((src, key))
    try:
        yield
    finally:
        _ctx.reset(token)


class SourceMiddleware:
    """网页请求里 print 的东西记成这个来源（审核界面 = 审核页面，接收端 = 接收端）。"""

    def __init__(self, app, src: str):
        self.app = app
        self.src = src

    async def __call__(self, scope, receive, send):
        token = _ctx.set((self.src, ""))
        try:
            await self.app(scope, receive, send)
        finally:
            _ctx.reset(token)


# ---------- 日志本 ----------

class LogBook:
    """内存环形缓冲 + 每天一个文件 + 这次启动一个 jsonl；线程安全。写文件出错只留在内存里，不能影响干活。
    run 是这次启动的编号（建日志本的时间 + 进程号）：install 调几次、换几次文件夹都还是同一个，接着往同一个 jsonl 里写。"""

    def __init__(self, maxlen: int = MAX, folder: Path | None = None):
        self.items: deque[dict] = deque(maxlen=maxlen)
        self.lock = threading.Lock()
        self.last = 0
        self.folder = folder
        self.started = time.time()
        self.run = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(self.started))}-{os.getpid()}"
        self._fh = None
        self._day = ""
        self._rfh = None

    def set_folder(self, folder: Path | None) -> None:
        with self.lock:
            self._close()
            self.folder = folder

    def _close(self) -> None:
        for fh in (self._fh, self._rfh):
            if fh:
                try:
                    fh.close()
                except OSError:
                    pass
        self._fh, self._day, self._rfh = None, "", None

    def add(self, msg, src: str | None = None, level: str | None = None, key: str | None = None) -> dict | None:
        text = _ANSI.sub("", str(msg)).rstrip()
        if not text.strip():
            return None
        cur_src, cur_key = _ctx.get()
        src = src or cur_src
        key = cur_key if key is None else key
        level = level if level in LEVELS else guess_level(text)
        now = time.time()
        with self.lock:
            self.last += 1
            e = {"id": self.last, "t": round(now, 3), "src": src, "level": level, "msg": text, "key": key or ""}
            self.items.append(e)
            self._write(e)
        return e

    def _write(self, e: dict) -> None:
        if not self.folder:
            return
        try:
            lt = time.localtime(e["t"])
            day = time.strftime("%Y-%m-%d", lt)
            if self._fh is None or day != self._day:
                self._close()
                self.folder.mkdir(parents=True, exist_ok=True)
                self._fh = open(self.folder / f"{day}.log", "a", encoding="utf-8")
                self._day = day
            tag = e["src"] + (f" {e['key']}" if e["key"] else "")
            lv = {"warn": " 警告", "err": " 错误"}.get(e["level"], "")
            body = e["msg"].replace("\n", "\n    ")
            self._fh.write(f"{time.strftime('%H:%M:%S', lt)} [{tag}]{lv} {body}\n")
            self._fh.flush()
        except Exception:  # noqa: BLE001 — 磁盘满、文件被占用：只留在内存里
            if self._fh:
                try:
                    self._fh.close()
                except OSError:
                    pass
            self._fh, self._day = None, ""
        try:  # 这次启动的 jsonl：第一行是启动信息，之后一行一条
            if self._rfh is None:
                d = self.folder / RUN_DIR
                d.mkdir(parents=True, exist_ok=True)
                f = d / f"{self.run}.jsonl"
                new = not f.exists()
                self._rfh = open(f, "a", encoding="utf-8")
                if new:
                    head = {"start": round(self.started, 3), "pid": os.getpid(), "cmd": _cmdline()}
                    self._rfh.write(json.dumps({"run": head}, ensure_ascii=False) + "\n")
            self._rfh.write(json.dumps(e, ensure_ascii=False) + "\n")
            self._rfh.flush()
        except Exception:  # noqa: BLE001
            if self._rfh:
                try:
                    self._rfh.close()
                except OSError:
                    pass
            self._rfh = None

    def since(self, after: int = 0, src: str = "", key: str = "", limit: int = 500) -> dict:
        """id 比 after 大的（按来源、任务筛），超过 limit 条只给最新的 limit 条；last = 现在最大的 id（下次从这里接着拉）。"""
        src = "" if src in ("", "全部") else src
        with self.lock:
            items = [e for e in self.items if e["id"] > after and (not src or e["src"] == src)
                     and (not key or e["key"] == key)]
            last = self.last
        return {"items": items[-limit:] if limit > 0 else items, "last": last}


LOG = LogBook()


def _cmdline() -> str:
    """启动的是哪个命令（下拉框里分得清是一起启动的 start 还是单独开的某个命令）。"""
    return " ".join(["asoul-cut", *sys.argv[1:]])


def logs_dir() -> Path:
    return LOG.folder or resolve_path("data") / "logs"


def today_file() -> Path:
    return logs_dir() / f"{time.strftime('%Y-%m-%d')}.log"


# ---------- 之前的日志（重启以后从文件读） ----------

def _run_ends(f: Path) -> tuple[dict, dict | None]:
    """jsonl 的启动信息（第一行）和最后一条（只读文件尾巴，不整个读）。"""
    last = None
    with open(f, "rb") as fh:
        try:
            head = json.loads(fh.readline().decode("utf-8", "replace")).get("run") or {}
        except (ValueError, AttributeError):
            head = {}
        size = fh.seek(0, 2)
        fh.seek(max(0, size - 65536))
        tail = fh.read().splitlines()
    for raw in reversed(tail):
        try:
            e = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:  # 正在写的那行、从中间截开的半行
            continue
        if isinstance(e, dict) and "id" in e:
            last = e
            break
    return head, last


def runs(limit: int = RUN_LIST_MAX) -> dict:
    """「运行状态」页日志上面的下拉框：之前每次启动的日志（新的在前；一条日志都没有的不列）、每天的日志文件。
    current 是这次启动的编号：页面上「这次启动」看的是内存里的，不在 runs 里列。"""
    d = logs_dir()
    out = []
    files = sorted((f for f in (d / RUN_DIR).glob("*.jsonl") if _RUN_RE.match(f.stem)), reverse=True)
    for f in files:
        if len(out) >= limit:
            break
        if f.stem == LOG.run:
            continue
        try:
            head, last = _run_ends(f)
        except OSError:
            continue
        if not last:
            continue
        out.append({"id": f.stem, "start": head.get("start") or last.get("t"), "end": last.get("t"),
                    "count": last["id"], "cmd": head.get("cmd") or "", "file": str(f)})
    days = [{"id": f.stem, "size": f.stat().st_size, "file": str(f)}
            for f in sorted(d.glob("*.log"), reverse=True) if _DAY_RE.match(f.stem)][:limit]
    return {"current": LOG.run, "runs": out, "days": days}


def _read_run(f: Path):
    with open(f, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict) and "id" in e and "msg" in e:
                yield {"id": e["id"], "t": e.get("t") or 0, "src": e.get("src") or "系统",
                       "level": e.get("level") if e.get("level") in LEVELS else "info",
                       "msg": str(e["msg"]), "key": e.get("key") or ""}


def _read_day(f: Path, day: str):
    """解析每天的日志文件（LogBook._write 的格式：「时:分:秒 [来源 任务] 警告 内容」，多行的内容后面几行缩进 4 格）。"""
    y, mo, d = (int(x) for x in day.split("-"))
    cur, n = None, 0
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            m = _TEXT_LINE.match(line)
            if m:
                if cur:
                    yield cur
                h, mi, s, tag, lv, body = m.groups()
                src, _, key = tag.partition(" ")
                n += 1
                t = time.mktime((y, mo, d, int(h), int(mi), int(s), 0, 0, -1))  # -1：夏令时让系统自己判断
                cur = {"id": n, "t": t, "src": src or "系统", "level": {" 警告": "warn", " 错误": "err"}.get(lv, "info"),
                       "msg": body, "key": key}
            elif cur and line.strip():
                cur["msg"] += "\n" + (line[4:] if line.startswith("    ") else line)
    if cur:
        yield cur


def history(run: str, src: str = "", key: str = "", q: str = "", limit: int = HISTORY_MAX) -> dict:
    """之前某次启动（run = 启动的编号）或者某一天的日志文件（run = YYYY-MM-DD）里的日志，按来源 / 任务 / 关键词筛。
    超过 limit 条只给最后的 limit 条；total 是筛完一共多少条。没有这份日志 raise LookupError。"""
    src = "" if src in ("", "全部") else src
    q = (q or "").strip().lower()
    run = run or ""
    if _RUN_RE.match(run):
        f, read = logs_dir() / RUN_DIR / f"{run}.jsonl", _read_run
    elif _DAY_RE.match(run):
        f, read = logs_dir() / f"{run}.log", lambda p: _read_day(p, run)
    else:
        raise LookupError(f"没有这份日志：{run}")
    if not f.is_file():
        raise LookupError(f"没有这份日志：{run}（可能被删了）")
    keep, total = deque(maxlen=max(1, limit)), 0
    for e in read(f):
        if (src and e["src"] != src) or (key and e["key"] != key):
            continue
        if q and q not in e["msg"].lower() and q not in e["src"].lower() and q not in e["key"].lower():
            continue
        keep.append(e)
        total += 1
    return {"items": list(keep), "total": total, "run": run, "file": str(f)}


def emit(msg: str, src: str | None = None, level: str | None = None, key: str | None = None,
         console: str | None = None) -> None:
    """显式记一条日志（来源、级别不靠猜），同时打印到控制台（console 给了就打印它，比如带时间的那种）。"""
    LOG.add(msg, src, level, key)
    out = getattr(sys.stdout, "orig", sys.stdout)  # 绕过分流，不然会记两遍
    if out is None:
        return
    try:
        print(msg if console is None else console, file=out, flush=True)
    except Exception:  # noqa: BLE001 — 控制台没了（窗口被关、pythonw）照样记日志
        pass


# ---------- 控制台分流 ----------

class _Tee:
    """替换 sys.stdout / sys.stderr：原样写到控制台，同时按行记进日志（每个线程各攒各的半行）。"""

    def __init__(self, orig, err: bool = False):
        self.orig = orig
        self.err = err
        self._local = threading.local()

    def write(self, s: str) -> int:
        if self.orig is not None:
            try:
                self.orig.write(s)
            except Exception:  # noqa: BLE001 — 控制台写不了也照记日志
                pass
        try:
            self._feed(s)
        except Exception:  # noqa: BLE001 — 记日志出错不能让 print 报错
            pass
        return len(s)

    def _feed(self, s: str) -> None:
        loc = self._local
        buf = getattr(loc, "buf", "") + s
        if "\n" not in buf:
            loc.buf = buf[-8000:]  # 没换行的进度条一直攒着也不会无限长
            return
        *lines, rest = buf.split("\n")
        loc.buf = rest[-8000:]
        if not hasattr(loc, "level"):
            loc.level = LineLevel("warn" if self.err else "info")
        for line in lines:
            line = line.rstrip("\r").rsplit("\r", 1)[-1]  # 进度条用 \r 覆盖同一行：只留最后的样子
            if line.strip():
                LOG.add(line, level=loc.level(line))

    def flush(self) -> None:
        if self.orig is not None:
            try:
                self.orig.flush()
            except Exception:  # noqa: BLE001
                pass

    def isatty(self) -> bool:
        try:
            return bool(self.orig and self.orig.isatty())
        except Exception:  # noqa: BLE001
            return False

    def writable(self) -> bool:
        return True

    @property
    def encoding(self) -> str:
        return getattr(self.orig, "encoding", None) or "utf-8"

    @property
    def errors(self) -> str:
        return getattr(self.orig, "errors", None) or "replace"

    def __getattr__(self, name):  # fileno、reconfigure、buffer 之类交给原来的
        if self.orig is None:
            raise AttributeError(name)
        return getattr(self.orig, name)


class _DropDisconnect(logging.Filter):
    """浏览器那头先断开连接（切片段、拖进度条时取消了正在加载的视频请求，刷新 / 关掉页面，回收空闲连接）时，
    Windows 上 asyncio 的 Proactor 事件循环把 ConnectionResetError / ConnectionAbortedError（WinError 10054 / 10053）
    当成没处理的异常打一大段红字，其实什么事都没有，来得又密，会把正常日志淹掉。只丢这两种，别的 asyncio 报错照常。"""

    def filter(self, record: logging.LogRecord) -> bool:
        e = record.exc_info[1] if record.exc_info else None
        return not isinstance(e, (ConnectionResetError, ConnectionAbortedError))


def quiet_disconnects() -> None:
    """给 asyncio 的 logger 挂上 _DropDisconnect（重复调用只挂一个）。"""
    lg = logging.getLogger("asyncio")
    if not any(isinstance(f, _DropDisconnect) for f in lg.filters):
        lg.addFilter(_DropDisconnect())


def install(folder: Path | None = None) -> None:
    """print / traceback 的输出也记进日志，日志文件写到 folder（默认 data/logs）。重复调用无害。
    要在建 uvicorn.Config 之前调：uvicorn 配 logging 时记下的是那一刻的 sys.stderr。"""
    quiet_disconnects()
    LOG.set_folder(folder or resolve_path("data") / "logs")
    if not isinstance(sys.stdout, _Tee):
        sys.stdout = _Tee(sys.stdout)
    if not isinstance(sys.stderr, _Tee):
        sys.stderr = _Tee(sys.stderr, err=True)


# ---------- 任务排队（审核界面的出片 / 处理录播队列、接收端的跟随队列共用） ----------

class TaskQueue:
    """排着队的任务，按顺序取；排着的能取消（remove）、能挪到最前面（first）。任务是 dict，state 由调用方改。

    cv 也给调用方用（可重入）：改任务状态、数正在跑几个都在这把锁里做，get 的 ready() 看到的才是准的。
    开始了的任务不在这里（已经被 get 拿走），所以「正在跑的停不下来」不用另外判断。"""

    def __init__(self):
        self.cv = threading.Condition()
        self.items: list[dict] = []
        self.closed = False

    def put(self, job: dict) -> None:
        with self.cv:
            self.items.append(job)
            self.cv.notify_all()

    def get(self, ready=None, on_take=None, poll: float | None = None, pick=None) -> dict | None:
        """等到有排着的、而且 ready() 为真（比如还有空位），拿走第一个；on_take(job) 在锁里调（改成「开始了」）。
        poll：隔多久自己再看一次 ready()（它依赖的配置可能被改了）。关了（close）返回 None。
        pick(job)：只拿这样的（按顺序第一个），别的先跳过。"""
        def first() -> int:
            return next((i for i, j in enumerate(self.items) if pick is None or pick(j)), -1)

        with self.cv:
            while not self.closed and not (self.items and (ready is None or ready()) and first() >= 0):
                self.cv.wait(poll)
            if self.closed:
                return None
            job = self.items.pop(first())
            if on_take:
                on_take(job)
            return job

    def index(self, job: dict) -> int:
        """排第几个（从 0 数），不在排队返回 -1。"""
        with self.cv:
            return next((i for i, j in enumerate(self.items) if j is job), -1)

    def remove(self, job: dict) -> bool:
        with self.cv:
            i = self.index(job)
            if i < 0:
                return False
            del self.items[i]
            self.cv.notify_all()
            return True

    def first(self, job: dict) -> bool:
        with self.cv:
            if not self.remove(job):
                return False
            self.items.insert(0, job)
            self.cv.notify_all()
            return True

    def wake(self) -> None:
        """有任务做完了、空出位子：叫 get 再看一次 ready()。"""
        with self.cv:
            self.cv.notify_all()

    def close(self) -> None:
        with self.cv:
            self.closed = True
            self.cv.notify_all()


# ---------- 运行状态（审核界面 /api/runtime） ----------

FOLLOW_STATES = {"queued": "排队中", "waiting": "等文件出现", "running": "跟随中", "paused": "已暂停", "done": "已完成",
                 "error": "出错", "stopped": "已停止", "cancelled": "已取消", "blocked": "等恢复"}
# 暂停的、云端服务没钱 / 失败停下的（blocked）也算没做完：一直列着，等人点「继续」
FOLLOW_ACTIVE = ("queued", "waiting", "running", "paused", "blocked")
JOB_STATES = {"queued": "排队中", "running": "进行中", "done": "完成", "error": "出错", "cancelled": "已取消"}
RECENT_SEC = 600  # 结束不到 10 分钟的任务也列出来（看得到刚才出错的）

_probe_cache: dict[str, tuple[float, object]] = {}
_probe_lock = threading.Lock()


def _cached(name: str, fn, ttl: float = 3.0):
    """探测结果缓存几秒：状态页 5 秒拉一次、每个页面的导航角标也在拉，别每次都去连。"""
    now = time.time()
    with _probe_lock:
        hit = _probe_cache.get(name)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _probe_lock:
        _probe_cache[name] = (time.time(), val)
    return val


def _local_host(host: str) -> str:
    return {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(host, host)


def _url(host: str, port: int) -> str:
    h = _local_host(host)
    return f"http://[{h}]:{port}" if ":" in h else f"http://{h}:{port}"


def _up(url: str, timeout: float = 0.8) -> bool:
    try:
        httpx.get(url, timeout=timeout, trust_env=not bypass_proxy(url))  # 走了代理的话对面没开也有 502 回来
        return True
    except httpx.HTTPError:
        return False


def probe_hook(cfg: dict) -> dict | None:
    """接收端不在这个进程里时去问它的 /api/status（短超时）；问不到 = 没在跑。"""
    h = cfg["hook"]

    def ask():
        try:
            url = _url(h["host"], h["port"])
            r = httpx.get(f"{url}/api/status", timeout=0.8, trust_env=not bypass_proxy(url))
            d = r.json() if r.status_code == 200 else None
            return d if isinstance(d, dict) and "jobs" in d else None
        except (httpx.HTTPError, ValueError):
            return None

    return _cached(f"hook:{h['host']}:{h['port']}", ask)


def hook_act(cfg: dict, key: str, action: str) -> str:
    """接收端单独开着（另一个窗口）时，运行状态页上跟随任务的按钮转给它的 /api/jobs/act。"""
    h = cfg["hook"]
    url = _url(h["host"], h["port"])
    try:
        r = httpx.post(f"{url}/api/jobs/act", json={"key": key, "action": action}, timeout=5,
                       trust_env=not bypass_proxy(url))
    except httpx.HTTPError as e:
        raise RuntimeError(f"连不上录播姬接收端：{e}") from None
    with _probe_lock:  # 下一次 /api/runtime 马上看到新状态
        _probe_cache.pop(f"hook:{h['host']}:{h['port']}", None)
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code in (404, 405):
        detail = d.get("detail")
        if not detail or detail in ("Not Found", "Method Not Allowed"):  # 单独开着的接收端版本不一样，没有这个接口
            detail = "接收端没有这个功能（和审核页面版本不一样）：重新启动接收端"
        raise LookupError(detail)
    if r.status_code != 200:
        raise ValueError(d.get("detail") or f"接收端出错（HTTP {r.status_code}）")
    return d.get("message", "")


def fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分钟"
    return f"{sec // 3600} 小时 {sec % 3600 // 60} 分"


def _ts(s) -> float | None:
    """接收端记的时间是 "%Y-%m-%d %H:%M:%S" 字符串，换成时间戳。"""
    if isinstance(s, (int, float)):
        return float(s)
    try:
        return time.mktime(time.strptime(str(s), "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return None


def _progress(line: str) -> float | None:
    m = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", line or "")
    return min(float(m.group(1)), 100.0) / 100 if m else None


def _follow_detail(tail: list[str], tag: str) -> str:
    for line in reversed(tail or []):
        line = re.sub(r"^\d\d:\d\d:\d\d\s+", "", line).strip()
        if not line or line.startswith("====="):
            continue
        return line.removeprefix(f"[{tag}]").strip()
    return ""


def _hook_service(cfg: dict, st: dict | None, same: bool) -> dict:
    h = cfg["hook"]
    webhook = f"{_url(h['host'], h['port'])}/bililive"
    out = {"id": "hook", "name": "录播姬接收端", "addr": webhook, "same_process": same, "running": st is not None,
           "recorder_dir": None, "recorder_dir_ok": False, "last_event": None}
    if st is None:
        out.update(state="bad", label="没在跑",
                   note="录播姬的通知没人接：用 start_live.cmd 启动（会和审核页面一起跑），或者单独开 asoul-cut hook")
        return out
    ev = (st.get("events") or [None])[0]
    out.update(recorder_dir=st.get("recorder_dir"), recorder_dir_ok=bool(st.get("recorder_dir_ok")), last_event=ev)
    where = "和审核页面在同一个程序里" if same else "单独开着（另一个窗口）"
    if not out["recorder_dir"]:
        out.update(state="warn", label="没设录播姬目录", note=f"{where}；收到通知也找不到文件：到「设置」里选录播姬的工作目录")
    elif not out["recorder_dir_ok"]:
        out.update(state="warn", label="目录不存在", note=f"{where}；录播姬目录不存在：{out['recorder_dir']}，到「设置」里重新选")
    else:
        last = (f"最近通知 {str(ev.get('time', ''))[-8:]} {ev.get('event_name') or ev.get('event') or ''}"
                if ev else "还没收到录播姬的通知（录播姬 设置 → Webhook V2 填上面的地址）")
        out.update(state="ok", label="运行中", note=f"{where} · {last}")
    return out


def _disk_service(cfg: dict) -> dict:
    """「磁盘空间」那张卡片：录播姬目录、工作目录所在的盘还剩多少（notify.disks；不够 [notify] min_free_gb 标红）。"""
    from . import notify

    try:
        ds = notify.disks(cfg)
    except Exception as e:  # noqa: BLE001 — 读不到也别挡状态页
        return {"id": "disk", "name": "磁盘空间", "state": "warn", "label": "读不到", "note": str(e)}
    want = cfg.get("notify", {}).get("min_free_gb", 20)
    out = {"id": "disk", "name": "磁盘空间", "disks": ds}
    if not ds:
        out.update(state="off", label="没设目录", note="「设置」里填了录播姬目录以后，这里显示它所在的盘还剩多少")
    elif any(d["low"] for d in ds):
        out.update(state="bad", label="快满了", note="；".join(notify.disk_text(d) for d in ds if d["low"])
                   + f"（不到 {want:g} GB 就提醒）。录播写满了会断：删掉不要的录播、换个盘，或者在「存储空间」里清掉能重新生成的预览和成片")
    else:
        out.update(state="ok", label="够用", note="；".join(f"{d['name']}所在的 {d['drive'] or d['path']} 还剩 {d['free_gb']:g} GB" for d in ds))
    return out


def _ollama_service(cfg: dict) -> dict:
    from .llm import ollama_models

    try:
        models = ollama_models(cfg)
    except Exception:  # noqa: BLE001 — 配置里模型名写错之类，不挡状态页
        models = []
    host = cfg["llm"]["host"]
    out = {"id": "ollama", "name": "本地模型（Ollama）", "used": bool(models), "models": models, "running": None, "addr": ""}
    if not models:
        out.update(state="off", label="没启用", note="定位、标题、封面都用云端模型，显卡留给别的事")
        return out
    out["addr"] = host
    out["running"] = _cached(f"ollama:{host}", lambda: _up(f"{host}/api/version"))
    if out["running"]:
        out.update(state="ok", label="运行中", note=f"用到 {'、'.join(models)}")
    else:
        out.update(state="bad", label="没在跑", note=f"用到 {'、'.join(models)}；start_live.cmd 启动时会另开一个 Ollama 窗口")
    return out


def snapshot(cfg: dict, hook_svc, queues: dict, started: float, describe=None) -> dict:
    """审核界面 /api/runtime 的内容：各服务的状态、正在做的事、active（正在跑 + 排队 + 等文件的任务数）。

    hook_svc：同一进程里的接收端（hook.Service），None 就去问接收端的端口；queues：{来源名: Jobs}；
    describe(key)：把任务 key 换成好认的名字（候选标题、录播名），返回空字符串就用 key。"""
    now = time.time()
    rv = cfg["review"]
    services = [{"id": "review", "name": "审核页面", "state": "ok", "label": "运行中", "addr": _url(rv["host"], rv["port"]),
                 "started": started, "uptime": round(now - started), "note": f"已运行 {fmt_dur(now - started)}"}]
    st = hook_svc.status() if hook_svc is not None else probe_hook(cfg)
    services.append(_hook_service(cfg, st, hook_svc is not None))
    services.append(_disk_service(cfg))
    services.append(_ollama_service(cfg))
    from . import outage

    try:
        outs = outage.active(cfg)
    except Exception:  # noqa: BLE001 — 读不到也别挡状态页
        outs = []

    # actions：这个任务现在能点的按钮。排着的能「先做这个」（不在最前面时）、「取消」；正在跟的直播能「暂停」
    # （follow 能断点续跑，停掉子进程不丢东西），暂停的能「继续」；出片、处理录播开始了就不打断（做完才停）
    tasks = []
    limit = (st or {}).get("limit")  # 同时最多跟几个；没给就不给按钮
    for j in (st or {}).get("jobs", []):
        state = j["state"]
        active = state in FOLLOW_ACTIVE
        ended = _ts(j.get("ended"))
        if not active and not (ended and now - ended < RECENT_SEC):
            continue
        tag = Path(j["work"]).name
        detail = j.get("error") or _follow_detail(j.get("tail"), tag)
        pos = j.get("pos")
        acts = []
        if not limit:
            pass
        elif state == "queued":
            pos = max(pos or 0, 0)
            acts = (["first"] if pos > 0 else []) + ["cancel"]
            detail = (f"前面还有 {pos} 个排着；同时最多跟 {limit} 个，有空位就开始" if pos
                      else f"已经在跟 {limit} 个了（同时最多 {limit} 个），有一个跟完就轮到它")
            if st.get("limit_why"):  # 被本地转写限成一个：说清楚为什么
                detail += f"。只能跟一个：{st['limit_why']}"
        elif state in ("waiting", "running"):
            acts = ["pause"]
        elif state == "paused":
            acts = ["resume"]
            detail = f"暂停了，点「继续」从断点接着跟（{detail}）" if detail else "暂停了，点「继续」从断点接着跟"
        elif state in ("blocked", "error"):  # 云端服务出问题停下的、出错退出的：都能从断点接着跟
            acts = ["resume"]
        tasks.append({"type": "follow", "kind": "跟随直播", "src": "跟随直播", "key": tag, "title": Path(j["src"]).name,
                      "state": state, "state_label": FOLLOW_STATES.get(state, state), "active": active,
                      "detail": detail, "created": _ts(j.get("created")), "started": _ts(j.get("started")),
                      "ended": ended, "paused": _ts(j.get("paused_at")), "progress": None, "actions": acts,
                      "pos": pos if state == "queued" else None})
    for src, q in queues.items():
        jobs = sorted(list(q.jobs.values()), key=lambda j: j["created"])
        busy = any(j["state"] == "running" for j in jobs)
        for j in jobs:
            active = j["state"] in ("queued", "running")
            if not active and not (j.get("ended") and now - j["ended"] < RECENT_SEC):
                continue
            key = j["key"]
            kind = src
            if src == "出片" and key.endswith("/topics"):
                kind = "话题时间线"
            elif src == "出片" and key.endswith("/cut"):
                kind = "成片预览"
            last = str(j["log"][-1]) if j["log"] else ""
            step = now_text(j, now)  # 正在做的报了现在在哪一步（progress）：显示它，不显示日志最后一行
            acts = []
            state_label = JOB_STATES.get(j["state"], j["state"])
            if j["state"] == "queued":
                pos = max(q.q.index(j), 0)
                acts = (["first"] if pos > 0 else []) + ["cancel"]
                if not last:
                    ahead = pos + busy
                    last = f"前面还有 {ahead} 个" if ahead else "马上开始"
            title = ""
            if describe:
                try:
                    title = describe(key) or ""
                except Exception:  # noqa: BLE001 — 只是起个好认的名字
                    title = ""
            tasks.append({"type": {"出片": "render", "处理录播": "prepare"}.get(src, src), "kind": kind,
                          "src": src, "key": key, "title": title or key.removeprefix("prepare/"), "state": j["state"],
                          "state_label": state_label, "active": active, "detail": step or last,
                          "created": j["created"], "started": j.get("started"), "ended": j.get("ended"),
                          "progress": (j["now"].get("frac") if step else _progress(last)) if j["state"] == "running" else None,
                          "stalled": round(stalled(j, now)), "actions": acts,
                          "pos": pos if j["state"] == "queued" else None})
    # 正在跑的在最上面，排着的按队伍里的顺序（挪到最前面的排上去），暂停的，最后是刚结束的
    group = {"running": 0, "waiting": 0, "queued": 1, "paused": 2}
    tasks.sort(key=lambda t: (group.get(t["state"], 3) if t["active"] else 3, t.get("pos") or 0, t["created"] or 0))
    return {"active": sum(t["active"] for t in tasks), "now": now, "services": services, "tasks": tasks,
            "alerts": {"api": [f"{o['service']}{o['kind_label']}" for o in outs]},  # 左侧导航「运行状态」上的红点
            "outages": outs,  # 云端服务没钱 / 失败（outage.active）：运行状态页顶上的红条
            # 同一场之前录好、还没处理的录播文件（接收端没开的时候录的，hook.Hook.missed）：运行状态页提示，人点「补上」才跟
            "missed": (st or {}).get("missed", []),
            "logs": {"dir": str(logs_dir()), "file": str(today_file())}, "sources": list(SOURCES)}


def open_logs() -> str:
    """在资源管理器里打开日志文件夹（只有 Windows）。"""
    d = logs_dir()
    d.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        raise RuntimeError(f"只有 Windows 上能直接打开，日志在 {d}")
    os.startfile(d)  # noqa: S606 — 只开本机的日志文件夹
    return str(d)


# ---------- 一个进程跑两个服务 ----------

def port_free(host: str, port: int) -> bool:
    import socket

    h = _local_host(host)
    fam = socket.AF_INET6 if ":" in h else socket.AF_INET
    with socket.socket(fam, socket.SOCK_STREAM) as s:
        try:
            s.bind((h, port))
            return True
        except OSError:
            return False


def make_server(app, host: str, port: int):
    import uvicorn

    # 退出时最多等 3 秒还没回完的请求（起标题这种长请求别把退出卡住）
    return uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", timeout_graceful_shutdown=3))


def graceful_sigint(server, app) -> None:
    """命令行窗口里按 Ctrl+C：有正在做的事（出片 / 处理录播）就先不接新任务、排着的取消、等它们做完再退
    （和网页上「做完正在做的再退出」一样，app.state.exit），再按一次马上退；没有要等的照旧马上退。
    别的信号（SIGTERM、关窗口时的 SIGBREAK）照 uvicorn 原来的马上退：关窗口 Windows 只给几秒，等不了。
    uvicorn 在 run() 里用 signal.signal(sig, self.handle_exit) 装处理函数，所以在 run() 之前换掉实例上的 handle_exit 就行。"""
    import signal

    orig = server.handle_exit

    def handle(sig, frame):
        ctl = getattr(app.state, "exit", None)
        if sig != signal.SIGINT or ctl is None or server.should_exit:
            return orig(sig, frame)
        if ctl["view"]()["mode"]:  # 已经在等着做完了：再按一次就不等了
            emit("又按了一次 Ctrl+C：不等了，马上退出（正在做的停在半截）", "系统", "warn")
            return orig(sig, frame)
        try:
            d = ctl["begin"]("current", "命令行窗口里按了 Ctrl+C")
        except Exception:  # noqa: BLE001 — 退不成优雅的就照原来的马上退
            return orig(sig, frame)
        if d["waiting"]:
            print(f"等正在做的 {len(d['waiting'])} 个做完再退出：{'、'.join(x['title'] for x in d['waiting'])}。"
                  "这期间不接新任务；再按一次 Ctrl+C 马上退出（正在做的会停在半截）")

    server.handle_exit = handle


def _serve_thread(server, src: str) -> None:
    set_source(src)
    try:
        server.run()
    except SystemExit:  # 端口被占时 uvicorn 打完错误就 sys.exit
        pass


def serve_all(cfg: dict, config_path: str | None = None, open_path: str = "/", on_ready=None) -> int:
    """审核界面 + 录播姬接收端在当前进程里一起跑，审核界面起来后浏览器打开 open_path；阻塞到退出。

    on_ready(info) 在两个服务都起来后调一次（launcher 打印地址），info = {"review", "hook", "hook_state"}，
    hook_state："same"（在这个进程里）/ "other"（端口上已经有单独开的接收端）/ "none"（没起来）。"""
    import webbrowser

    from . import hook as hookmod
    from .review import server as review

    install()
    rv, hk = cfg["review"], cfg["hook"]
    review_url = _url(rv["host"], rv["port"])
    hook_url = _url(hk["host"], hk["port"])
    if not port_free(rv["host"], rv["port"]):
        print(f"审核页面的端口 {rv['port']} 被别的程序占着，起不来：关掉占用它的程序，或者在 config.toml 的 [review] 改 port")
        return 1

    svc, hook_state = None, "none"
    if port_free(hk["host"], hk["port"]):
        svc = hookmod.Service(cfg, config_path)
    elif probe_hook(cfg) is not None:
        hook_state = "other"
        print(f"录播姬接收端已经单独开着（{hook_url}），这次不再起；「运行状态」页会去问它")
    else:
        print(f"注意：接收端的端口 {hk['port']} 被别的程序占着，接收端没起来，录播姬的通知收不到："
              "到「设置」里换个端口（录播姬里的 Webhook 地址也跟着改），再重新启动")

    app = review.create_app(cfg, hook_svc=svc)
    hook_server = hook_thread = None
    if svc:
        hook_server = make_server(hookmod.create_app(svc.hook, svc.runner, status_url=f"{review_url}/status"),
                                  hk["host"], hk["port"])
        hook_thread = threading.Thread(target=_serve_thread, args=(hook_server, "接收端"), daemon=True, name="hook-server")
        hook_thread.start()
        deadline = time.time() + 15
        while not hook_server.started and hook_thread.is_alive() and time.time() < deadline:
            time.sleep(0.05)
        if hook_server.started:
            hook_state = "same"
            svc.banner(review_status=f"{review_url}/status")
            svc.start()  # 起来了才续跑上次没跑完的录播，别和端口上别的接收端抢着跟
        else:
            print("接收端没起来（上面有报错），录播姬的通知收不到；审核页面照常开")
            hook_server.should_exit = True
            svc.shutdown()
            svc = app.state.hook = None

    review_server = make_server(app, rv["host"], rv["port"])
    from . import notify

    disk_stop = notify.start(cfg)  # 磁盘空间：每 30 分钟看一次，不够了写日志、发通知

    def quit_all() -> None:
        review_server.should_exit = True

    app.state.quit = quit_all
    graceful_sigint(review_server, app)  # Ctrl+C：等正在做的做完再退，再按一次马上退

    def after_ready() -> None:
        deadline = time.time() + 30
        while not review_server.started and time.time() < deadline:
            if review_server.should_exit:
                return
            time.sleep(0.05)
        if not review_server.started:
            return
        webbrowser.open(review_url + open_path)
        if on_ready:
            on_ready({"review": review_url, "hook": hook_url, "hook_state": hook_state})

    threading.Thread(target=after_ready, daemon=True, name="open-browser").start()
    set_source("审核页面")
    try:
        review_server.run()
    except KeyboardInterrupt:  # Ctrl+C：uvicorn 收完尾会把信号再抛一次
        pass
    except SystemExit:  # 端口刚被别人抢走：uvicorn 打完错误就 sys.exit
        pass
    finally:
        set_source("系统")
        print("正在停止……")
        disk_stop.set()
        if hook_server:
            hook_server.should_exit = True
            hook_thread.join(5)
        if svc:
            svc.shutdown()
        print("已停止。正在跟的直播下次启动会从断点继续。")
    return 0 if review_server.started else 1
