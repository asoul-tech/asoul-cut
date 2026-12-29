"""整份重新转写要等跟完（跟直播的进程每块往 transcript.json 追加，两边一起写会互相盖掉）；这里只转 [0, 现在转写到的地方)，
转好放 retx_part.json，跟直播的进程下一轮换上；跟直播没在跑（没人拿着锁）的任务自己换。
"""

import time

from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import correct, retx, topics
from asoul_cut import follow as followmod
from asoul_cut.asr import volcengine
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json


def _wav(rec, sec: float) -> None:
    """跟直播写的 audio.wav（头 44 字节；头里的长度故意写旧的：跟直播每 10 秒才回填一次）。"""
    n = int(sec * 16000)
    with open(rec.p("audio.wav"), "wb") as f:
        f.write(followmod._wav_header(max(0, n - 16000 * 8)) + bytes(n * 2))


def _fake_volc(monkeypatch, seen):
    """假的火山整段转写：每 30 秒一句「重转N秒」，记下送了多长的声音。"""
    def tx(wav, cfg, log, events=None, audio=None):
        assert wav is None
        seen.append(len(audio) / 16000)
        return [{"s": float(k), "e": k + 4.0, "t": f"重转{k}秒", "spk": "0:9"} for k in range(0, int(len(audio) / 16000), 30)]

    monkeypatch.setattr(volcengine, "transcribe", tx)


def _part_setup(tmp_path):
    """跟直播转到 100 秒（每 10 秒一句「旧N」，60 秒以前说话人 0:1、以后 60:1），跟直播停着（没有进程拿着锁）。"""
    cfg = _cfg(tmp_path)
    cfg["asr"]["backend"] = "volcengine"
    cfg["topics"]["enabled"] = False
    cfg["correct"]["enabled"] = False
    segs = [{"s": float(k), "e": k + 3.0, "t": f"旧{k}", "spk": "0:1" if k < 60 else "60:1"} for k in range(0, 100, 10)]
    rec = _rec(tmp_path, cfg, dur=5.0, segs=segs, cands=[])
    rec.src.write_bytes(b"FLV")
    save_json(rec.p("transcript.json"), {"backend": "volcengine", "partial": True, "covered": 100.0, "segments": segs})
    save_json(rec.p("live.json"), {"status": "running"})
    save_json(rec.p("transcript_edits.json"), {"edits": [{"s": 70.0, "orig": "旧70", "text": "改过的70", "deleted": False}],
                                               "speakers": {"0:1": "嘉然", "60:1": "乃琳"}, "added": [], "added_seq": 0})
    return rec, segs


def test_run_part_applies_directly_and_undo(tmp_path, monkeypatch):
    """跟直播停着：任务自己换上；「换回上一份」只换回那一段，能来回换。"""
    rec, old = _part_setup(tmp_path)
    _wav(rec, 100)
    seen = []
    _fake_volc(monkeypatch, seen)
    plan = retx.plan(rec)
    assert plan["following"] and plan["part"]["upto"] == 100.0 and plan["part"]["n"] == 10 and plan["part"]["cost"] is not None
    assert plan["duration"] == 100.0  # 跟直播中整份的估价按转写到的地方算（meta 的时长是开始跟时量的）
    rep = retx.run_part(rec, log=print)
    assert seen == [100.0] and rep["applied"] and rep["old"]["n"] == 10 and rep["new"]["n"] == 4
    t = load_json(rec.p("transcript.json"))
    assert [s["t"] for s in t["segments"]] == ["重转0秒", "重转30秒", "重转60秒", "重转90秒"]
    assert t["partial"] and t["covered"] == 100.0 and rec.p("transcript.srt").exists()
    assert not rec.p(retx.PART).exists() and not rec.p(retx.PART_DONE).exists()
    assert load_json(rec.p("transcript_edits.json"))["speakers"] == {}  # 换掉的那段用过的编号收起来了（新的编号是另一套）

    rep = retx.undo(rec, log=print)
    assert rep["part"] and rep["applied"] and rep["now"]["n"] == 10
    assert load_json(rec.p("transcript.json"))["segments"] == old
    assert load_json(rec.p("transcript_edits.json"))["speakers"] == {"0:1": "嘉然", "60:1": "乃琳"}
    (bk,) = retx.backups(rec)  # 换回来的那份删了，刚才那段留一份：能再换回来
    assert bk["why"] == "换回旧转写前" and bk["upto"] == 100.0 and bk["n"] == 4
    retx.undo(rec, log=print)
    assert [s["t"] for s in load_json(rec.p("transcript.json"))["segments"]][0] == "重转0秒"


def test_apply_part_keeps_tail_topics_ai(tmp_path):
    """只换 [0, upto)：后面的句子、编号、整批标的人、改字不动；话题时间线按时间换到新句子上；AI 修正拼上新句子的、修到第几句跟着换。"""
    rec, old = _part_setup(tmp_path)
    st = {"done_line": 9, "open_start": 10, "open": [], "closed": [
        {"id": 1, "kind": "闲聊", "title": "开场", "start_line": 0, "end_line": 4, "start": 0.0, "end": 43.0},
        {"id": 2, "kind": "游戏", "title": "打游戏", "start_line": 5, "end_line": 9, "start": 50.0, "end": 93.0,
         "refs": [{"topic": 1, "line": 2, "t": 20.0, "note": "开场说的"}]}]}
    st["fp"] = topics.fingerprint(old)
    topics.save(rec, st)
    save_json(rec.p(correct.FILE), {"covered": 8, "fp": correct._fp(old, 8), "fixes": [{"s": 70.0, "raw": "旧70", "t": "AI70"}]})
    new = [{"s": float(k), "e": k + 2.0, "t": f"新{k}", "spk": "0:2"} for k in (1, 12, 25, 33, 41, 52)]
    save_json(rec.p(retx.PART), {"kind": "redo", "upto": 55.0, "why": "重转已转完的部分前", "segments": new,
                                 "speakers": {"0:2": {"member": "嘉然"}}, "fixes": [{"s": 12.0, "raw": "新12", "t": "AI12"}],
                                 "ai_ok": True, "origin": [{"t0": 0.0, "t1": 55.0, "src": "self"}]})
    rep = retx.apply_pending(rec, log=print)
    assert rep["old"]["n"] == 6 and rep["new"]["n"] == 6 and rep["parked_speakers"] == 1
    t = load_json(rec.p("transcript.json"))
    segs = t["segments"]
    assert [s["t"] for s in segs] == [f"新{k}" for k in (1, 12, 25, 33, 41, 52)] + ["旧60", "旧70", "旧80", "旧90"]
    assert t["speakers"] == {"0:2": {"member": "嘉然"}} and "origin" not in t
    ed = load_json(rec.p("transcript_edits.json"))
    assert ed["speakers"] == {"60:1": "乃琳"} and ed["edits"][0]["s"] == 70.0
    # 话题：第一个是新的 0–4 句（0–43 秒），第二个从 50 秒以后的第一句（新52）到最后；回扣的 20 秒那句换成 25 秒那句
    st2 = load_json(rec.p("topics.json"))
    assert [(x["start_line"], x["end_line"]) for x in st2["closed"]] == [(0, 4), (5, 9)]
    assert st2["closed"][1]["refs"][0]["line"] == 2 and st2["closed"][1]["start"] == 52.0 and topics.matches(st2, segs)
    # AI 修正：原来修到第 8 句（换掉的 6 句 + 后面 2 句）→ 新的 6 句 + 后面 2 句
    ai = load_json(rec.p(correct.FILE))
    assert ai["covered"] == 8 and ai["fp"] == correct._fp(segs, 8) and {f["t"] for f in ai["fixes"]} == {"AI70", "AI12"}
    (bk,) = retx.backups(rec)
    assert bk["upto"] == 55.0 and bk["n"] == 6
    # 新那段没修成（ai_ok 假）：从头修
    save_json(rec.p(retx.PART), {"kind": "redo", "upto": 55.0, "segments": new, "ai_ok": False})
    retx.apply_pending(rec, log=print)
    assert load_json(rec.p(correct.FILE))["covered"] == 0


def test_apply_part_dropped_when_transcript_redone(tmp_path):
    """重转好的那段比现在的转写还长（跟直播 --force 从头来过）：不换，扔掉。"""
    rec, old = _part_setup(tmp_path)
    save_json(rec.p(retx.PART), {"kind": "redo", "upto": 300.0, "segments": [{"s": 1.0, "e": 2.0, "t": "x"}]})
    assert retx.apply_pending(rec, log=print) == {"dropped": True}
    assert not rec.p(retx.PART).exists() and load_json(rec.p("transcript.json"))["segments"] == old


def test_time_map():
    a, b, c, d = ({"s": float(i * 10), "e": i * 10 + 5.0, "t": str(i)} for i in range(4))
    x, y = {"s": 3.0, "e": 8.0, "t": "x"}, {"s": 12.0, "e": 14.0, "t": "y"}
    f = retx.time_map([a, b, c, d], [x, y, c, d])
    assert f(2) == 2 and f(3) == 3  # 还在的按对象认
    assert f(0) == 0 and f(0, end=True) == 0  # a（0–5 秒）换掉了：从它开始 = 开始不早于 0 秒的第一句 x；到它为止 = 5 秒之前开始的最后一句 x
    assert f(1) == 1 and f(1, end=True) == 1  # b（10–15 秒）→ y
    assert f(-1) == -1 and f(4) == 4 and f(4, end=True) == 3


def test_part_api(tmp_path, monkeypatch):
    rec, old = _part_setup(tmp_path)
    _wav(rec, 100)
    _fake_volc(monkeypatch, [])
    monkeypatch.setattr("asoul_cut.modules.missing", lambda cfg, cmd: [])
    jobs = [{"src": str(rec.src), "state": "running"}]

    class Hook:
        def status(self):
            return {"jobs": jobs}

    c = TestClient(create_app(rec.cfg, hook_svc=Hook()))
    d = c.get(f"/api/recs/{R2}/retx").json()
    assert d["following"] and d["part"]["upto"] == 100.0 and not d["part"]["pending"] and not d["part"]["why"]
    r = c.post(f"/api/recs/{R2}/retx", json={})
    assert r.status_code == 409 and "重转已转完的部分" in r.json()["detail"]
    job = c.post(f"/api/recs/{R2}/retx", json={"part": True}).json()
    for _ in range(100):
        j = next((x for x in c.get("/api/jobs").json() if x["key"] == job["key"]), None)
        if j and j["state"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert j["state"] == "done" and j["result"]["new"]["n"] == 4, j
    assert c.get(f"/api/recs/{R2}/retx").json()["backups"][0]["upto"] == 100.0
    r = c.post(f"/api/recs/{R2}/retx/undo").json()  # 跟直播中也能换回只换了一段的
    assert r["part"] and load_json(rec.p("transcript.json"))["segments"] == old
    # 重转好、还没换上的：不让再点
    save_json(rec.p(retx.PART), {"kind": "redo", "upto": 50.0, "segments": []})
    assert c.get(f"/api/recs/{R2}/retx").json()["part"]["pending"]["upto"] == 50.0
    assert c.post(f"/api/recs/{R2}/retx", json={"part": True}).status_code == 409
    rec.p(retx.PART).unlink()
    # 跟直播用本地模型的：不让重转
    rec.cfg["asr"]["backend"] = "qwen3"
    r = c.post(f"/api/recs/{R2}/retx", json={"part": True})
    assert r.status_code == 400 and "火山" in r.json()["detail"]
    # 没在跟直播的：用整份重新转写
    jobs.clear()
    save_json(rec.p("live.json"), {"status": "done"})
    r = c.post(f"/api/recs/{R2}/retx", json={"part": True})
    assert r.status_code == 409 and "没在跟直播" in r.json()["detail"]
