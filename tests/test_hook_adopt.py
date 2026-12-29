"""接收端比开播晚启动：
启动时录播姬正在写的文件自动接着跟；同一场之前录好、还没处理的文件只提示，人在「运行状态」页点「补上」才跟。"""

import copy
import os
import sys
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from test_tasks import FAKE, HookSvc, _until

from asoul_cut import hook as hookmod
from asoul_cut import runtime
from asoul_cut.config import DEFAULTS
from asoul_cut.hook import Hook, Runner, recorder_writing
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json, work_dir_for
from asoul_cut.stream import STREAM_END, earlier_parts

ROOM = 22625027
T0 = datetime(2026, 11, 6, 13, 0, 0).timestamp()


def _cfg(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    return cfg


def _flv(tmp_path, start_min: float, end_min: float, title="【突击day7】影之刃零", room=ROOM, size=300 * 1024):
    """录播姬格式的文件：开播后 start_min 分钟开始录、end_min 分钟最后一次写（修改时间）。"""
    t = T0 + start_min * 60
    name = datetime.fromtimestamp(t).strftime(f"录制-{room}-%Y%m%d-%H%M%S-000-{title}.flv")
    p = tmp_path / "rec" / f"{room}-乃琳Queen" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    os.utime(p, (T0 + end_min * 60, T0 + end_min * 60))
    return p


class FakeRunner:
    def __init__(self, cfg):
        self.cfg, self.jobs, self.submitted = cfg, {}, []

    def submit(self, src, reason):
        job = {"src": str(src), "state": "queued", "reason": reason}
        self.jobs[str(src)] = job
        self.submitted.append((src.name, reason))
        return job

    def act(self, key, action):
        raise LookupError(key)


@pytest.fixture
def writing(monkeypatch):
    """哪些文件录播姬还开着在写（不真去试打开）。"""
    live: set[str] = set()
    monkeypatch.setattr(hookmod, "recorder_writing", lambda p: str(p) in live)
    return live


def test_adopt_live_and_ask_for_earlier(tmp_path, writing):
    cfg = _cfg(tmp_path)
    a = _flv(tmp_path, 0, 40)  # 同一场断流重连的前两段
    b = _flv(tmp_path, 41, 70)
    c = _flv(tmp_path, 71, 90)  # 正在录
    writing.add(str(c))
    r = FakeRunner(cfg)
    h = Hook(cfg, r, log=lambda s: None)
    assert h.adopt() == [c.name]
    assert r.submitted == [(c.name, "启动时发现正在录")]  # 之前录好的不自动跟
    ka, kb = work_dir_for(cfg, a).name, work_dir_for(cfg, b).name
    assert sorted(h.missed) == sorted([ka, kb])
    assert h.missed[ka]["cur"] == c.name and h.missed[ka]["end"] - h.missed[ka]["start"] == 40 * 60
    assert h.opened[ROOM] == c
    assert [i["key"] for i in sorted(h.missed.values(), key=lambda i: i["start"])] == [ka, kb]

    # 「补上」：录完了的写 closed.json（读完就收尾，不用等没有新数据），排进跟随队列
    assert "补上了" in h.act(kb, "adopt")
    assert (work_dir_for(cfg, b) / "closed.json").exists()
    assert r.submitted[-1] == (b.name, "补上本场之前录好的") and kb not in h.missed
    # 「不用」：去掉提示、不跟
    assert "不补" in h.act(ka, "skip")
    assert not h.missed and len(r.submitted) == 2 and not work_dir_for(cfg, a).exists()
    with pytest.raises(LookupError):
        h.act(ka, "adopt")

    # 再启动一次：跟过的、在跟的不再提示、不再排
    r2 = FakeRunner(cfg)
    r2.jobs = dict(r.jobs)
    h2 = Hook(cfg, r2, log=lambda s: None)
    assert h2.adopt() == [] and r2.submitted == []
    assert list(h2.missed) == [ka]  # 点过「不用」的只记在内存里：重启以后这场还在播就再问一次


def test_nothing_recording_nothing_adopted(tmp_path, writing):
    cfg = _cfg(tmp_path)
    _flv(tmp_path, 0, 40)
    _flv(tmp_path, 41, 70)  # 都录完了（下播以后才开的程序）：不自动跟、也不提示，「处理录播」里自己挑
    r = FakeRunner(cfg)
    h = Hook(cfg, r, log=lambda s: None)
    assert h.adopt() == [] and not h.missed and not r.submitted


def test_earlier_parts_rules(tmp_path, writing):
    """和审核页面合成一场的规则一样：空了 merge_gap_sec（5 分钟）以上不算；标题变了、空了 3 分钟以上或者记过下播的算另一场；
    标题没变的空 3～5 分钟还算同一场。跟过 / 处理过的跳过，但再往前的照样找。"""
    cfg = _cfg(tmp_path)
    old = _flv(tmp_path, 0, 30, title="【3D】四季歌回")
    prev = _flv(tmp_path, 34, 60, title="【突击day7】影之刃零")  # 标题变了、空了 4 分钟：另一场
    p1 = _flv(tmp_path, 61, 80)
    p2 = _flv(tmp_path, 84, 100)  # 标题没变、空 4 分钟：同一场
    tiny = _flv(tmp_path, 100.2, 100.3, size=1000)  # 刚开就断了的小文件：同一场，但不提示
    cur = _flv(tmp_path, 100.5, 120)
    files = [old, prev, p1, p2, tiny, cur]
    assert earlier_parts(cfg, files, cur) == [prev, p1, p2, tiny]  # prev 和 p1 之间只空 1 分钟、标题一样
    assert earlier_parts(cfg, files, prev) == []  # 和 old 之间标题变了、空了 4 分钟

    # p1 跟过了（live.json）：不再提示，但更前面的 prev 照样找出来；tiny 太小不提示
    w1 = work_dir_for(cfg, p1)
    w1.mkdir(parents=True)
    save_json(w1 / "live.json", {"status": "done"})
    writing.add(str(cur))
    h = Hook(cfg, FakeRunner(cfg), log=lambda s: None)
    h.adopt()
    assert sorted(h.missed) == sorted(work_dir_for(cfg, p).name for p in (prev, p2))

    # 空了 5 分钟以上：不是同一场
    far = _flv(tmp_path, 200, 220)
    assert earlier_parts(cfg, files + [far], far) == []


def test_earlier_parts_stream_ended(tmp_path):
    """标题变了、只空 1 分钟：没记过下播算同一场（中途改标题又断流重连），记过下播算另一场。"""
    cfg = _cfg(tmp_path)
    x = _flv(tmp_path, 0, 10, title="【3D】四季歌回")
    y = _flv(tmp_path, 11, 20, title="【突击day7】影之刃零")
    assert earlier_parts(cfg, [x, y], y) == [x]
    w = work_dir_for(cfg, x)
    w.mkdir(parents=True)
    save_json(w / STREAM_END, {"at": T0 + 10 * 60})
    assert earlier_parts(cfg, [x, y], y) == []


def test_file_opening_also_asks(tmp_path, writing):
    """程序在断流重连的空当里启动（那一刻没有在写的文件）：下一个「新建文件」通知到了时一样找出前面没处理的。"""
    cfg = _cfg(tmp_path)
    a = _flv(tmp_path, 0, 40)
    rel = f"{ROOM}-乃琳Queen/" + datetime.fromtimestamp(T0 + 41 * 60).strftime(f"录制-{ROOM}-%Y%m%d-%H%M%S-000-【突击day7】影之刃零.flv")
    r = FakeRunner(cfg)
    h = Hook(cfg, r, log=lambda s: None)
    assert h.adopt() == [] and not h.missed
    res = h.handle({"EventType": "FileOpening", "EventId": "x1", "EventData": {"RoomId": ROOM, "RelativePath": rel}})
    assert "之前录好的 1 个文件还没处理" in res
    assert list(h.missed) == [work_dir_for(cfg, a).name] and [n for n, _ in r.submitted] == [rel.split("/")[1]]
    # 同一个再来一次（下一个文件）不重复提示
    h.handle({"EventType": "FileOpening", "EventId": "x2", "EventData": {"RoomId": ROOM, "RelativePath": rel}})
    assert len(h.missed) == 1


@pytest.fixture
def book(monkeypatch):
    b = runtime.LogBook()
    monkeypatch.setattr(runtime, "LOG", b)
    return b


def test_runtime_page_buttons(tmp_path, book, writing):
    """审核界面 /api/runtime 带 missed，「补上」「不用」走 /api/runtime/task（src 跟随直播，action adopt / skip）。"""
    cfg = _cfg(tmp_path)
    a = _flv(tmp_path, 0, 40)
    b = _flv(tmp_path, 41, 70)
    c = _flv(tmp_path, 71, 90)
    writing.add(str(c))
    r = Runner(cfg, None, lambda s: None)
    r.command = lambda src: [sys.executable, "-c", FAKE]
    svc = HookSvc(r)
    try:
        svc.hook.adopt()
        c_ = TestClient(create_app(cfg, hook_svc=svc))
        d = c_.get("/api/runtime").json()
        assert [i["src"] for i in d["missed"]] == [str(a), str(b)]
        ka = work_dir_for(cfg, a).name
        post = lambda **body: c_.post("/api/runtime/task", json=body)  # noqa: E731
        assert post(src="跟随直播", key=ka, action="adopt").json()["ok"]
        assert _until(lambda: str(a) in r.jobs)
        assert post(src="跟随直播", key=work_dir_for(cfg, b).name, action="skip").json()["ok"]
        assert c_.get("/api/runtime").json()["missed"] == []
        assert post(src="跟随直播", key=ka, action="skip").status_code == 404
        assert c_.post("/api/runtime/task", json={"src": "跟随直播", "key": ka, "action": "adopt"},
                       headers={"Origin": "https://evil.example"}).status_code == 403
    finally:
        r.shutdown()


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 能试出别的程序开没开着文件写")
def test_recorder_writing_probe(tmp_path):
    p = tmp_path / "录制中.flv"
    p.write_bytes(b"\0" * 10)
    old = time.time() - 3600
    os.utime(p, (old, old))
    assert not recorder_writing(p)
    with open(p, "ab"):  # 别的程序开着写（录播姬是 FileShare.Read）
        assert recorder_writing(p)
    assert not recorder_writing(p)
    assert os.path.getmtime(p) == pytest.approx(old)  # 试的时候没改文件
    assert not recorder_writing(tmp_path / "没有这个文件.flv")
