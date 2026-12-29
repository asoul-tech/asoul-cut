"""火山标准版交上去的任务不重交。

假的火山接口：/submit 记下交了哪些任务号，/query 按脚本回「处理中」/ 出结果 / 没这个任务。"""

import itertools
import subprocess

import httpx
import numpy as np
import pytest

from asoul_cut.asr import volcengine as v
from asoul_cut.config import load_config


class _R:
    def __init__(self, code, status=200, body=None):
        self.status_code = status
        self.headers = {"X-Api-Status-Code": code, "X-Api-Message": "", "X-Tt-Logid": "log"}
        self._body = body if body is not None else {"result": {"utterances": []}}

    def json(self):
        return self._body


class FakeVolc:
    """pending：每个任务问几次「处理中」以后出结果；known=False 的任务号问了回「没这个任务」。"""

    def __init__(self, pending=0, submit=None):
        self.pending, self.submit_resp = pending, submit
        self.submits, self.queries, self.asked = [], [], {}

    def post(self, url, json=None, headers=None, timeout=None):
        rid = headers["X-Api-Request-Id"]
        if url.endswith("/submit"):
            r, got = self.submit_resp(rid) if self.submit_resp else (_R(v.OK), True)
            if got:  # 火山收到了（建了任务）
                self.submits.append(rid)
            if isinstance(r, Exception):
                raise r
            return r
        self.queries.append(rid)
        if rid not in self.submits:
            return _R(v.NOT_FOUND)
        n = self.asked[rid] = self.asked.get(rid, 0) + 1
        return _R("20000001") if n <= self.pending else _R(v.OK)


def _cfg(tmp_path, retries=3):
    cfg = load_config()
    cfg["asr"]["volcengine"].update(retries=retries, timeout=-1, resource_id="volc.seedasr.auc")  # timeout -1：问一次没好就算等满
    cfg.setdefault("usage", {})["db"] = str(tmp_path / "usage.db")
    return cfg


def _client(cfg, key="k1"):
    c = object.__new__(v.Client)
    c.key, c.v, c.log, c.context, c.sent_sec = key, cfg["asr"]["volcengine"], lambda s: None, "", 0.0
    c.tasks = v.TaskBook(v.task_dir(cfg), cfg["asr"]["volcengine"]["resource_id"], key)
    return c


@pytest.fixture
def fake(monkeypatch):
    f = FakeVolc()
    monkeypatch.setattr(v.httpx, "post", f.post)
    monkeypatch.setattr(v.time, "sleep", lambda s: None)
    return f


def test_retry_keeps_polling_same_task(tmp_path, fake):
    """等满 timeout 还在处理中：重试接着问同一个任务，不重新交。"""
    fake.pending = 3
    c = _client(_cfg(tmp_path, retries=3))
    c.recognize(b"ogg-a", 300.0, [])
    assert len(fake.submits) == 1 and set(fake.queries) == {fake.submits[0]} and len(fake.queries) == 4
    assert c.sent_sec == 300.0  # 只记一次钱
    assert not list(v.task_dir({}).glob("*.json"))  # 出结果了：记录删掉


def test_restart_resumes_same_task(tmp_path, fake):
    """重试用完还没好（跟直播停下 / 重启 / 点「现在重试」）：新的 Client 送同一段音频，问原来那个任务，不重交。"""
    fake.pending = 3  # 第一个 Client 问两次都没好，第二个再问两次好了
    cfg = _cfg(tmp_path, retries=1)
    with pytest.raises(v.ApiError) as e:
        _client(cfg).recognize(b"ogg-a", 300.0, [])
    assert e.value.kind == "temp" and "还没处理完" in str(e.value) and "不重新交" in str(e.value)
    assert len(fake.submits) == 1
    _client(cfg).recognize(b"ogg-a", 300.0, [])  # 又问了几次，好了
    assert len(fake.submits) == 1 and set(fake.queries) == {fake.submits[0]}


def test_other_audio_or_key_is_new_task(tmp_path, fake):
    fake.pending = 99
    cfg = _cfg(tmp_path, retries=0)
    for ogg, key in (("ogg-a", "k1"), ("ogg-b", "k1"), ("ogg-a", "k2")):
        with pytest.raises(v.ApiError):
            _client(cfg, key).recognize(ogg.encode(), 300.0, [])
    assert len(fake.submits) == 3  # 不同的音频、不同的 key 各交各的


def test_task_gone_resubmits(tmp_path, fake):
    """记着的任务号火山说没有（过期了 / 交的时候根本没到）：重新交。"""
    cfg = _cfg(tmp_path, retries=0)
    c = _client(cfg)
    req = {"audio": {"data": "b2dn"}}  # 和 recognize 里 base64(b"ogg") 一样
    c.tasks.put(c.tasks.digest(req), "lost-id")
    c.recognize(b"ogg", 300.0, [])
    assert fake.queries[0] == "lost-id" and len(fake.submits) == 1


@pytest.mark.parametrize("received,submits", [(True, 1), (False, 1)])
def test_submit_timeout_then_query_first(tmp_path, fake, received, submits):
    """交的时候超时了：下次先问这个任务号。火山其实收到了 → 接着等它、不重交；没收到（没这个任务）→ 才重交。"""
    n = itertools.count()
    fake.submit_resp = lambda rid: (httpx.ReadTimeout("超时"), received) if next(n) == 0 else (_R(v.OK), True)
    c = _client(_cfg(tmp_path, retries=2))
    c.recognize(b"ogg-a", 300.0, [])
    assert len(fake.submits) == submits  # 火山那边建了几个任务（收几次钱）
    assert c.sent_sec == 300.0


def test_submit_rejected_forgets(tmp_path, fake):
    """火山明确没收（参数不对）：不留记录，下次直接交。"""
    fake.submit_resp = lambda rid: (_R("45000001"), False)
    c = _client(_cfg(tmp_path, retries=0))
    with pytest.raises(v.ApiError):
        c.recognize(b"ogg-a", 300.0, [])
    assert not list(v.task_dir({}).glob("*.json"))


def test_long_audio_split(tmp_path, monkeypatch):
    """一次最多送 MAX_REQ_SEC 秒：再长的切开一段段送（这里按比例缩小：上限 120 秒、每段 60 秒）。"""
    cfg = _cfg(tmp_path)
    cfg["asr"]["volcengine"]["offline_chunk_sec"] = 60
    monkeypatch.setattr(v, "MAX_REQ_SEC", 120)
    sent = []
    monkeypatch.setattr(v, "encode_ogg", lambda cfg, audio=None, **k: b"x")
    c = object.__new__(v.Client)
    monkeypatch.setattr(c, "recognize", lambda ogg, dur, hw, prev="": sent.append(dur) or {}, raising=False)
    v.recognize_audio(c, cfg, np.zeros(v.SR * 360, np.float32), 100.0, [], "100", log=lambda s: None)
    assert len(sent) >= 5 and max(sent) <= 120 and sum(sent) == pytest.approx(360)  # 全是静音：切点落在找的范围开头
    sent.clear()
    v.recognize_audio(c, cfg, np.zeros(v.SR * 100, np.float32), 0.0, [], "0", log=lambda s: None)
    assert sent == [100.0]  # 不超过上限的照旧一次送


def test_encode_ogg_deterministic():
    """同一段音频编两次字节一样（bitexact），TaskBook 才认得出交过了。"""
    cfg = load_config()
    a = (np.random.default_rng(0).standard_normal(v.SR * 3) * 0.1).astype(np.float32)
    try:
        x, y = v.encode_ogg(cfg, audio=a), v.encode_ogg(cfg, audio=a)
    except (FileNotFoundError, OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    assert x == y and x[:4] == b"OggS"
