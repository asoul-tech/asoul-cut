"""审核界面发文件：浏览器断开了就不再读文件（review/fileresp.py）。

断开要真的起一个 uvicorn、用 socket 收一点就关（TestClient 模拟不了中途断开）。
"""

from __future__ import annotations

import os
import socket
import threading
import time

import anyio._core._fileio as fio
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from asoul_cut.review.fileresp import FileResponse

SIZE = 64 << 20


@pytest.fixture()
def big(tmp_path):
    p = tmp_path / "rec.flv"
    blk = os.urandom(1 << 20)
    with open(p, "wb") as f:
        for _ in range(SIZE >> 20):
            f.write(blk)
    return p


def _app(path):
    app = FastAPI()

    @app.get("/m")
    def m():
        return FileResponse(path, media_type="video/x-flv", headers={"Cache-Control": "no-store"})

    return app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_disconnect_stops_reading(big, monkeypatch):
    read = {"n": 0}
    orig = fio.AsyncFile.read

    async def counted(self, size=-1):
        b = await orig(self, size)
        read["n"] += len(b)
        return b

    monkeypatch.setattr(fio.AsyncFile, "read", counted)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(_app(big), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    try:
        for _ in range(100):
            if srv.started:
                break
            time.sleep(0.05)
        for rng in (b"bytes=0-", b"bytes=1048576-"):  # mpegts.js 第一次请求、跳转以后的请求都是到文件结尾
            read["n"] = 0
            s = socket.create_connection(("127.0.0.1", port))
            s.sendall(b"GET /m HTTP/1.1\r\nHost: x\r\nRange: " + rng + b"\r\n\r\n")
            got = 0
            while got < 1 << 20:
                got += len(s.recv(65536))
            s.close()  # 浏览器 abort
            time.sleep(1.5)
            # 断开前已经塞进发送缓冲的、断开后多读的一块都算上也远不到整个文件（原来的 FileResponse 这里会读满 64 MB）
            assert read["n"] < 24 << 20, read["n"]
    finally:
        srv.should_exit = True
        th.join(5)


def test_range_and_head_unchanged(big):
    c = TestClient(_app(big))
    data = big.read_bytes()
    r = c.get("/m")
    assert r.status_code == 200 and r.content == data
    r = c.get("/m", headers={"Range": "bytes=100-199"})
    assert r.status_code == 206 and r.content == data[100:200]
    assert r.headers["content-range"] == f"bytes 100-199/{SIZE}"
    assert r.headers["cache-control"] == "no-store"
    r = c.get("/m", headers={"Range": f"bytes={SIZE - 10}-"})
    assert r.status_code == 206 and r.content == data[-10:]
