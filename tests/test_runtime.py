"""运行状态：日志汇总（来源标记、写文件、增量拉）、控制台分流、审核界面的 /api/runtime 和 /api/logs、接收端合进同一进程时的跳转。"""

import copy
import io
import threading
import time

import pytest
from fastapi.testclient import TestClient

from asoul_cut import runtime
from asoul_cut.config import DEFAULTS
from asoul_cut.review.server import create_app


@pytest.fixture
def book(monkeypatch):
    """每个测试一本新的日志本（全局那本别的测试也在往里记）。"""
    b = runtime.LogBook()
    monkeypatch.setattr(runtime, "LOG", b)
    return b


def test_logbook_sources_levels_and_file(tmp_path):
    b = runtime.LogBook(folder=tmp_path / "logs")
    with runtime.source("出片", "r1/c01"):
        e = b.add("  渲染成片 63%\n")
    assert (e["src"], e["key"], e["level"], e["msg"]) == ("出片", "r1/c01", "info", "  渲染成片 63%")
    assert b.add("火山返回空结果，识别失败")["level"] == "err"
    assert b.add("注意：没有配置录播姬目录")["level"] == "warn"
    assert b.add("x", "接收端", "warn", key="")["src"] == "接收端"
    assert b.add("   ") is None  # 空行不记
    assert b.add("\x1b[33mWARNING\x1b[0m:  端口被占")["msg"] == "WARNING:  端口被占"  # 去掉颜色控制符

    got = {}

    def worker():  # 各线程各记各的来源
        runtime.set_source("跟随直播", "22637261-20261101-210003")
        got["e"] = b.add("转写到 00:05:00")

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert (got["e"]["src"], got["e"]["key"]) == ("跟随直播", "22637261-20261101-210003")
    assert b.add("别的")["src"] == "系统"  # 主线程没设过

    f = tmp_path / "logs" / f"{time.strftime('%Y-%m-%d')}.log"
    lines = f.read_text(encoding="utf-8").splitlines()
    assert "[出片 r1/c01]   渲染成片 63%" in lines[0]
    assert "[系统] 错误 火山返回空结果" in lines[1] and "[系统] 警告 注意" in lines[2]

    # 增量：after、来源、任务、条数上限（只给最新的）
    assert [x["id"] for x in b.since(after=4)["items"]] == [5, 6, 7]
    assert b.since(after=4)["last"] == 7
    assert [x["msg"] for x in b.since(src="出片")["items"]] == ["  渲染成片 63%"]
    assert b.since(src="全部")["items"] == b.since()["items"]
    assert [x["src"] for x in b.since(key="22637261-20261101-210003")["items"]] == ["跟随直播"]
    assert [x["id"] for x in b.since(limit=2)["items"]] == [6, 7]


def test_browser_disconnect_noise_dropped(caplog):
    """浏览器先断开连接时 asyncio 打的 ConnectionResetError / ConnectionAbortedError 不记；别的 asyncio 报错照记。"""
    import asyncio
    import logging

    runtime.quiet_disconnects()
    runtime.quiet_disconnects()
    assert sum(isinstance(f, runtime._DropDisconnect) for f in logging.getLogger("asyncio").filters) == 1
    loop = asyncio.new_event_loop()
    try:
        with caplog.at_level(logging.ERROR, logger="asyncio"):
            for e in (ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"), ConnectionAbortedError(10053, "x"),
                      ValueError("真出错了")):
                loop.call_exception_handler({"message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)",
                                             "exception": e})
    finally:
        loop.close()
    assert [type(r.exc_info[1]) for r in caplog.records] == [ValueError]


def test_logbook_ring_buffer():
    b = runtime.LogBook(maxlen=3)
    for i in range(5):
        b.add(f"第 {i} 条")
    assert [x["msg"] for x in b.since()["items"]] == ["第 2 条", "第 3 条", "第 4 条"] and b.last == 5


def test_history_of_earlier_runs_and_days(tmp_path, monkeypatch):
    """重启以后内存里的没了：每次启动一个 jsonl，下拉框切过去看；每天的日志文件也能整个看。"""
    folder = tmp_path / "logs"
    old = runtime.LogBook(folder=folder)
    old.run = "20261105-200000-111"  # 上一次启动（同一个进程里建的，编号手动错开）
    with runtime.source("出片", "r1/c13"):
        old.add("c13 开始出片（字幕版）")
        old.add("渲染失败：21566 号错误\n  稍后重试")
    old.add("别的", "系统")
    old._close()
    empty = folder / runtime.RUN_DIR / "20261104-100000-222.jsonl"  # 只记了启动信息、没有日志的：不列
    empty.write_text('{"run": {"start": 1, "pid": 222, "cmd": "asoul-cut review"}}\n', encoding="utf-8")
    (folder / runtime.RUN_DIR / "20261103-100000-333.jsonl").write_text("坏的\n", encoding="utf-8")

    now = runtime.LogBook(folder=folder)
    monkeypatch.setattr(runtime, "LOG", now)
    now.add("这次启动的", "系统")

    d = runtime.runs()
    assert d["current"] == now.run
    assert [r["id"] for r in d["runs"]] == ["20261105-200000-111"]  # 这次的不列（页面上「这次启动」看内存里的）
    r = d["runs"][0]
    assert r["count"] == 3 and r["cmd"].startswith("asoul-cut") and r["start"] <= r["end"]
    assert [x["id"] for x in d["days"]] == [time.strftime("%Y-%m-%d")]

    h = runtime.history("20261105-200000-111", src="出片")
    assert h["total"] == 2 and [e["key"] for e in h["items"]] == ["r1/c13"] * 2
    assert h["items"][1]["level"] == "err" and h["items"][1]["msg"].endswith("\n  稍后重试")
    assert runtime.history("20261105-200000-111", q="21566")["total"] == 1
    assert runtime.history("20261105-200000-111", key="r1/c13", src="全部")["total"] == 2
    lim = runtime.history("20261105-200000-111", limit=1)
    assert lim["total"] == 3 and [e["msg"] for e in lim["items"]] == ["别的"]  # 多了只给最后的

    # 每天的日志文件：两次启动混在里面，解析回来源、任务、级别、多行
    day = runtime.history(time.strftime("%Y-%m-%d"))
    assert [(e["src"], e["key"], e["level"]) for e in day["items"]] == [
        ("出片", "r1/c13", "info"), ("出片", "r1/c13", "err"), ("系统", "", "info"), ("系统", "", "info")]
    assert day["items"][1]["msg"] == "渲染失败：21566 号错误\n  稍后重试"
    assert abs(day["items"][0]["t"] - time.time()) < 120
    assert runtime.history(time.strftime("%Y-%m-%d"), src="出片", q="开始")["total"] == 1

    for bad in ("../secrets", "20261105-200000-999", "2026-01-01", ""):
        with pytest.raises(LookupError):
            runtime.history(bad)


def test_history_api(tmp_path, monkeypatch):
    b = runtime.LogBook(folder=tmp_path / "logs")
    b.run = "20261105-200000-111"
    b.add("c13 开始出片", "出片", key="r1/c13")
    b._close()
    monkeypatch.setattr(runtime, "LOG", runtime.LogBook(folder=tmp_path / "logs"))
    c = TestClient(create_app(_cfg(tmp_path)))
    assert [r["id"] for r in c.get("/api/logs/runs").json()["runs"]] == ["20261105-200000-111"]
    h = c.get("/api/logs/history", params={"run": "20261105-200000-111", "src": "出片"}).json()
    assert [e["msg"] for e in h["items"]] == ["c13 开始出片"] and h["total"] == 1
    assert c.get("/api/logs/history", params={"run": "..\\..\\x"}).status_code == 404


def test_tee_keeps_console_and_tags_by_thread(book):
    out, err = io.StringIO(), io.StringIO()
    tout, terr = runtime._Tee(out), runtime._Tee(err, err=True)

    def job():
        runtime.set_source("处理录播", "prepare/r1")
        print("① 转写", file=tout)
        print("  得到", 3, "个候选", file=tout)  # print 一行分好几次 write

    t = threading.Thread(target=job)
    t.start()
    t.join()
    with runtime.source("出片", "r1/c02"):
        tout.write("渲染 10%\r渲染 50%\r渲染 100%\n")  # 进度条只留最后的样子
        terr.write("Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nValueError: 坏了\n")
        terr.write("UserWarning: 小心\n")
        tout.write("没换行的半句")
    assert out.getvalue().startswith("① 转写\n  得到 3 个候选\n")  # 控制台照旧
    items = book.since()["items"]
    assert [(x["src"], x["key"], x["msg"]) for x in items[:3]] == [
        ("处理录播", "prepare/r1", "① 转写"), ("处理录播", "prepare/r1", "  得到 3 个候选"), ("出片", "r1/c02", "渲染 100%")]
    assert [x["level"] for x in items[3:6]] == ["err", "err", "err"]  # traceback 整段算错误
    assert items[6]["level"] == "warn" and items[6]["msg"] == "UserWarning: 小心"  # stderr 别的行算警告
    assert len(items) == 7  # 半句等换行再记


def test_emit_skips_tee(book, monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", runtime._Tee(out))
    runtime.emit("新建文件 → 加入跟随队列", "接收端", console="[21:00:05] 新建文件 → 加入跟随队列")
    assert out.getvalue() == "[21:00:05] 新建文件 → 加入跟随队列\n"
    assert [(x["src"], x["msg"]) for x in book.since()["items"]] == [("接收端", "新建文件 → 加入跟随队列")]  # 只记一次


class FakeHookSvc:
    """同一进程里的接收端：只要 status()。"""

    def __init__(self, tmp_path):
        self.tmp = tmp_path

    def status(self):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        return {
            "recorder_dir": str(self.tmp), "recorder_dir_ok": True, "rooms": [], "review": "",
            "jobs": [
                {"src": str(self.tmp / "录制-1-20261101-210003-嘉然.flv"), "work": str(self.tmp / "1-20261101-210003"),
                 "reason": "Webhook", "state": "running", "created": now, "started": now, "ended": None, "code": None,
                 "error": None, "tail": ["21:05:12   转写到 00:05:00  +40 句（3.1s）", ""]},
                {"src": str(self.tmp / "old.flv"), "work": str(self.tmp / "old"), "reason": "Webhook", "state": "done",
                 "created": "2026-10-01 20:00:00", "started": "2026-10-01 20:00:00", "ended": "2026-10-01 22:00:00",
                 "code": 0, "error": None, "tail": []},
            ],
            "events": [{"time": now, "event": "FileOpening", "event_name": "新建文件", "room": 1, "name": "嘉然",
                        "title": "测试", "path": "x.flv", "result": "加入跟随队列（queued）"}],
        }


def _cfg(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    return cfg


def test_runtime_api(tmp_path, book, monkeypatch):
    monkeypatch.setattr(runtime, "probe_hook", lambda cfg: None)  # 别真去问 8766（本机可能开着）
    app = create_app(_cfg(tmp_path))
    c = TestClient(app)

    d = c.get("/api/runtime").json()
    assert d["active"] == 0 and d["tasks"] == []
    svc = {s["id"]: s for s in d["services"]}
    assert list(svc) == ["review", "hook", "disk", "ollama"]
    assert svc["review"]["state"] == "ok" and svc["review"]["addr"] == "http://127.0.0.1:8765"
    assert not svc["hook"]["running"] and svc["hook"]["state"] == "bad" and svc["hook"]["addr"].endswith(":8766/bililive")
    assert not svc["ollama"]["used"] and svc["ollama"]["state"] == "off"  # 默认都用云端模型

    # 出片队列：一个在跑（日志带进度），一个排队
    go = threading.Event()

    def render(log):
        log("[c01] 渲染")
        log("渲染成片 63%")
        go.wait(5)

    jobs = app.state.queues["出片"]
    jobs.submit("r1/c01", render)
    jobs.submit("r1/c02", lambda log: log("[c02] 标题"))
    for _ in range(100):
        if jobs.jobs["r1/c01"]["state"] == "running" and len(jobs.jobs["r1/c01"]["log"]) == 2:
            break
        time.sleep(0.02)
    d = c.get("/api/runtime").json()
    assert d["active"] == 2
    t1, t2 = d["tasks"]
    assert (t1["kind"], t1["key"], t1["state"], t1["detail"], t1["progress"]) == ("出片", "r1/c01", "running", "渲染成片 63%", 0.63)
    assert t1["title"] == "r1/c01"  # 没有这场录播：describe 起不出名字就用 key
    assert (t2["state"], t2["detail"]) == ("queued", "前面还有 1 个")

    # 任务的 log 也进运行日志，带来源和任务 key
    logs = c.get("/api/logs", params={"src": "出片"}).json()
    assert [(x["key"], x["msg"]) for x in logs["items"]] == [("r1/c01", "[c01] 渲染"), ("r1/c01", "渲染成片 63%")]
    go.set()
    for _ in range(100):
        if jobs.jobs["r1/c02"]["state"] == "done":
            break
        time.sleep(0.02)
    more = c.get("/api/logs", params={"after": logs["last"], "key": "r1/c02"}).json()
    assert [x["msg"] for x in more["items"]] == ["[c02] 标题"] and more["last"] > logs["last"]
    d = c.get("/api/runtime").json()
    assert d["active"] == 0 and {t["state"] for t in d["tasks"]} == {"done"}  # 刚结束的还列着

    # 出错的任务：错误进日志，级别 err
    def boom(log):
        raise RuntimeError("渲染炸了")

    app.state.queues["处理录播"].submit("prepare/r1", boom)
    for _ in range(100):
        if app.state.queues["处理录播"].jobs["prepare/r1"]["state"] == "error":
            break
        time.sleep(0.02)
    err = c.get("/api/logs", params={"src": "处理录播"}).json()["items"]
    assert err[-1]["msg"] == "渲染炸了" and err[-1]["level"] == "err" and err[-1]["key"] == "prepare/r1"

    # 网页请求线程里记的东西来源是「审核页面」（中间件设的，带进线程池）
    @app.get("/_probe")
    def probe():
        return runtime.LOG.add("请求里打印的")

    assert c.get("/_probe").json()["src"] == "审核页面"


def test_runtime_with_hook_in_process(tmp_path, book):
    app = create_app(_cfg(tmp_path), hook_svc=FakeHookSvc(tmp_path))
    d = TestClient(app).get("/api/runtime").json()
    hook = next(s for s in d["services"] if s["id"] == "hook")
    assert hook["running"] and hook["same_process"] and hook["recorder_dir_ok"] and hook["state"] == "ok"
    assert hook["last_event"]["event"] == "FileOpening" and "新建文件" in hook["note"]
    assert d["active"] == 1 and len(d["tasks"]) == 1  # 早就结束的不列
    t = d["tasks"][0]
    assert (t["kind"], t["key"], t["state_label"], t["detail"]) == ("跟随直播", "1-20261101-210003", "跟随中", "转写到 00:05:00  +40 句（3.1s）")
    assert t["started"] and t["title"].endswith("嘉然.flv")


def test_quit_open_status_page(tmp_path, book, monkeypatch):
    monkeypatch.setattr(runtime, "probe_hook", lambda cfg: None)
    app = create_app(_cfg(tmp_path))
    c = TestClient(app)
    assert c.post("/api/runtime/quit").status_code == 400  # 不是 serve 起的：没法从网页退出
    done = threading.Event()
    app.state.quit = done.set
    # 别的网站藏个表单往这里 POST：按 Origin 挡掉
    assert c.post("/api/runtime/quit", headers={"Origin": "https://evil.example"}).status_code == 403 and not done.is_set()
    r = c.post("/api/runtime/quit", headers={"Origin": "http://testserver"})
    assert r.status_code == 200 and done.wait(3)
    assert "运行状态" in c.get("/status").text
    monkeypatch.setattr(runtime, "logs_dir", lambda: tmp_path / "logs")
    opened = []
    monkeypatch.setattr(runtime.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    assert c.post("/api/runtime/open-logs").json()["ok"] and opened == [tmp_path / "logs"]


def test_hook_root_redirects_when_combined(tmp_path):
    from asoul_cut.hook import Hook
    from asoul_cut.hook import create_app as hook_app

    class Runner:
        jobs = {}

        def positions(self):
            return {}

        def limit(self):
            return 3

    cfg = _cfg(tmp_path)
    hook = Hook(cfg, Runner(), log=lambda s: None)
    c = TestClient(hook_app(hook, Runner(), status_url="http://127.0.0.1:8765/status"), follow_redirects=False)
    r = c.get("/")
    assert r.status_code in (302, 307) and r.headers["location"] == "http://127.0.0.1:8765/status"
    assert TestClient(hook_app(hook, Runner())).get("/").text.startswith("<!doctype html>")  # 单独跑仍是 hook.html
    # 「设置」页改了录播姬目录（setup.reload 原地换 cfg），接收端马上用新的
    cfg["hook"]["recorder_dir"] = str(tmp_path)
    assert hook.recorder_dir == tmp_path and c.get("/api/status").json()["recorder_dir_ok"]



def test_cross_site_writes_blocked(tmp_path, book, monkeypatch):
    """会改东西的请求只认自己的页面：别的网站藏表单 / fetch 往 127.0.0.1 发的挡掉，命令行和测试（不带头）照常。
    用「退出程序」试：没用 serve 起的 app 放行时回 400（没法退出），被挡回 403，不会真改什么。"""
    monkeypatch.setattr(runtime, "probe_hook", lambda cfg: None)
    c = TestClient(create_app(_cfg(tmp_path)))
    for h in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
              {"Origin": "http://127.0.0.1:8790"}):  # 本机别的端口也不行
        r = c.post("/api/runtime/quit", headers=h)
        assert r.status_code == 403 and "自己的页面" in r.json()["detail"], h
    assert c.get("/api/runtime", headers={"Origin": "https://evil.example"}).status_code == 200  # 只读的不挡
    assert c.post("/api/runtime/quit").status_code == 400
    assert c.post("/api/runtime/quit", headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}).status_code == 400
