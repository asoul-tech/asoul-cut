"""优雅退出：不接新任务、排着的取消、等正在做的做完再退；排着的也做完再退；反悔「不退了」；马上退；Ctrl+C 第一次等、第二次马上退。
任务都是假的（等一个 Event），不出片。"""

import copy
import signal
import threading
import time

import pytest
from fastapi.testclient import TestClient

from asoul_cut import runtime
from asoul_cut.config import DEFAULTS
from asoul_cut.review.server import Closing, create_app


def _until(cond, sec=8.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "LOG", runtime.LogBook())
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    a = create_app(cfg)
    a.state.quits = []
    a.state.quit = lambda: a.state.quits.append(time.time())
    return a


def _busy(app):
    """出片队列：c01 在做（等 go），c02、c03 排着；处理录播队列：r9 在做。"""
    go = threading.Event()
    jobs, preps = app.state.queues["出片"], app.state.queues["处理录播"]
    jobs.submit("r1/c01", lambda log: go.wait(10))
    assert _until(lambda: jobs.jobs["r1/c01"]["state"] == "running")
    jobs.submit("r1/c02", lambda log: None)
    jobs.submit("r1/c03", lambda log: None)
    preps.submit("prepare/r9", lambda log: go.wait(10))
    return go, jobs, preps


def test_wait_current_then_quit(app):
    c = TestClient(app)
    go, jobs, preps = _busy(app)
    assert _until(lambda: preps.jobs["prepare/r9"]["state"] == "running")
    r = c.post("/api/runtime/quit", json={"mode": "current"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert {x["key"] for x in d["waiting"]} == {"r1/c01", "prepare/r9"} and "等 2 个做完" in d["message"]
    assert len(d["cancelled"]) == 2  # c02、c03 排着的取消了
    assert jobs.jobs["r1/c02"]["state"] == jobs.jobs["r1/c03"]["state"] == "cancelled"
    assert "退出前取消了" in jobs.jobs["r1/c02"]["log"]
    # 这期间不接新任务：队列直接拒，接口回 409
    with pytest.raises(Closing):
        jobs.submit("r1/c04", lambda log: None)
    ex = c.get("/api/runtime").json()["exiting"]
    assert ex["mode"] == "current" and len(ex["waiting"]) == 2 and ex["label"] == "做完正在做的再退出"
    time.sleep(0.8)
    assert app.state.quits == []  # 还在做，不退
    go.set()
    assert _until(lambda: app.state.quits)  # 做完自动退
    assert c.get("/api/runtime").json()["exiting"]["mode"] == "done"


def test_wait_all_and_cancel_exit(app):
    c = TestClient(app)
    go, jobs, preps = _busy(app)
    d = c.post("/api/runtime/quit", json={"mode": "all"}).json()
    assert d["cancelled"] == [] and {x["key"] for x in d["waiting"]} >= {"r1/c01", "r1/c02", "r1/c03"}
    # 接口里排任务碰上正在退出：回 409 和给人看的原因（页面 toast 出来）
    @app.get("/test-closing")
    def _closing():
        jobs.submit("r1/c04", lambda log: None)

    r = c.get("/test-closing")
    assert r.status_code == 409 and "不退了" in r.json()["detail"]
    # 反悔：接着接新任务，排着的照常做
    r = c.post("/api/runtime/quit/cancel")
    assert r.status_code == 200 and "不退了" in r.json()["message"]
    assert c.post("/api/runtime/quit/cancel").status_code == 409
    jobs.submit("r1/c05", lambda log: None)
    go.set()
    assert _until(lambda: jobs.jobs["r1/c05"]["state"] == "done")
    time.sleep(0.8)
    assert app.state.quits == []
    assert c.get("/api/runtime").json()["exiting"]["mode"] == ""


def test_nothing_running_quits_right_away(app):
    c = TestClient(app)
    d = c.post("/api/runtime/quit", json={"mode": "current"}).json()
    assert d["waiting"] == [] and "没有要等的" in d["message"]
    assert _until(lambda: app.state.quits)


def test_quit_now(app):
    c = TestClient(app)
    go, jobs, preps = _busy(app)
    d = c.post("/api/runtime/quit").json()  # 不带 body：马上退
    assert "正在退出" in d["message"]
    assert _until(lambda: app.state.quits)
    go.set()
    assert c.post("/api/runtime/quit", json={"mode": "x"}).status_code == 400
    assert c.post("/api/runtime/quit", json={"mode": "now"}, headers={"Origin": "https://evil.example"}).status_code == 403


def test_preview_stops_between_clips(app):
    """补预览不等：正在退出时做完手上这条就停，排着的直接取消（all 模式也是）。"""
    pv = app.state.queues["预览"]
    go = threading.Event()
    seen = []

    def run(log):
        for i in range(5):
            if pv.closing:
                log("正在退出：剩下的下次补")
                return
            seen.append(i)
            go.wait(5)

    pv.submit("r1/previews", run)
    assert _until(lambda: seen == [0])
    pv.submit("r2/previews", lambda log: None)
    d = TestClient(app).post("/api/runtime/quit", json={"mode": "all"}).json()
    assert any("预览" in x for x in d["cancelled"]) and pv.jobs["r2/previews"]["state"] == "cancelled"
    go.set()
    assert _until(lambda: app.state.quits)
    assert seen == [0]


def test_ctrl_c(app):
    """第一次 Ctrl+C：有正在做的就等它做完再退；再按一次交给 uvicorn 马上退。别的信号照原来的。"""

    class Srv:
        should_exit = False

        def __init__(self):
            self.calls = []

        def handle_exit(self, sig, frame):
            self.calls.append(sig)
            self.should_exit = True

    srv = Srv()
    runtime.graceful_sigint(srv, app)
    go, jobs, preps = _busy(app)
    srv.handle_exit(signal.SIGINT, None)
    assert srv.calls == [] and not srv.should_exit  # 先等
    assert app.state.exit["view"]()["mode"] == "current" and jobs.jobs["r1/c02"]["state"] == "cancelled"
    srv.handle_exit(signal.SIGINT, None)
    assert srv.calls == [signal.SIGINT] and srv.should_exit  # 再按一次马上退
    go.set()

    srv2 = Srv()
    runtime.graceful_sigint(srv2, app)
    srv2.handle_exit(signal.SIGTERM, None)
    assert srv2.calls == [signal.SIGTERM]
