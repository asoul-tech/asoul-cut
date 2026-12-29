"""重新转写（retx.py）：整份重新转、替换现在的，旧的留着能来回换；挂在旧转写上的人工标注收起来、换回时放回去。"""

import time

import pytest
from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import media, pipeline, retx, store, topics
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json

OLD = [{"s": 1.0, "e": 3.0, "t": "大家好", "spk": "1"}, {"s": 5.0, "e": 8.0, "t": "今天唱歌", "spk": "2"},
       {"s": 10.0, "e": 12.0, "t": "谢谢", "spk": "1"}]
NEW = [{"s": 1.0, "e": 3.0, "t": "大家好", "spk": "2"}, {"s": 5.2, "e": 8.0, "t": "今天唱首歌", "spk": "1"},
       {"s": 10.0, "e": 12.0, "t": "谢谢", "spk": "1"}, {"s": 50.0, "e": 52.0, "t": "后半场也有了", "spk": "1"}]


def _setup(tmp_path, monkeypatch, cands=None, fail=False):
    cfg = _cfg(tmp_path)
    cfg["topics"]["enabled"] = False
    cfg["correct"]["enabled"] = False
    rec = _rec(tmp_path, cfg, dur=4.2, segs=OLD, cands=cands if cands is not None else [])
    rec.src.write_bytes(b"FLV")
    save_json(rec.p("transcript.json"), {"model": "旧的", "segments": OLD})
    save_json(rec.p("topics.json"), {"old": True})
    # 人工标注：改字 2 句（一句新转写里还在、一句对不上）、按编号标人、拆过的一句（替掉的原句新转写里没有）、补的一句漏话
    save_json(rec.p("transcript_edits.json"), {
        "edits": [{"s": 1.0, "orig": "大家好", "text": "大家好呀", "deleted": False},
                  {"s": 5.0, "orig": "今天唱歌", "text": "今天唱首歌", "deleted": False}],
        "speakers": {"1": "嘉然", "2": "乃琳"},
        "added": [{"id": "a1", "s": 5.0, "e": 6.5, "text": "今天", "src": [[5.0, "今天唱歌"]]},
                  {"id": "a2", "s": 20.0, "e": 21.0, "text": "漏掉的话"}],
        "added_seq": 2})
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": 100.0, "width": 1920, "height": 1080, "fps": 60.0})
    calls = {"tx": 0, "select": [], "topics": 0}

    def tx(rec, force=False, log=print):
        assert force
        calls["tx"] += 1
        if fail:
            raise RuntimeError("火山连不上")
        save_json(rec.p("transcript.json"), {"model": "volc.seedasr.auc", "segments": NEW})

    monkeypatch.setattr(retx.asr, "run_transcribe", tx)
    monkeypatch.setattr(pipeline, "select", lambda rec, force=False, log=print: calls["select"].append(force) or [
        {"id": "c01", "start": 1.0, "end": 12.0, "status": "pending"}])
    monkeypatch.setattr(topics, "run_topics", lambda rec, force=False, log=print: calls.update(topics=calls["topics"] + 1) or {})
    return rec, calls


def test_run_and_undo_back_and_forth(tmp_path, monkeypatch):
    rec, calls = _setup(tmp_path, monkeypatch)
    rep = retx.run(rec, log=print)
    assert calls["tx"] == 1 and rec.meta["duration"] == 100.0  # 先按现在的文件量时长
    assert load_json(rec.p("transcript.json"))["segments"] == NEW
    # 旧的留着（连话题时间线）
    (b,) = retx.backups(rec)
    assert b["n"] == 3 and b["why"] == "重新转写前" and load_json(rec.work / retx.DIR / b["id"] / "topics.json") == {"old": True}
    # 编号标的人、拆过的句子收起来了；改字、补的漏话留着；对不上的改字有 1 句
    ed = load_json(rec.p("transcript_edits.json"))
    assert ed["speakers"] == {} and [a["id"] for a in ed["added"]] == ["a2"] and len(ed["edits"]) == 2
    assert rep["parked_speakers"] == 2 and rep["parked_lines"] == 1 and rep["orphans"] == 1
    assert rep["old"]["n"] == 3 and rep["new"]["n"] == 4 and calls["select"] == []  # 没要求就不重新选片

    # 换回上一份：旧转写、编号标的人、拆过的句子都回来；刚才那份也留一份
    rep = retx.undo(rec, log=print)
    assert load_json(rec.p("transcript.json"))["segments"] == OLD and load_json(rec.p("topics.json")) == {"old": True}
    ed = load_json(rec.p("transcript_edits.json"))
    assert ed["speakers"] == {"1": "嘉然", "2": "乃琳"} and sorted(a["id"] for a in ed["added"]) == ["a1", "a2"]
    assert rep["now"]["n"] == 3 and rep["orphans"] == 0
    (b,) = retx.backups(rec)
    assert b["n"] == 4 and b["why"] == "换回旧转写前"
    # 再换一次：又是新的
    retx.undo(rec, log=print)
    assert load_json(rec.p("transcript.json"))["segments"] == NEW
    assert load_json(rec.p("transcript_edits.json"))["speakers"] == {}
    assert [x["n"] for x in retx.backups(rec)] == [3]


def test_failure_keeps_old(tmp_path, monkeypatch):
    """没转成（火山连不上）：原来的转写、话题、人工标注都不动，不留备份。"""
    rec, calls = _setup(tmp_path, monkeypatch, fail=True)
    with pytest.raises(RuntimeError, match="火山"):
        retx.run(rec, log=print)
    assert load_json(rec.p("transcript.json"))["segments"] == OLD and retx.backups(rec) == []
    assert load_json(rec.p("transcript_edits.json"))["speakers"] == {"1": "嘉然", "2": "乃琳"}


def test_reselect_only_untouched(tmp_path, monkeypatch):
    rec, calls = _setup(tmp_path, monkeypatch, cands=[{"id": "c01", "start": 1.0, "end": 3.0, "status": "pending"}])
    rep = retx.run(rec, reselect=True, log=print)
    assert calls["select"] == [True] and rep["reselected"] == 1 and calls["topics"] == 0  # 选片自己分话题

    store.update(rec, "c01", lambda c: c.update(status="approved"))
    rec.cfg["topics"]["enabled"] = True
    rep = retx.run(rec, reselect=True, log=print)
    assert calls["select"] == [True] and rep["reselect_skipped"] == 1 and calls["topics"] == 1  # 有人审核过：不重选，话题照样重分


def test_short_wav_and_unfinished_follow(tmp_path, monkeypatch):
    """跟直播崩了留下的：边转边写的音频不够长就删了重新提取，做完录播姬写完了的把跟直播标成做完。"""
    rec, _ = _setup(tmp_path, monkeypatch)
    with open(rec.p("audio.wav"), "wb") as f:
        f.truncate(44 + 30 * 32000)
    save_json(rec.p("live.json"), {"status": "running"})
    save_json(rec.p("closed.json"), {})
    retx.run(rec, log=print)
    assert not rec.p("audio.wav").exists() and load_json(rec.p("live.json"))["status"] == "done"


def test_keeps_three(tmp_path, monkeypatch):
    rec, _ = _setup(tmp_path, monkeypatch)
    for _ in range(5):
        retx.run(rec, log=print)
    assert len(retx.backups(rec)) == retx.KEEP


def test_api(tmp_path, monkeypatch):
    rec, calls = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr("asoul_cut.modules.missing", lambda cfg, cmd: [])
    jobs = []

    class Hook:
        def status(self):
            return {"jobs": jobs}

    c = TestClient(create_app(rec.cfg, hook_svc=Hook()))
    d = c.get(f"/api/recs/{R2}/retx").json()
    assert d["current"]["n"] == 3 and d["via"] == "self" and d["cost"] is not None and d["backups"] == []
    assert d["edits"] == 2 and d["speakers"] == 2 and d["lines"] == 1 and not d["following"] and d["busy"] == ""
    # 正在跟的不让转
    jobs.append({"src": str(rec.src), "state": "running"})
    r = c.post(f"/api/recs/{R2}/retx", json={})
    assert r.status_code == 409 and "正在跟直播" in r.json()["detail"]
    jobs.clear()
    job = c.post(f"/api/recs/{R2}/retx", json={"reselect": False}).json()
    for _ in range(100):
        j = next((x for x in c.get("/api/jobs").json() if x["key"] == job["key"]), None)
        if j and j["state"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert j["state"] == "done" and j["result"]["new"]["n"] == 4
    assert c.get(f"/api/recs/{R2}/retx").json()["backups"][0]["n"] == 3
    r = c.post(f"/api/recs/{R2}/retx/undo").json()
    assert r["now"]["n"] == 3 and load_json(rec.p("transcript.json"))["segments"] == OLD
    # 别的网站发来的挡掉（要花钱）
    assert c.post(f"/api/recs/{R2}/retx", json={}, headers={"Origin": "http://evil.example"}).status_code == 403

