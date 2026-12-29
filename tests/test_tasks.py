"""「正在做的事」上的按钮：排着的挪到最前面 / 取消，正在跟的直播暂停 / 继续，
出片这些开始了不打断；跟随直播云端转写时同时跟几个（follow_limit）。跟随用假的 follow 子进程（python -c 睡着），不转写、不花钱。"""

import copy
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from asoul_cut import runtime
from asoul_cut.config import DEFAULTS
from asoul_cut.hook import Hook, Runner, follow_limit, follow_limit_why, status_of
from asoul_cut.hook import create_app as hook_app
from asoul_cut.review.server import Jobs, create_app


def _cfg(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    return cfg


def _until(cond, sec=10.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def book(monkeypatch):
    b = runtime.LogBook()
    monkeypatch.setattr(runtime, "LOG", b)
    return b


def test_task_queue_order_first_remove():
    q = runtime.TaskQueue()
    a, b, c = {"k": "a"}, {"k": "b"}, {"k": "c"}
    for j in (a, b, c):
        q.put(j)
    assert [q.index(j) for j in (a, b, c)] == [0, 1, 2]
    assert q.first(c) and q.index(c) == 0 and q.index(a) == 1
    assert q.remove(b) and q.index(b) == -1 and not q.remove(b) and not q.first(b)
    # ready() 不成立时不拿；on_take 在锁里调
    got = []
    t = threading.Thread(target=lambda: got.append(q.get(ready=lambda: bool(got) or ready[0], poll=0.05,
                                                         on_take=lambda j: j.update(taken=True))))
    ready = [False]
    t.start()
    time.sleep(0.15)
    assert not got
    ready[0] = True
    q.wake()
    t.join(3)
    assert got == [c] and c["taken"]
    q.close()
    assert q.get() is None


def test_jobs_cancel_and_first(book):
    jobs = Jobs("出片")
    go = threading.Event()
    ran = []

    def blocker(log):
        ran.append("a")
        go.wait(5)

    jobs.submit("r/a", blocker)
    assert _until(lambda: jobs.jobs["r/a"]["state"] == "running")
    for k in ("b", "c", "d"):
        jobs.submit(f"r/{k}", lambda log, k=k: ran.append(k))
    # 正在做的不打断
    with pytest.raises(ValueError, match="停不下来"):
        jobs.act("r/a", "cancel")
    with pytest.raises(ValueError, match="只有跟随直播"):
        jobs.act("r/b", "pause")
    with pytest.raises(LookupError):
        jobs.act("r/x", "cancel")
    assert "最前面" in jobs.act("r/d", "first")
    assert "取消" in jobs.act("r/b", "cancel")
    b = jobs.jobs["r/b"]
    assert b["state"] == "cancelled" and b["ended"] and b["log"] == ["在「运行状态」里取消了"]
    with pytest.raises(ValueError, match="不在排队"):
        jobs.act("r/b", "cancel")
    go.set()
    assert _until(lambda: jobs.jobs["r/c"]["state"] == "done")
    assert ran == ["a", "d", "c"]  # b 取消了没做；d 插到了 c 前面
    assert any("取消了" in x["msg"] and x["key"] == "r/b" for x in book.since()["items"])
    # 取消的能重新提交（同一个 key 新开一个任务）
    jobs.submit("r/b", lambda log: ran.append("b2"))
    assert _until(lambda: jobs.jobs["r/b"]["state"] == "done") and ran[-1] == "b2"


def test_follow_limit():
    cfg = copy.deepcopy(DEFAULTS)
    assert cfg["asr"]["backend"] == "volcengine" and follow_limit(cfg) == 3
    cfg["hook"]["max_jobs"] = 1
    assert follow_limit(cfg) == 1
    cfg["hook"]["max_jobs"] = "x"
    assert follow_limit(cfg) == 3
    cfg["hook"]["max_jobs"] = 5
    cfg["asr"]["volcengine"]["fallback"] = "qwen3"  # 云端失败时本地兜底：可能占显存，只跑一个
    assert follow_limit(cfg) == 1
    cfg["asr"]["volcengine"]["fallback"] = ""
    cfg["asr"]["backend"] = "qwen3"
    assert follow_limit(cfg) == 1


def test_follow_limit_why():
    """被本地转写限成一个时，排队提示说清楚为什么。"""
    cfg = copy.deepcopy(DEFAULTS)
    assert follow_limit_why(cfg) == ""
    cfg["hook"]["max_jobs"] = 1  # 自己设成一个的：不是本地转写的事
    assert follow_limit_why(cfg) == ""
    cfg["asr"]["volcengine"]["fallback"] = "qwen3"
    assert "fallback" in follow_limit_why(cfg) and "去掉" in follow_limit_why(cfg)
    cfg["asr"]["backend"] = "qwen3"
    assert "asr.backend = qwen3" in follow_limit_why(cfg)


def test_queue_detail_says_why(tmp_path, book):
    """配了本地兜底：日志和运行状态页的排队说明里写原因；没配的不写。"""
    r, logs = _runner(tmp_path, limit=3)
    r.cfg["asr"]["volcengine"]["fallback"] = "qwen3"
    try:
        app = create_app(r.cfg, hook_svc=HookSvc(r))
        ja, jb = r.submit(_flv(tmp_path, 0), "Webhook"), r.submit(_flv(tmp_path, 1), "Webhook")
        assert _until(lambda: ja["state"] == "running")
        assert any("同时最多 1 个" in x and "fallback" in x for x in logs)
        st = status_of(Hook(r.cfg, r, log=lambda s: None), r)
        assert st["limit"] == 1 and "fallback" in st["limit_why"]
        fol = [t for t in TestClient(app).get("/api/runtime").json()["tasks"] if t["type"] == "follow"]
        assert fol[1]["state"] == "queued" and "只能跟一个" in fol[1]["detail"] and "fallback" in fol[1]["detail"]
        # 去掉兜底（设置重读后原地换 cfg）：位子变成 3 个，排着的马上开始，说明里也不再写
        r.cfg["asr"]["volcengine"]["fallback"] = ""
        r.q.wake()
        assert _until(lambda: jb["state"] == "running", 8)
        assert status_of(Hook(r.cfg, r, log=lambda s: None), r)["limit_why"] == ""
    finally:
        r.shutdown()


# 假的 follow：打一行进度就睡着，等着被暂停 / 退出时结束
FAKE = "import sys, time; print('[x] 转写到 00:00:05  +3 句', flush=True); time.sleep(60)"


def _runner(tmp_path, limit=2):
    cfg = _cfg(tmp_path)
    cfg["hook"]["max_jobs"] = limit
    logs = []
    r = Runner(cfg, None, logs.append)
    r.command = lambda src: [sys.executable, "-c", FAKE]
    return r, logs


def _flv(tmp_path, n):
    p = tmp_path / "rec" / f"录制-1-20261101-21000{n}-嘉然.flv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * (300 * 1024))  # wait_for_file 要至少 256 KB
    return p


def test_runner_parallel_pause_resume(tmp_path, book):
    r, logs = _runner(tmp_path, limit=2)
    try:
        a, b, c, d = (_flv(tmp_path, i) for i in range(4))
        ja, jb = r.submit(a, "Webhook"), r.submit(b, "Webhook")
        assert _until(lambda: ja["state"] == "running" and jb["state"] == "running")  # 两个同时跟
        jc, jd = r.submit(c, "Webhook"), r.submit(d, "Webhook")
        assert any("已经在跟 2 个（同时最多 2 个）" in x for x in logs)
        time.sleep(0.2)
        assert jc["state"] == jd["state"] == "queued" and r.busy() == 2
        st = status_of(Hook(r.cfg, r, log=lambda s: None), r)
        assert st["limit"] == 2 and {j["src"]: j["pos"] for j in st["jobs"]}[str(d)] == 1
        tag = lambda p: r.jobs[str(p)]["work"].split("\\")[-1].split("/")[-1]  # noqa: E731

        # 排着的：挪到最前面、取消；正在跟的不能取消
        assert "最前面" in r.act(tag(d), "first") and r.positions() == {str(d): 0, str(c): 1}
        assert "取消" in r.act(tag(c), "cancel") and jc["state"] == "cancelled"
        with pytest.raises(ValueError, match="暂停"):
            r.act(tag(a), "cancel")
        with pytest.raises(ValueError, match="没暂停"):
            r.act(tag(a), "resume")
        with pytest.raises(LookupError):
            r.act("没有这个", "pause")

        # 暂停 a：子进程停掉、位子让给 d；follow.log 记一笔
        assert "暂停" in r.act(tag(a), "pause")
        assert _until(lambda: ja["state"] == "paused" and jd["state"] == "running")
        assert ja["paused_at"] and "pause" not in ja and str(a) not in r.procs
        assert "在「运行状态」里暂停" in (tmp_path / "work" / tag(a) / "follow.log").read_text(encoding="utf-8")
        with pytest.raises(ValueError, match="没在跟"):
            r.act(tag(a), "pause")
        # 暂停的再收到同一个文件的事件不重开
        assert r.submit(a, "Webhook") is ja and ja["state"] == "paused"

        # 继续：重新排上，等有空位（b 暂停）就接着跟
        assert "继续" in r.act(tag(a), "resume") and ja["state"] == "queued"
        time.sleep(0.2)
        assert ja["state"] == "queued"
        r.act(tag(b), "pause")
        assert _until(lambda: ja["state"] == "running" and jb["state"] == "paused")
        assert ja["reason"] == "继续"
    finally:
        r.shutdown()
    assert _until(lambda: ja["state"] == "stopped" and jd["state"] == "stopped")
    assert jb["state"] == "paused"  # 退出时暂停的不变（下次启动 live.json 还是 running 的会自动接着跟）


def test_runner_limit_follows_config(tmp_path, book):
    """设置页改了 max_jobs（原地换 cfg）：调度隔几秒再看一次，不用重启。"""
    r, _ = _runner(tmp_path, limit=1)
    try:
        ja, jb = r.submit(_flv(tmp_path, 0), "Webhook"), r.submit(_flv(tmp_path, 1), "Webhook")
        assert _until(lambda: ja["state"] == "running")
        time.sleep(0.2)
        assert jb["state"] == "queued"
        r.cfg["hook"]["max_jobs"] = 2
        r.q.wake()
        assert _until(lambda: jb["state"] == "running", 8)
    finally:
        r.shutdown()


class HookSvc:
    """同一进程里的接收端：真的 Runner + Hook。"""

    def __init__(self, runner):
        self.runner = runner
        self.hook = Hook(runner.cfg, runner, log=lambda s: None)

    def status(self):
        return status_of(self.hook, self.runner)


def test_runtime_task_api(tmp_path, book, monkeypatch):
    r, _ = _runner(tmp_path, limit=1)
    try:
        app = create_app(r.cfg, hook_svc=HookSvc(r))
        c = TestClient(app)
        ja, jb = r.submit(_flv(tmp_path, 0), "Webhook"), r.submit(_flv(tmp_path, 1), "Webhook")
        assert _until(lambda: ja["state"] == "running")
        d = c.get("/api/runtime").json()
        fol = [t for t in d["tasks"] if t["type"] == "follow"]
        assert [(t["state"], t["actions"]) for t in fol] == [("running", ["pause"]), ("queued", ["cancel"])]
        assert "同时最多 1 个" in fol[1]["detail"]

        # 出片队列：一个在跑（没有按钮），两个排着
        go = threading.Event()
        jobs = app.state.queues["出片"]
        jobs.submit("r1/c01", lambda log: go.wait(5))
        assert _until(lambda: jobs.jobs["r1/c01"]["state"] == "running")
        jobs.submit("r1/c02", lambda log: None)
        jobs.submit("r1/c03", lambda log: None)
        d = c.get("/api/runtime").json()
        ren = {t["key"]: t for t in d["tasks"] if t["src"] == "出片"}
        assert ren["r1/c01"]["actions"] == [] and ren["r1/c02"]["actions"] == ["cancel"]
        assert ren["r1/c03"]["actions"] == ["first", "cancel"] and ren["r1/c03"]["detail"] == "前面还有 2 个"

        post = lambda **b: c.post("/api/runtime/task", json=b)  # noqa: E731
        assert post(src="出片", key="r1/c03", action="first").json()["ok"]
        d = c.get("/api/runtime").json()
        order = [t["key"] for t in d["tasks"] if t["src"] == "出片"]
        assert order == ["r1/c01", "r1/c03", "r1/c02"]  # 排着的按队伍里的顺序列
        assert post(src="出片", key="r1/c01", action="cancel").status_code == 409  # 开始了不打断
        assert post(src="出片", key="r1/c09", action="cancel").status_code == 404
        assert post(src="没有", key="x", action="cancel").status_code == 404
        assert post(src="出片", key="r1/c02", action="cancel").json()["ok"]
        assert jobs.jobs["r1/c02"]["state"] == "cancelled"
        go.set()

        # 跟随直播：同一进程直接调 Runner
        tb = next(t for t in fol if t["state"] == "queued")["key"]
        ta = next(t for t in fol if t["state"] == "running")["key"]
        assert post(src="跟随直播", key=ta, action="pause").json()["ok"]
        assert _until(lambda: ja["state"] == "paused" and jb["state"] == "running")
        d = c.get("/api/runtime").json()
        pa = next(t for t in d["tasks"] if t["key"] == ta)
        assert pa["actions"] == ["resume"] and pa["paused"] and pa["active"] and "继续" in pa["detail"]
        assert post(src="跟随直播", key=tb, action="cancel").status_code == 409  # 已经在跟了
        # 别的网站发的挡掉
        assert c.post("/api/runtime/task", json={"src": "跟随直播", "key": ta, "action": "resume"},
                      headers={"Origin": "https://evil.example"}).status_code == 403
        assert ja["state"] == "paused"
    finally:
        r.shutdown()


def test_hook_act_endpoint_and_forward(tmp_path, book, monkeypatch):
    """接收端单独开着时：审核界面把按钮转给接收端的 /api/jobs/act；浏览器直接发过去的（带 Origin）不收。"""
    r, _ = _runner(tmp_path, limit=1)
    try:
        hc = TestClient(hook_app(Hook(r.cfg, r, log=lambda s: None), r))
        ja, jb = r.submit(_flv(tmp_path, 0), "Webhook"), r.submit(_flv(tmp_path, 1), "Webhook")
        assert _until(lambda: ja["state"] == "running")
        key = r.jobs[str(_flv(tmp_path, 1))]["work"].replace("\\", "/").split("/")[-1]
        assert hc.post("/api/jobs/act", json={"key": key, "action": "cancel"},
                       headers={"Origin": "http://127.0.0.1:8765"}).status_code == 403
        assert hc.post("/api/jobs/act", json={"key": key, "action": "pause"}).status_code == 409
        assert hc.post("/api/jobs/act", json={"key": "无", "action": "pause"}).status_code == 404

        # 审核界面这边：没有同一进程的接收端，转给接收端的端口（这里把 httpx.post 接到 TestClient 上）
        sent = []

        def fake_post(url, json, timeout, **kw):
            sent.append((url, json))
            return hc.post("/api/jobs/act", json=json)

        monkeypatch.setattr(runtime.httpx, "post", fake_post)
        monkeypatch.setattr(runtime, "probe_hook", lambda cfg: None)
        c = TestClient(create_app(r.cfg))
        res = c.post("/api/runtime/task", json={"src": "跟随直播", "key": key, "action": "cancel"})
        assert res.status_code == 200 and "取消了排队的" in res.json()["message"] and jb["state"] == "cancelled"
        assert sent[0][0].endswith(":8766/api/jobs/act")
        assert c.post("/api/runtime/task", json={"src": "跟随直播", "key": key, "action": "cancel"}).status_code == 409

        # 老版本的接收端没有这个接口
        def old_hook(url, json, timeout, **kw):
            return hc.post("/api/没有这个接口", json=json)

        monkeypatch.setattr(runtime.httpx, "post", old_hook)
        res = c.post("/api/runtime/task", json={"src": "跟随直播", "key": key, "action": "pause"})
        assert res.status_code == 404 and "重新启动接收端" in res.json()["detail"]
    finally:
        r.shutdown()


def test_old_hook_status_has_no_buttons(tmp_path, book):
    """老版本接收端的 /api/status 没有 limit / pos：照常列出来，只是不给按钮。"""
    class Old:
        def status(self):
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            return {"recorder_dir": None, "recorder_dir_ok": False, "rooms": [], "review": "", "events": [],
                    "jobs": [{"src": str(tmp_path / "a.flv"), "work": str(tmp_path / "a"), "reason": "Webhook",
                              "state": s, "created": now, "started": now, "ended": None, "code": None, "error": None,
                              "tail": []} for s in ("running", "queued")]}

    d = TestClient(create_app(_cfg(tmp_path), hook_svc=Old())).get("/api/runtime").json()
    assert [t["actions"] for t in d["tasks"]] == [[], []]
