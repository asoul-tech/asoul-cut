"""实时模式断点续跑与录播姬 Webhook 接收端。"""

import copy
import wave

import numpy as np
import pytest

from asoul_cut.config import DEFAULTS
from asoul_cut.follow import SR, WavWriter, run_lock
from asoul_cut.hook import Hook, create_app
from asoul_cut.session import Recording, read_record_info, work_dir_for


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    return cfg


def _pcm(n: int, start: int = 0) -> bytes:
    return (np.arange(start, start + n) % 30000).astype(np.int16).tobytes()


def _read_wav(path):
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, SR)
        return w.readframes(w.getnframes())


def test_wav_writer_resume(tmp_path):
    path = tmp_path / "audio.wav"
    w = WavWriter(path)
    w.write(_pcm(3 * SR))
    w.close()
    assert _read_wav(path) == _pcm(3 * SR)

    # 续跑：只保留已转写的 1 秒，后面接着写
    w = WavWriter(path, keep=SR)
    w.write(_pcm(SR // 2, start=99))
    w.close()
    assert _read_wav(path) == _pcm(SR) + _pcm(SR // 2, start=99)


def test_wav_writer_pads_missing_audio(tmp_path):
    path = tmp_path / "audio.wav"
    w = WavWriter(path)
    w.write(_pcm(SR))
    w.f.close()  # 模拟进程被杀：头部长度没回填
    w = WavWriter(path, keep=2 * SR)
    w.close()
    data = _read_wav(path)
    assert data[: 2 * SR] == _pcm(SR) and data[2 * SR :] == bytes(2 * SR)


def test_run_lock(tmp_path):
    rec = Recording(src=tmp_path / "a.flv", work=tmp_path / "w", cfg=_cfg(tmp_path))
    with run_lock(rec):
        with pytest.raises(RuntimeError):
            with run_lock(rec):
                pass
    with run_lock(rec):  # 释放后能再拿到
        pass


def test_read_record_info_partial(tmp_path):
    x = tmp_path / "a.xml"
    x.write_text('<?xml version="1.0" encoding="utf-8"?><i><BililiveRecorder version="2"', encoding="utf-8")
    assert read_record_info(x) == {}
    x.write_text('<?xml version="1.0" encoding="utf-8"?>\n<i>\n<BililiveRecorderRecordInfo roomid="1" name="乃琳" />\n'
                 '<d p="1.0,1,25,16777215,0,0,0,0" user="u">哈</d>\n', encoding="utf-8")
    assert read_record_info(x)["name"] == "乃琳"


class FakeRunner:
    def __init__(self):
        self.submitted = []
        self.jobs = {}

    def submit(self, src, reason):
        self.submitted.append(src)
        return {"state": "queued"}

    def positions(self):
        return {}

    def limit(self):
        return 3


REL = "22625027-乃琳Queen/录制-22625027-20260109-221428-976-【突击】测试.flv"


def _event(typ, eid, **data):
    return {"EventType": typ, "EventId": eid, "EventTimestamp": "2026-10-04T20:00:00+08:00",
            "EventData": {"RoomId": 22625027, "Name": "乃琳Queen", "Title": "测试", "SessionId": "s"} | data}


def test_hook_file_events(tmp_path):
    cfg = _cfg(tmp_path)
    runner = FakeRunner()
    hook = Hook(cfg, runner, log=lambda s: None)
    src = (tmp_path / "rec" / REL).resolve()

    assert "加入跟随队列" in hook.handle(_event("FileOpening", "e1", RelativePath=REL))
    assert runner.submitted == [src]
    assert "重复" in hook.handle(_event("FileOpening", "e1", RelativePath=REL))
    assert len(runner.submitted) == 1

    assert "收尾" in hook.handle(_event("FileClosed", "e2", RelativePath=REL, FileSize=1, Duration=2.5))
    closed = work_dir_for(cfg, src) / "closed.json"
    assert closed.exists() and closed.parent.name == "22625027-20260109-221428"

    assert hook.handle(_event("StreamStarted", "e3")) == "已记录"
    assert "Webhook V2" in hook.handle({"RoomId": 1})  # V1 格式


def test_hook_room_filter_and_missing_dir(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["hook"]["rooms"] = [22637261]
    runner = FakeRunner()
    hook = Hook(cfg, runner, log=lambda s: None)
    assert "忽略" in hook.handle(_event("FileOpening", "e1", RelativePath=REL))

    cfg["hook"]["rooms"], cfg["hook"]["recorder_dir"] = [], ""
    hook = Hook(cfg, runner, log=lambda s: None)
    assert "recorder_dir" in hook.handle(_event("FileOpening", "e2", RelativePath=REL))
    assert runner.submitted == []


def test_hook_http(tmp_path):
    from fastapi.testclient import TestClient

    runner = FakeRunner()
    hook = Hook(_cfg(tmp_path), runner, log=lambda s: None)
    client = TestClient(create_app(hook, runner))
    r = client.post("/bililive", json=_event("FileOpening", "e1", RelativePath=REL))
    assert r.status_code == 200 and r.json()["ok"]
    status = client.get("/api/status").json()
    assert status["events"][0]["event"] == "FileOpening"


def test_review_heat_while_recording(tmp_path):
    """实时模式收尾前没有 danmaku.json，审核界面的热度图直接读录播姬正在写的 XML。"""
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app
    from asoul_cut.session import save_json

    cfg = _cfg(tmp_path)
    src = tmp_path / "rec" / "录制-1-20261004-203326-837-测试.flv"
    src.parent.mkdir(parents=True)
    lines = [f'<d p="{t}.0,1,25,16777215,0,0,0,0" user="u">哈哈哈</d>' for t in range(30)]
    src.with_suffix(".xml").write_text('<?xml version="1.0" encoding="utf-8"?>\n<i>\n' + "\n".join(lines) + "\n",
                                       encoding="utf-8")
    work = work_dir_for(cfg, src)
    work.mkdir(parents=True)
    save_json(work / "meta.json", {"duration": 4.0, "source": str(src)})

    client = TestClient(create_app(cfg))
    r = client.get(f"/api/recs/{work.name}/heat", params={"t0": 0, "t1": 40})
    assert r.status_code == 200
    assert sum(r.json()["count"]) == 30  # 录制中的 XML 没闭合也能读全，时长按最新弹幕算


def test_publish_keeps_review_state(tmp_path):
    """实时模式反复重算候选：id 不变、预览和审核结果不丢、审核过的和人工添加的不会被挤掉。"""
    from asoul_cut import store
    from asoul_cut.follow import publish

    rec = Recording(src=tmp_path / "a.flv", work=tmp_path / "w", cfg=_cfg(tmp_path))

    def cand(s, e, title):
        return {"start": s, "end": e, "title": title, "score": 0.5}

    publish(rec, [cand(100, 130, "甲"), cand(300, 340, "乙")], partial=True)
    doc = store.load(rec)
    assert [(c["id"], c["title"]) for c in doc["candidates"]] == [("c01", "甲"), ("c02", "乙")]

    # 审核界面：甲通过并改了入点，乙生成了预览，另外人工加了一个
    store.update(rec, "c01", lambda c: c.update(status="approved", ai_range=[100, 130], start=95))
    store.update(rec, "c02", lambda c: c.update(preview={"file": "previews/c02.mp4", "offset": 285, "duration": 70}))
    doc = store.load(rec)
    doc["candidates"].append({"id": "c03", "start": 500, "end": 520, "title": "手动", "status": "pending",
                              "source": "manual"})
    store.save(rec, doc)

    # 下一个窗口：新候选出现在甲之前，甲乙再次出现
    publish(rec, [cand(50, 80, "丙"), cand(100, 130, "甲"), cand(300, 340, "乙")], partial=True)
    got = {c["title"]: c for c in store.load(rec)["candidates"]}
    assert got["甲"]["id"] == "c01" and got["甲"]["status"] == "approved" and got["甲"]["start"] == 95
    assert got["乙"]["id"] == "c02" and got["乙"]["preview"]["file"] == "previews/c02.mp4"
    assert got["丙"]["id"] == "c04" and got["丙"]["status"] == "pending"
    assert got["手动"]["id"] == "c03"

    # 收尾重排：甲和丙都没进最终名单 → 甲（已通过）和手动的保留，丙（待定）去掉
    publish(rec, [dict(cand(300, 340, "乙"), id="c01", status="pending")], partial=False)
    got = {c["title"]: c for c in store.load(rec)["candidates"]}
    assert set(got) == {"甲", "乙", "手动"}
    assert got["乙"]["id"] == "c02" and got["甲"]["id"] == "c01"


def test_finalize_marks_dropped(tmp_path):
    """定稿按时长取前 K 个，其余标落选、不删；审核过的不会落选。"""
    from asoul_cut import store
    from asoul_cut.danmaku import Danmaku
    from asoul_cut.follow import publish
    from asoul_cut.highlight import Finder, top_k_for

    cfg = _cfg(tmp_path)
    h = cfg["highlight"]
    assert top_k_for(h, 12 * 60) == 3 and top_k_for(h, 66 * 60) == 13 and top_k_for(h, 5 * 3600) == 30

    rec = Recording(src=tmp_path / "a.flv", work=tmp_path / "w", cfg=cfg)
    f = Finder.__new__(Finder)  # 不连 Ollama：只测打分、去重、定稿
    f.rec, f.cfg, f.h, f.duration = rec, cfg, h, 12 * 60
    f.segs, f.dm = [], Danmaku([], 12 * 60, cfg)
    f.rerank = lambda cands, log=print: None
    f.raw_log = open(tmp_path / "raw.jsonl", "w", encoding="utf-8")
    raw = [{"start": 60.0 * i, "end": 60.0 * i + 30, "title": f"t{i}", "summary": "", "reason": "", "category": "其他",
            "llm_score": i, "source": "llm"} for i in range(1, 9)]
    # 实时模式边播边出：先把 8 个都发出去，审核的人通过了分最低的 t1
    publish(rec, [f.score(dict(c)) for c in raw], partial=True)
    t1 = next(c for c in store.load(rec)["candidates"] if c["title"] == "t1")
    store.update(rec, t1["id"], lambda c: c.update(status="approved"))

    out = f.finalize([dict(c) for c in raw], log=lambda m: None)
    assert len(out) == 8 and sum(not c.get("dropped") for c in out) == 3
    assert {c["title"] for c in out if not c.get("dropped")} == {"t6", "t7", "t8"}
    publish(rec, out, partial=False)
    got = {c["title"]: c for c in store.load(rec)["candidates"]}
    assert len(got) == 8 and got["t1"]["status"] == "approved" and "dropped" not in got["t1"]
    assert got["t2"].get("dropped") and not got["t8"].get("dropped")


def test_review_merges_files_of_one_stream(tmp_path):
    """录播姬断流重连 / 分段产生的多个文件：审核界面合成一场，时间按开播后算。"""
    from fastapi.testclient import TestClient

    from asoul_cut import store
    from asoul_cut.review.server import create_app
    from asoul_cut.session import save_json

    cfg = _cfg(tmp_path)
    root = tmp_path / "work"

    def make(rid, dur, cands, partial=False):
        w = root / rid
        w.mkdir(parents=True)
        save_json(w / "meta.json", {"duration": dur, "source": str(tmp_path / f"{rid}.flv"),
                                    "record_info": {"roomid": rid.split("-")[0], "name": "嘉然今天吃什么", "title": "测试"}})
        rec = Recording(src=tmp_path / f"{rid}.flv", work=w, cfg=cfg)
        store.save(rec, {"partial": partial, "updated": "21:00:00", "candidates": [
            {"id": f"c{i:02d}", "start": s, "end": s + 30, "status": "pending", "title": f"{rid}-{s}"}
            for i, s in enumerate(cands, 1)]})

    make("22637261-20261004-202115", 708.6, [596, 100])  # 20:21:15 开始，12 分钟
    make("22637261-20261004-203326", 3961.4, [260], partial=True)  # 23 秒后接上
    make("22637261-20261005-203000", 600, [50])  # 第二天：另一场
    make("22625027-20261004-203400", 600, [70])  # 别的房间

    client = TestClient(create_app(cfg))
    recs = client.get("/api/recs").json()
    assert len(recs) == 3
    merged = next(r for r in recs if r["files"] == 2)
    assert merged["id"] == "22637261-20261004-202115" and merged["total"] == 3 and merged["partial"]

    d = client.get("/api/streams/22637261-20261004-203326").json()  # 用第二个文件的 id 也能找到这一场
    assert d["id"] == "22637261-20261004-202115"
    assert [p["offset"] for p in d["parts"]] == [0, 731]
    assert [(c["key"], c["offset"] + c["start"]) for c in d["candidates"]] == [
        ("22637261-20261004-202115/c02", 100), ("22637261-20261004-202115/c01", 596),
        ("22637261-20261004-203326/c01", 991)]


def test_follow_feeds_topics(tmp_path, monkeypatch):
    """实时模式：每转写完 block_sec 秒分一次话题、写 topics.json；定位参考最新的话题，结尾落在还在聊的话题里的候选
    标 unfinished，话题更新后重标，定稿时都去掉。转写、模型、音频都用假的。"""
    import re

    from asoul_cut import follow, highlight, llm, media, render, topics
    from asoul_cut.session import load_json, save_json

    cfg = _cfg(tmp_path)
    cfg["asr"].update(backend="qwen3", chunk_sec=60)
    cfg["highlight"].update(window_sec=120, overlap_sec=30, merge=False, long=False)
    cfg["topics"].update(block_sec=60, confirm_sec=60)
    src = tmp_path / "a.flv"
    src.write_bytes(b"")
    rec = Recording(src=src, work=tmp_path / "w", cfg=cfg)
    rec.work.mkdir()
    save_json(rec.p("meta.json"), {"duration": 0.0, "source": str(src)})

    class Audio:  # 4 块、每块 60 秒，读完就算录制结束
        def __init__(self, *a, **kw):
            self.chunks, self.buf, self.ended, self.last_data = [np.zeros(60 * SR, np.float32) for _ in range(4)], b"", False, 0

        def take(self):
            out = self.chunks.pop(0) if self.chunks else np.zeros(0, np.float32)
            self.ended = not self.chunks
            return out

        def stop(self):
            pass

    class Tr:  # 每 20 秒一句：第 i 句从 20i 秒开始
        uses_hotwords = False

        def __call__(self, block, t0):
            return [{"s": t0 + k, "e": t0 + k + 4, "t": f"第{int(t0 + k)}秒"} for k in range(0, int(len(block) / SR), 20)]

        def trim(self):
            pass

        def close(self):
            pass

    class Fake:
        def __init__(self, fn):
            self.fn, self.prompts, self.label, self.concurrency = fn, [], "假模型", 1

        def check(self):
            pass

        def chat_json(self, system, prompt, schema, **kw):
            self.prompts.append(prompt)
            return self.fn(prompt)

    def topic_out(p):  # 第 6 句（120 秒）开始换话题
        lo, upto = int(re.search(r"从第 (\d+) 行开始", p)[1]), max(int(x) for x in re.findall(r"^#(\d+) ", p, re.M))
        out = [{"start_line": lo, "title": f"话题{lo}", "summary": "", "kind": "杂谈", "refs": []}]
        return {"topics": out + ([{"start_line": 6, "title": "话题6", "summary": "", "kind": "杂谈", "refs": []}]
                                 if lo < 6 <= upto else [])}

    def hl_out(p):
        m = re.search(r"行号范围 (\d+)–(\d+)", p)
        if not m:  # 全局重排
            return {"ranks": []}
        lo, hi = int(m[1]), int(m[2])
        return {"highlights": [{"start_line": min(lo + 1, hi), "end_line": max(hi - 1, lo), "title": f"第{lo}句起",
                                "summary": "", "reason": "", "category": "杂谈", "score": 7}]}

    tfake, hfake = Fake(topic_out), Fake(hl_out)
    monkeypatch.setattr(topics, "make_llm", lambda cfg, task, name=None: tfake)
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: hfake)
    monkeypatch.setattr(follow, "LiveAudio", Audio)
    monkeypatch.setattr(follow, "load_transcriber", lambda cfg, log, live=False: Tr())
    monkeypatch.setattr(follow, "quiet_cut", lambda a, search_sec=5.0: len(a))
    monkeypatch.setattr(follow, "merge_across", lambda rec, log=print: 0)
    monkeypatch.setattr(llm, "Ollama", type("O", (), {"__init__": lambda s, c: None, "unload_others": lambda s, keep=(): None}))
    monkeypatch.setattr(media, "probe", lambda cfg, p: {"duration": 240.0})
    monkeypatch.setattr(render, "render_preview", lambda rec, c, force=False: None)
    shots = []
    orig = follow.publish
    monkeypatch.setattr(follow, "publish", lambda r, cands, partial: shots.append(
        (partial, [(c["title"], c.get("unfinished", False), c.get("snap", {}).get("topic")) for c in cands])) or orig(r, cands, partial))

    follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)

    st = load_json(rec.p("topics.json"))
    assert [t["title"] for t in st["closed"]] == ["话题0", "话题6"] and st["open"] == [] and rec.has("topics.txt")
    assert len(tfake.prompts) == 5 and "直播到这里结束了" in tfake.prompts[-1]  # 60、120、180、240 秒各一次，收尾一次
    # 120 秒问第一个窗口时只有一个还在聊的话题：候选起点补到话题开头，标还在聊
    assert shots[0] == (True, [("第0句起", True, "话题0")])
    # 180 秒话题6 开始了，候选所在的话题0 不再是最后一个：重标
    assert shots[1] == (True, [("第0句起", False, "话题0")])
    # 240 秒问第二个窗口时话题0 已经结束、话题6 还在聊
    assert "T1 [00:00:00–00:01:44] 杂谈｜话题0" in hfake.prompts[1] and "（还在聊，后面可能还有）" in hfake.prompts[1]
    assert shots[2][1][1][1] is True
    assert not shots[-1][0] and not any(u for _, u, _ in shots[-1][1])  # 定稿：都不标
