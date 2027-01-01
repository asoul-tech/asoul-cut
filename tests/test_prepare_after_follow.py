"""跟直播没跑完的录播拿来「处理录播」（pipeline._after_follow）。

点了「处理录播」照着 4 秒处理，两小时的 3D 只转写了开头、0 个候选。现在：按现在的文件重新量时长，
音频不够长的重新提取、没转完的重新转写、没人动过的候选重新选片，做完把跟直播标成做完（录播姬写完了的）。
"""

import os
import time

from test_cut import R2, _cfg, _rec

from asoul_cut import media, pipeline, store
from asoul_cut.session import load_json, save_json


def _setup(tmp_path, monkeypatch, cands=None, live="running", closed=True, tx=None):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=4.2, cands=cands if cands is not None else [])
    rec.src.write_bytes(b"FLV")
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": live, "done_windows": [], "raw": []})
    save_json(rec.p("transcript.json"), tx or {"model": "旧的", "covered": 4.2, "segments": []})
    if closed:
        save_json(rec.p("closed.json"), {})
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": 100.0, "width": 1920, "height": 1080, "fps": 60.0})
    got = {}
    monkeypatch.setattr(pipeline.asr, "run_transcribe", lambda rec, force=False, log=print: got.update(tx=force))
    monkeypatch.setattr(pipeline.danmaku, "run_parse", lambda rec, force=False: got.update(dm=force))
    monkeypatch.setattr(pipeline.highlight, "run_highlight",
                        lambda rec, force=False: got.update(hl=force) or store.load(rec)["candidates"])
    monkeypatch.setattr(pipeline.highlight, "merge_across", lambda rec, log=print: 0)
    monkeypatch.setattr(pipeline.categories, "fill", lambda rec, log=print: None)
    monkeypatch.setattr(pipeline.sc, "enabled", lambda cfg: False)
    monkeypatch.setattr(pipeline.dmread, "enabled", lambda cfg: False)
    return rec, got


def _wav(rec, sec):
    with open(rec.p("audio.wav"), "wb") as f:
        f.truncate(44 + int(sec * 32000))


def test_crashed_at_start(tmp_path, monkeypatch):
    rec, got = _setup(tmp_path, monkeypatch)
    _wav(rec, 50)
    logs = []
    pipeline.prepare(rec, log=logs.append)
    assert rec.meta["duration"] == 100.0 and rec.meta["record_info"]["name"] == "嘉然今天吃什么"  # 别的字段留着
    assert not rec.p("audio.wav").exists()
    assert got == {"tx": True, "dm": True, "hl": True}
    assert any("跟直播没跑完" in x and "00:01:40" in x for x in logs) and any("时长 00:01:40" in x for x in logs)
    assert load_json(rec.p("live.json"))["status"] == "done"
    # 再处理一次：跟直播已经标成做完了，照平常跳过已有的
    pipeline.prepare(rec, log=logs.append)
    assert got == {"tx": False, "dm": False, "hl": False}


def test_keeps_reviewed_and_full_transcript(tmp_path, monkeypatch):
    """转写已经盖住整个文件的不重转；有人审核过的候选不重新选片（会冲掉审核结果），够长的音频不删。"""
    tx = {"covered": 99.0, "segments": [{"s": 1.0, "e": 3.0, "text": "大家好"}]}
    rec, got = _setup(tmp_path, monkeypatch, tx=tx, cands=[
        {"id": "c01", "start": 10.0, "end": 40.0, "title": "一", "status": "approved"}])
    _wav(rec, 100)
    pipeline.prepare(rec, log=print)
    assert got == {"tx": False, "dm": True, "hl": False} and rec.p("audio.wav").exists()

    # 转写没转完、候选有人动过：提示后面的手动加
    save_json(rec.p("live.json"), {"status": "running"})
    save_json(rec.p("transcript.json"), {"covered": 20.0, "segments": []})
    logs = []
    pipeline.prepare(rec, log=logs.append)
    assert got == {"tx": True, "dm": True, "hl": False} and any("不重新选片" in x for x in logs)


def test_still_recording_keeps_breakpoint(tmp_path, monkeypatch):
    """录播姬还在写这个文件（没有 closed.json、刚改过）：处理完不把跟直播标成做完，跟直播还能接着跟。"""
    rec, got = _setup(tmp_path, monkeypatch, closed=False)

    def transcribe(rec, force=False, log=print):  # 整份重转：音频按现在的文件提取，转写没有跟直播的「转到哪」
        got.update(tx=force)
        _wav(rec, 100)
        save_json(rec.p("transcript.json"), {"backend": "volcengine", "segments": [{"s": 1.0, "e": 3.0, "t": "大家好"}]})

    monkeypatch.setattr(pipeline.asr, "run_transcribe", transcribe)
    pipeline.prepare(rec, log=print)
    assert got["tx"] and load_json(rec.p("live.json"))["status"] == "running"
    # 跟直播续跑从这份转到的地方往后接（按 0 算会清空音频从头再转、句子重复一遍）
    t = load_json(rec.p("transcript.json"))
    assert t["covered_samples"] == 100 * 16000 and t["covered"] == 100.0 and len(t["segments"]) == 1
    # 文件十分钟没动了：当录完了
    old = time.time() - 900
    os.utime(rec.src, (old, old))
    pipeline.prepare(rec, log=print)
    assert load_json(rec.p("live.json"))["status"] == "done"


def test_finished_follow_untouched(tmp_path, monkeypatch):
    """跟直播正常跟完的（live.json done）：不重新探测，照平常跳过已有的。"""
    rec, got = _setup(tmp_path, monkeypatch, live="done")
    pipeline.prepare(rec, log=print)
    assert rec.meta["duration"] == 4.2 and got == {"tx": False, "dm": False, "hl": False}
    assert rec.id == R2


def test_raw_prepare_refuses_while_following(tmp_path, monkeypatch):
    """审核页面「处理录播」：这个文件正在跟（排着、跟着、暂停着）就不处理；跟直播出错停了的可以。"""
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    rec, _ = _setup(tmp_path, monkeypatch)
    jobs = [{"src": str(rec.src), "work": str(rec.work), "state": "running"}]

    class Hook:
        def status(self):
            return {"jobs": jobs}

    seen = []
    monkeypatch.setattr(pipeline, "prepare", lambda r, log=print, style=None, clip=False: seen.append(r.id))
    monkeypatch.setattr("asoul_cut.modules.missing", lambda cfg, cmd: [])
    client = TestClient(create_app(rec.cfg, hook_svc=Hook()))
    r = client.post("/api/raw/prepare", json={"path": str(rec.src)})
    assert r.status_code == 409 and "正在跟直播" in r.json()["detail"]
    jobs[0]["state"] = "error"
    j = client.post("/api/raw/prepare", json={"path": str(rec.src)}).json()
    for _ in range(100):
        if any(x["key"] == j["key"] and x["state"] == "done" for x in client.get("/api/jobs").json()):
            break
        time.sleep(0.05)
    assert len(seen) == 1


def test_reselect_keeps_reviewed(tmp_path, monkeypatch):
    """重新选片（处理录播接着没跟完的、重新转写后）要好几分钟：这期间审核页面里通过的、人切的不被整份写回冲掉，
    和跟直播重算候选一样合并（对得上的沿用编号和审核结果）；没人动过的照常整份换。"""
    from types import SimpleNamespace

    from asoul_cut import highlight

    cfg = _cfg(tmp_path)
    cfg["topics"]["enabled"] = False
    rec = _rec(tmp_path, cfg, cands=[{"id": "c01", "start": 10.0, "end": 40.0, "status": "pending"},
                                     {"id": "c02", "start": 100.0, "end": 130.0, "status": "pending"}])
    new = [{"id": "c01", "start": 10.2, "end": 40.1, "score": 8}, {"id": "c02", "start": 200.0, "end": 230.0, "score": 7}]

    class Finder:
        def __init__(self, rec):
            self.llm, self.style = SimpleNamespace(label="假模型"), {"key": "默认"}

        def run(self):
            # 模型在想的时候，审核页面里通过了 c01、手动切了一条
            store.update(rec, "c01", lambda c: c.update(status="approved", chosen_title="人选的标题"))
            with store.locked(rec):
                doc = store.load(rec)
                doc["candidates"].append({"id": "c03", "start": 300.0, "end": 320.0, "status": "pending", "source": "manual"})
                store.save(rec, doc)
            return [dict(c) for c in new]

    monkeypatch.setattr(highlight, "Finder", Finder)
    highlight.run_highlight(rec, force=True)
    doc = store.load(rec)
    by = {c["id"]: c for c in doc["candidates"]}
    assert by["c01"]["status"] == "approved" and by["c01"]["chosen_title"] == "人选的标题"
    assert by["c03"]["source"] == "manual"
    assert any(c["start"] == 200.0 for c in doc["candidates"]) and not any(c["start"] == 100.0 for c in doc["candidates"])
    assert doc["model"] == "假模型"

    # 没人动过：整份换成这次选的
    store.save(rec, {"candidates": [{"id": "c01", "start": 10.0, "end": 40.0, "status": "pending"}]})
    Finder.run = lambda self: [dict(c) for c in new]
    highlight.run_highlight(rec, force=True)
    assert [(c["id"], c["start"]) for c in store.load(rec)["candidates"]] == [("c01", 10.2), ("c02", 200.0)]


def test_redo_keeps_old_transcript_and_parks_speakers(tmp_path, monkeypatch):
    """跟到一半停了、处理录播整份重转：跟直播转的那份留进 transcript_old（能换回），按编号标的说话人收起来（新转写的编号是另一套）。"""
    from asoul_cut import retx

    old = {"covered": 20.0, "covered_samples": 20 * 16000, "partial": True,
           "segments": [{"s": 1.0, "e": 3.0, "t": "大家好", "spk": "0:1"}]}
    rec, got = _setup(tmp_path, monkeypatch, tx=old)
    save_json(rec.p("transcript_edits.json"), {"edits": [], "speakers": {"0:1": "嘉然"}, "added": []})

    def transcribe(rec, force=False, log=print):
        got.update(tx=force)
        save_json(rec.p("transcript.json"), {"backend": "volcengine", "segments": [{"s": 1.0, "e": 3.0, "t": "大家好", "spk": "0:1"}]})

    monkeypatch.setattr(pipeline.asr, "run_transcribe", transcribe)
    pipeline.prepare(rec, log=print)
    assert got["tx"] and load_json(rec.p("transcript_edits.json"))["speakers"] == {}
    (b,) = retx.backups(rec)
    assert b["why"].startswith("处理录播") and b["n"] == 1
    retx.undo(rec, log=print)  # 换回跟直播那份：标的人也回来
    assert load_json(rec.p("transcript.json"))["covered"] == 20.0
    assert load_json(rec.p("transcript_edits.json"))["speakers"] == {"0:1": "嘉然"}
