"""看直播（asoul_cut/watch）：从录播文件任意位置起播、追着正在写的文件读、往回看接下一个文件、浏览器断开就停。

断开、按播放速度发要真的起一个 uvicorn（TestClient 模拟不了中途断开）。
"""

from __future__ import annotations

import copy
import random
import socket
import threading
import time
from datetime import datetime
from urllib.parse import quote_plus

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from asoul_cut.config import DEFAULTS
from flv_writer import FlvWriter, TagReader, kind, tag_ts
from asoul_cut.watch import flvtail
from asoul_cut.watch import service as wsvc
from asoul_cut.watch.service import Watch, create_app

MEDIA = ("key", "v", "a")
ROOM = "22632424"


def mk(typ: int, ts: int, data: bytes) -> bytes:
    return bytes([typ]) + len(data).to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF]) + b"\0\0\0" + data


VHDR = mk(9, 0, b"\x17\x00\x00\x00\x00\x01\x64\x00\x28\xff\xe1" + bytes(range(20)))
AHDR = mk(8, 0, b"\xaf\x00\x12\x10")


def frames(sec: float, rng: random.Random) -> list[bytes]:
    """每 40 毫秒一帧视频（每 2 秒一个关键帧）、每 23 毫秒一帧音频，按时间排好。"""
    out = []
    for i in range(int(sec * 25)):
        key = i % 50 == 0
        body = (b"\x17\x01" if key else b"\x27\x01") + b"\0\0\0" + rng.randbytes(60_000 if key else rng.randint(3000, 15000))
        out.append((i * 40, 0, mk(9, i * 40, body)))
    for j in range(int(sec * 1000 / 23)):
        out.append((j * 23, 1, mk(8, j * 23, b"\xaf\x01" + rng.randbytes(300))))
    out.sort(key=lambda x: (x[0], x[1]))
    return [t for _, _, t in out]


def write_flv(path, sec: float, seed: int = 0) -> None:
    w = FlvWriter(path, time.time(), log=lambda *_: None, note_meta=False)
    w.tag(VHDR)
    w.tag(AHDR)
    for t in frames(sec, random.Random(seed)):
        w.tag(t)
    w.close()


def tags_of(data: bytes) -> list[tuple[int, bytes]]:
    """老老实实从头解析：[(位置, tag 不带 PreviousTagSize)]。"""
    off = int.from_bytes(data[5:9], "big") + 4
    out = []
    while off + 15 <= len(data):
        size = int.from_bytes(data[off + 1:off + 4], "big")
        if off + 15 + size > len(data):
            break
        out.append((off, data[off:off + 11 + size]))
        off += 15 + size
    return out


@pytest.fixture()
def rec60(tmp_path):
    p = tmp_path / "rec60.flv"
    write_flv(p, 60)
    return p


def test_head_locate_last(rec60, tmp_path):
    data = rec60.read_bytes()
    tags = tags_of(data)
    assert len(data) > 3 * flvtail.BISECT_STOP  # 真的走到二分
    hd = flvtail.head(rec60)
    assert hd.vhdr[11:] == VHDR[11:] and hd.ahdr[11:] == AHDR[11:]
    keys = [(p, tag_ts(t)) for p, t in tags if kind(t) == "key"]
    for target in (0, 1000, 2000, 2039, 30_500, 47_999, 59_000, 10 ** 7):
        assert flvtail.locate(rec60, target) == max((k for k in keys if k[1] <= target), key=lambda k: k[1]), target
    assert flvtail.locate(rec60, -5000) == keys[0]  # 比第一个关键帧还早：给第一个
    assert flvtail.last(rec60) == (len(data), max(tag_ts(t) for _, t in tags if kind(t) in MEDIA))
    # 正在写、末尾是半个 tag：到最后一个完整的
    cut = tmp_path / "cut.flv"
    cut.write_bytes(data[:len(data) - 5000])
    whole = [(p, t) for p, t in tags if p + len(t) + 4 <= len(data) - 5000]
    assert flvtail.last(cut) == (whole[-1][0] + len(whole[-1][1]) + 4, max(tag_ts(t) for _, t in whole if kind(t) in MEDIA))


def test_first_tag_from_any_offset(rec60):
    data = rec60.read_bytes()
    starts = [p for p, _ in tags_of(data)]
    rng = random.Random(1)
    for off in rng.sample(range(starts[0], starts[-2]), 200):
        assert flvtail.first_tag(rec60, off, len(data)) == next(s for s in starts if s >= off), off


def test_output_is_playable_flv(rec60):
    data = rec60.read_bytes()
    pos, ts = flvtail.locate(rec60, 20_000)
    hd = flvtail.head(rec60)
    out = hd.flv(ts) + flvtail.Tail(rec60, pos, hd).step(64 << 20)
    assert out[:3] == b"FLV" and out[4] == 5
    got = TagReader().feed(out)
    assert [kind(t) for t in got[:3]] == ["vhdr", "ahdr", "key"]
    assert tag_ts(got[0]) == tag_ts(got[1]) == tag_ts(got[2]) == ts == 20_000
    assert all(kind(t) in MEDIA for t in got[2:])
    assert got[2:] == [t for p, t in tags_of(data) if p >= pos and kind(t) in MEDIA]


def test_tail_follows_growing_file(tmp_path):
    full = tmp_path / "full.flv"
    write_flv(full, 30, seed=3)
    data = full.read_bytes()
    p = tmp_path / "growing.flv"
    off = 3 << 20
    p.write_bytes(data[:off])
    pos, _ts = flvtail.locate(p, 5000)
    tail = flvtail.Tail(p, pos, flvtail.head(p))
    got = bytearray(tail.step())
    rng = random.Random(4)
    with open(p, "ab") as f:
        while off < len(data):
            n = rng.randint(1, 400_000)
            f.write(data[off:off + n])
            f.flush()
            off += n
            got += tail.step()
    got += tail.step()
    expect = b"".join(data[q:q + len(t) + 4] for q, t in tags_of(data) if q >= pos and kind(t) in MEDIA)
    assert bytes(got) == expect
    assert tail.resyncs == 0


def test_tail_skips_garbage(tmp_path):
    """中间坏了一段（写坏、硬盘出错）：跳过去接着发，不卡死。"""
    full = tmp_path / "full.flv"
    write_flv(full, 10, seed=5)
    data = bytearray(full.read_bytes())
    tags = tags_of(bytes(data))
    bad = tags[len(tags) // 2][0]
    data[bad:bad + 20] = b"\xff" * 20
    p = tmp_path / "bad.flv"
    p.write_bytes(bytes(data))
    hd = flvtail.head(p)
    tail = flvtail.Tail(p, tags[0][0], hd)
    out = b""
    for _ in range(20):
        out += tail.step()
    got = TagReader().feed(b"FLV\x01\x05\0\0\0\x09\0\0\0\0" + out)
    assert tail.resyncs == 1
    assert got[-1] == tags[-1][1] and len(got) == len([t for p0, t in tags if kind(t) in MEDIA]) - 1


# ---------------------------------------------------------------- 服务

def _name(t: datetime) -> str:
    return f"录制-{ROOM}-{t:%Y%m%d-%H%M%S}-000-测试标题.flv"


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    """录播目录里贝拉这一场两个文件：20:00:00 起 30 秒、断流 10 秒、20:00:40 起 30 秒（第二个还在写）。"""
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    rd = tmp_path / "rec"
    room = rd / f"{ROOM}-贝拉kira"
    room.mkdir(parents=True)
    cfg["hook"]["recorder_dir"] = str(rd)
    t1, t2 = datetime(2026, 11, 24, 20, 0, 0), datetime(2026, 11, 24, 20, 0, 40)
    f1, f2 = room / _name(t1), room / _name(t2)
    write_flv(f1, 30, seed=11)
    write_flv(f2, 30, seed=12)
    writing = {f1.name: False, f2.name: True}
    monkeypatch.setattr("asoul_cut.hook.recorder_writing", lambda p: writing.get(p.name, False))
    monkeypatch.setattr(Watch, "_rec_status", lambda self: {})
    w = Watch(cfg)
    return {"cfg": cfg, "w": w, "f1": f1, "f2": f2, "t1": t1.timestamp(), "t2": t2.timestamp(), "writing": writing}


def test_rooms_and_seek(svc):
    c = TestClient(create_app(svc["w"]))
    f1, f2, t1, t2 = svc["f1"], svc["f2"], svc["t1"], svc["t2"]
    r = c.get("/api/rooms").json()["rooms"][0]
    assert r["room"] == ROOM and r["uname"] == "贝拉kira" and r["title"] == "测试标题" and r["live"] is True
    assert [(x["name"], x["writing"]) for x in r["files"]] == [(f1.name, False), (f2.name, True)]
    assert r["files"][0]["start"] == t1 and abs(r["files"][0]["end"] - (t1 + 29.98)) < 0.05 and "_path" not in r["files"][0]
    assert abs(r["end"] - (t2 + 29.98)) < 0.05

    def seek(**kw):
        return c.get("/api/seek", params={"room": ROOM, **kw}).json()

    s = seek(file=f1.name, at=t1 + 12.5)  # 第一个文件 12.5 秒：从 12 秒那个关键帧起
    assert s["ok"] and s["file"] == f1.name and s["abs"] == t1 + 12 and s["live"] is False and "pace=1" in s["url"]
    s = seek(file=f1.name)  # 没给时间：从头
    assert s["ok"] and s["abs"] == t1
    s = seek(file=f1.name, at=t1 + 35)  # 拖过了写完的这个文件的结尾：不跳到别的文件，放这个文件最后 10 秒
    assert s["ok"] and s["file"] == f1.name and t1 + 15 <= s["abs"] <= t1 + 20
    s = seek(file="别的.flv")
    assert s["ok"] is False and "重新选一个" in s["msg"]
    s = seek(live=1)  # 最新：第二个文件录到 29.98 秒，往前留 2.5 秒找关键帧 → 26 秒
    assert s["ok"] and s["live"] is True and s["file"] == f2.name and s["abs"] == t2 + 26 and "pace=0" in s["url"]
    s = seek(file=f2.name, at=t2 + 999)  # 正在录的拖到最后面：看最新的
    assert s["live"] is True
    svc["writing"][f2.name] = False
    s = seek(live=1)
    assert s["ok"] is False and s["ended"] is True
    assert c.get("/api/seek", params={"room": "1", "live": 1}).status_code == 404


def test_same_second_files_listed(svc):
    """一直没画面。现在每个文件都列出来（同一秒的按毫秒排），人自己选；看最新的是正在写的那个。"""
    c = TestClient(create_app(svc["w"]))
    svc["writing"][svc["f2"].name] = False
    t = datetime(2026, 11, 24, 20, 2, 0)
    a = svc["f1"].parent / f"录制-{ROOM}-{t:%Y%m%d-%H%M%S}-016-测试标题.flv"
    b = svc["f1"].parent / f"录制-{ROOM}-{t:%Y%m%d-%H%M%S}-028-测试标题.flv"
    write_flv(b, 20, seed=32)
    write_flv(a, 0, seed=31)  # 只有音视频头、一帧都没有
    svc["writing"][b.name] = True
    r = c.get("/api/rooms").json()["rooms"][0]
    assert [x["name"] for x in r["files"]] == [svc["f1"].name, svc["f2"].name, a.name, b.name]
    assert r["files"][2]["start"] == round(t.timestamp() + 0.016, 3) and r["live"] is True
    s = c.get("/api/seek", params={"room": ROOM, "live": 1}).json()
    assert s["ok"] and s["file"] == b.name
    s = c.get("/api/seek", params={"room": ROOM, "file": a.name}).json()  # 写完了还没画面：说清楚，不让页面一直等
    assert s["ok"] is False and s["file"] == a.name and "没录到画面" in s["msg"] and not s.get("wait")


def test_seek_audio_only(svc):
    """看最新的说「只有声音」，不再一直说「等几秒」；前面有画面的照样能看。"""
    c = TestClient(create_app(svc["w"]))
    svc["writing"][svc["f2"].name] = False
    t3 = datetime(2026, 11, 24, 20, 1, 20)
    f3 = svc["f1"].parent / _name(t3)
    w = FlvWriter(f3, time.time(), log=lambda *_: None, note_meta=False)
    for t in [VHDR, AHDR] + frames(20, random.Random(13)) + [mk(8, ms, b"\xaf\x01" + b"A" * 300) for ms in range(20000, 40000, 23)]:
        w.tag(t)
    w.close()
    svc["writing"][f3.name] = True

    def seek(**kw):
        return c.get("/api/seek", params={"room": ROOM, **kw}).json()

    s = seek(live=1)
    assert s["ok"] is False and s["wait"] is True and "只有声音" in s["msg"]
    s = seek(file=f3.name, at=t3.timestamp() + 35)  # 最后一个关键帧在 18 秒
    assert s["ok"] is False and "只有声音" in s["msg"]
    s = seek(file=f3.name, at=t3.timestamp() + 5)  # 前面有画面的：从 4 秒那个关键帧起
    assert s["ok"] and s["file"] == f3.name and s["abs"] == t3.timestamp() + 4


def test_flv_finished_file(svc):
    c = TestClient(create_app(svc["w"]))
    f1 = svc["f1"]
    s = c.get("/api/seek", params={"room": ROOM, "file": f1.name, "at": svc["t1"] + 20}).json()
    r = c.get(s["url"].replace("pace=1", "pace=0"))
    assert r.status_code == 200 and r.headers["content-type"] == "video/x-flv"
    got = TagReader().feed(r.content)
    data = f1.read_bytes()
    pos = int(s["url"].split("pos=")[1].split("&")[0])
    assert [kind(t) for t in got[:3]] == ["vhdr", "ahdr", "key"] and tag_ts(got[2]) == 20_000
    assert got[2:] == [t for p, t in tags_of(data) if p >= pos and kind(t) in MEDIA]  # 写完的文件：发到结尾就结束
    assert c.get(s["url"].replace(quote_plus(f1.name), quote_plus("别的.flv"))).status_code == 404
    assert c.get(s["url"].replace(f"pos={pos}", f"pos={pos + 3}")).status_code == 400


def test_guard(svc):
    app = create_app(svc["w"], quit_fn=lambda: None)
    assert TestClient(app).get("/api/ping").json()["service"] == "asoul-cut-watch"
    assert TestClient(app, base_url="http://evil.example").get("/api/rooms").status_code == 403  # DNS 重绑定
    assert TestClient(app, client=("192.168.1.20", 50000)).get("/api/rooms").status_code == 403
    c = TestClient(app)
    assert c.post("/api/quit", headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/quit").status_code == 200


# ---------------------------------------------------------------- 真的起一个 uvicorn

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def server(svc):
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(create_app(svc["w"]), host="127.0.0.1", port=port, log_level="warning",
                                        timeout_graceful_shutdown=2))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(5)


def test_live_follows_and_ends(svc, server, tmp_path):
    """看最新的：文件变长了接着发；录制那边关了文件，发完就结束。"""
    full = tmp_path / "full.flv"
    write_flv(full, 20, seed=21)
    data = full.read_bytes()
    f2 = svc["f2"]
    off = 2 << 20
    f2.write_bytes(data[:off])
    s = httpx.get(f"{server}/api/seek", params={"room": ROOM, "live": 1}, trust_env=False).json()
    assert s["ok"] and s["live"]
    got = bytearray()
    done = threading.Event()

    def read():
        with httpx.stream("GET", server + s["url"], timeout=10, trust_env=False) as r:
            for b in r.iter_bytes():
                got.extend(b)
        done.set()

    threading.Thread(target=read, daemon=True).start()
    with open(f2, "ab") as f:
        while off < len(data):
            f.write(data[off:off + 300_000])
            f.flush()
            off += 300_000
            time.sleep(0.05)
    time.sleep(1.0)
    assert not done.is_set()  # 还在录：一直连着等新的
    svc["writing"][f2.name] = False
    assert done.wait(5)
    tags = TagReader().feed(bytes(got))
    assert tags[-1] == tags_of(data)[-1][1]  # 后来写进去的一直发到了最后一个
    assert svc["w"].streams == 0


def test_closing_ends_streams(svc, server):
    """要退了（页面上「停止」、没人看自己退出、Ctrl+C）：正在发的流自己结束，不等 uvicorn 强行取消（日志里一大段报错）。"""
    s = httpx.get(f"{server}/api/seek", params={"room": ROOM, "live": 1}, trust_env=False).json()
    done = threading.Event()

    def read():
        with httpx.stream("GET", server + s["url"], timeout=10, trust_env=False) as r:
            for _ in r.iter_bytes():
                pass
        done.set()

    threading.Thread(target=read, daemon=True).start()
    time.sleep(1.0)
    assert not done.is_set() and svc["w"].streams == 1  # 还在录：一直连着
    svc["w"].closing = True
    assert done.wait(2)
    assert svc["w"].streams == 0


def test_disconnect_stops_reading(svc, server, monkeypatch):
    calls = {"n": 0}
    orig = flvtail.Tail.step

    def counted(self, *a):
        calls["n"] += 1
        return orig(self, *a)

    monkeypatch.setattr(flvtail.Tail, "step", counted)
    s = httpx.get(f"{server}/api/seek", params={"room": ROOM, "live": 1}, trust_env=False).json()
    sock = socket.create_connection(("127.0.0.1", int(server.rsplit(":", 1)[1])))
    sock.sendall(f"GET {s['url']} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
    got = 0
    while got < 100_000:
        got += len(sock.recv(65536))
    time.sleep(0.8)
    assert svc["w"].streams == 1 and calls["n"] > 1  # 追到末尾了，隔一会儿看一次有没有新的
    sock.close()  # 浏览器关了 / 换了位置
    time.sleep(1.0)
    assert svc["w"].streams == 0
    n = calls["n"]
    time.sleep(1.0)
    assert calls["n"] == n


def test_timeshift_paced(svc, server, monkeypatch):
    """往回看的按播放速度发：开头多给 AHEAD 秒，之后不会一下把整个文件塞过去。"""
    monkeypatch.setattr(wsvc, "AHEAD", 4.0)
    s = httpx.get(f"{server}/api/seek", params={"room": ROOM, "file": svc["f1"].name, "at": svc["t1"]}, trust_env=False).json()
    got, stop = bytearray(), threading.Event()

    def read():
        with httpx.stream("GET", server + s["url"], timeout=10, trust_env=False) as r:
            for b in r.iter_bytes():
                got.extend(b)
                if stop.is_set():
                    break

    th = threading.Thread(target=read, daemon=True)
    th.start()
    time.sleep(1.5)
    snap = bytes(got)
    stop.set()
    tags = [t for t in TagReader().feed(snap) if kind(t) in MEDIA]
    span = tag_ts(tags[-1]) - tag_ts(tags[0])
    # 文件有 30 秒、一块 1 MB 约 4 秒：1.5 秒时发了开头两块（第二块开头 4 秒 ≤ 1.5 + 多给的 4 秒），约 8 秒
    assert 4000 < span < 10_000, span
    th.join(6)


# ---------------------------------------------------------------- 审核页面左边导航「看直播」

def test_review_watch_entry(tmp_path, monkeypatch):
    from asoul_cut import watch
    from asoul_cut.review.server import create_app as review_app

    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    c = TestClient(review_app(cfg))
    monkeypatch.setattr(watch, "probe", lambda cfg, ttl=3.0: None)
    r = c.get("/watch")
    assert r.status_code == 200 and "启动看直播" in r.text and "还没设置录播目录" in r.text
    assert c.post("/api/watch/launch").status_code == 400  # 没设录播目录
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    monkeypatch.setattr(watch, "launch", lambda cfg: "看直播服务起来了")
    d = c.post("/api/watch/launch").json()
    assert d == {"message": "看直播服务起来了", "url": "http://127.0.0.1:8772/"}
    monkeypatch.setattr(watch, "probe", lambda cfg, ttl=3.0: {"service": watch.SERVICE})
    r = c.get("/watch", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "http://127.0.0.1:8772/"
