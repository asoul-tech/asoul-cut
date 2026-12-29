"""体检：运行状态页「可能出了什么问题」（health.py）、左侧导航「常见问题」页。"""

import copy
import os
import re
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from test_dmtime import _txt

from asoul_cut import health
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, load_json, save_json

START = 1_800_000_000.0


def _rec(tmp_path) -> Recording:
    """一个 10 分钟的录播：每 10 秒一句，c01 没动过、c02 审核过。"""
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    src = tmp_path / "录制-22625027-20261115-173151-001-测试.flv"
    src.write_bytes(b"")
    work = tmp_path / "work" / "22625027-20261115-173151"
    work.mkdir(parents=True)
    rec = Recording(src=src, work=work, cfg=cfg)
    st = datetime.fromtimestamp(START, timezone(timedelta(hours=8))).isoformat()
    save_json(rec.p("meta.json"), {"duration": 600.0, "source": str(src),
                                   "record_info": {"roomid": "22625027", "start_time": st, "title": "测试", "name": "乃琳Queen"}})
    save_json(rec.p("transcript.json"), {"backend": "volcengine", "segments": [
        {"s": float(t), "e": t + 4.0, "t": f"第{t}秒说的话"} for t in range(0, 600, 10)]})
    save_json(rec.p("candidates.json"), {"candidates": [
        {"id": "c01", "start": 99.4, "end": 151.2, "source": "llm", "status": "pending"},
        {"id": "c02", "start": 299.4, "end": 351.2, "source": "llm", "status": "approved"}]})
    return rec


def _codes(items):
    return [i["code"] for i in items]


def test_check_rec(tmp_path, monkeypatch):
    rec = _rec(tmp_path)
    # 录播姬 .txt 记了一处断开重连（缺 20 秒）、有声音没转出字的两段、一条人动过的片段字幕挪了、没有弹幕 XML
    rec.src.with_suffix(".txt").write_text(_txt([(300.0, START + 320.0)]), encoding="utf-8")
    t = load_json(rec.p("transcript.json"))
    t["unheard"] = [[400.0, 410.0], [500.0, 505.0]]
    save_json(rec.p("transcript.json"), t)
    d = load_json(rec.p("candidates.json"))
    d["candidates"][1]["retime"] = {"d0": 20.0, "d1": 20.0, "why": "重新转写以后字幕挪了"}
    save_json(rec.p("candidates.json"), d)
    items = health.check_rec(rec)
    codes = _codes(items)
    for c in ("breaks", "unheard", "retime", "no_xml"):
        assert c in codes, c
    br = items[codes.index("breaks")]
    assert "1 次" in br["title"] and br["faq"] == "breaks" and br["rid"] == rec.id
    assert items[codes.index("retime")]["action"]["cid"] == "c02"
    assert [i["level"] for i in items] == sorted((i["level"] for i in items), key=["bad", "warn", "info"].index)
    # 跟直播等不到新数据当成录完了、文件后来又长了：要处理，带「接着跟」
    save_json(rec.p("live.json"), {"status": "done", "ended": "idle", "covered": 100.0})
    monkeypatch.setattr("asoul_cut.media.probe", lambda cfg, src: {"duration": 600.0})
    items = health.check_rec(rec)
    assert items[0]["code"] == "idle_end" and items[0]["level"] == "bad" and items[0]["action"]["kind"] == "resume"
    # 转写读不了
    rec.p("transcript.json").write_text("{", encoding="utf-8")
    assert "broken" in _codes(health.check_rec(rec))


def test_check_all_api_and_faq(tmp_path, monkeypatch):
    from asoul_cut.review import server

    rec = _rec(tmp_path)
    old = rec.work.parent / "22625027-20261001-120000"  # 很久以前的：不看
    old.mkdir()
    save_json(old / "meta.json", {"duration": 10.0, "source": str(rec.src)})
    os.utime(old / "meta.json", (time.time() - 30 * 86400, time.time() - 30 * 86400))
    rec.src.with_suffix(".txt").write_text(_txt([(300.0, START + 320.0)]), encoding="utf-8")
    d = health.check_all(rec.cfg)
    assert [r["rid"] for r in d["recs"]] == [rec.id] and d["recs"][0]["name"] == "乃琳Queen"
    c = TestClient(server.create_app(rec.cfg))
    j = c.get("/api/health?days=3").json()
    assert j["recs"][0]["rid"] == rec.id and "machine" in j
    assert c.get("/api/runtime").json()["alerts"]["health"] == {"bad": 0, "warn": j["n_warn"]}
    page = c.get("/faq").text
    assert "常见问题" in page
    # 体检里链到的常见问题都在页面上
    ids = set(re.findall(r"\{ id: '([a-z-]+)'", page))
    src = open(health.__file__, encoding="utf-8").read()
    used = set(re.findall(r'"([a-z]+(?:-[a-z]+)+|breaks|unheard|retime)", (?:rec=rec|\{)', src))
    used |= set(re.findall(r'fix, "([a-z-]+)"', src))
    used.discard("faq")
    assert used and used <= ids, used - ids
    links = set(re.findall(r'href="#([a-z-]+)"', page))  # 页面里互相链的也都在
    assert links and links <= ids, links - ids
    assert len(re.findall(r"\{ id: '", page)) == len(ids)  # 没有重复的 id


def test_hook_continue(tmp_path):
    """体检里「接着跟」：交给接收端从断点接着跟（录播后来又写长了的才行）。"""
    from test_hook_adopt import FakeRunner, _cfg, _flv

    from asoul_cut.hook import Hook
    from asoul_cut.session import work_dir_for

    cfg = _cfg(tmp_path)
    src = _flv(tmp_path, 0, 30)
    r = FakeRunner(cfg)
    h = Hook(cfg, r, log=lambda s: None)
    work = work_dir_for(cfg, src)
    work.mkdir(parents=True, exist_ok=True)
    save_json(work / "meta.json", {"source": str(src), "duration": 100.0})
    save_json(work / "live.json", {"status": "done", "ended": "closed", "covered": 100.0})
    import pytest

    with pytest.raises(ValueError):
        h.act(work.name, "continue")
    save_json(work / "live.json", {"status": "done", "ended": "idle", "covered": 100.0})
    import asoul_cut.media as media

    old = media.probe
    media.probe = lambda cfg, s: {"duration": 1800.0}
    try:
        assert "接着跟" in h.act(work.name, "continue")
    finally:
        media.probe = old
    assert r.submitted == [(src.name, "录制卡住后又写了一段")]


def test_masked_and_file_gap(tmp_path, monkeypatch):
    """弹幕里没有发送人 UID（录播姬没登录）；和同一场上一个文件之间缺了一段。"""
    rec = _rec(tmp_path)
    rows = "\n".join(f'<d p="{i}.0,1,25,16777215,1700000000000,0,0,0" user="用户{i}">弹幕{i}</d>' for i in range(40))
    rec.src.with_suffix(".xml").write_text(f'<?xml version="1.0" encoding="utf-8"?>\n<i>\n{rows}\n', encoding="utf-8")
    (tmp_path / "p").mkdir()
    prev = _rec(tmp_path / "p")
    items = health.check_rec(rec, (prev, START - 700.0, START))  # 上一个 600 秒的文件结束后又过了 100 秒这个才开始
    codes = _codes(items)
    assert "dm_masked" in codes and "file_gap" in codes
    assert "1 分 40 秒" in items[codes.index("file_gap")]["title"]
    rows = "\n".join(f'<d p="{i}.0,1,25,16777215,1700000000000,0,abc,0,{i}" user="用户{i}">弹幕{i}</d>' for i in range(40))
    rows = rows.replace(",abc,", ",12345,")
    rec.src.with_suffix(".xml").write_text(f'<?xml version="1.0" encoding="utf-8"?>\n<i>\n{rows}\n', encoding="utf-8")
    assert "dm_masked" not in _codes(health.check_rec(rec))
