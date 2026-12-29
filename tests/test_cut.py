"""多段拼接、相邻候选合并、人工改字。"""

import copy

import pytest

from asoul_cut import cut, store
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, save_json
from asoul_cut.transcript import apply_edits, load_edited, write_ass

R1, R2 = "22637261-20261004-202115", "22637261-20261004-203326"


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["subtitle"]["lyrics"] = False
    return cfg


def _rec(tmp_path, cfg, rid=R2, dur=3961.4, segs=None, cands=None, acodec="aac") -> Recording:
    w = tmp_path / "work" / rid
    w.mkdir(parents=True, exist_ok=True)
    save_json(w / "meta.json", {"duration": dur, "width": 1920, "height": 1080, "fps": 60.0, "acodec": acodec,
                                "source": str(tmp_path / f"{rid}.flv"),
                                "record_info": {"roomid": rid.split("-")[0], "name": "嘉然今天吃什么", "title": "测试"}})
    rec = Recording(src=tmp_path / f"{rid}.flv", work=w, cfg=cfg)
    save_json(w / "transcript.json", {"segments": segs or []})
    if cands is not None:
        store.save(rec, {"candidates": cands})
    return rec


def test_layout_timeline(tmp_path):
    """转场时前后两段重叠 T 秒；字幕在重叠正中间换；成片总长 = 各段之和 − (n−1)·T。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    c = {"start": 100, "end": 160, "parts": [{"s": 100, "e": 110}, {"s": 120, "e": 140}, {"s": 150, "e": 160}],
         "transition": {"type": "fade", "sec": 0.5}}
    pieces, kind, T = cut.layout(rec, c)
    assert kind == "fade" and T == 0.5
    assert [p.out for p in pieces] == [0, 9.5, 29.0]
    assert [(p.lo, p.hi) for p in pieces] == [(0, 9.75), (9.75, 29.25), (29.25, 39.0)]
    assert cut.total(pieces) == 39.0

    # 只有一段：没有转场；转场不长过最短一段的一半；none 是硬切
    assert cut.layout(rec, {"start": 1, "end": 5})[1:] == ("none", 0.0)
    c["parts"][1] = {"s": 120, "e": 120.6}
    assert cut.layout(rec, c)[2] == pytest.approx(0.3)
    c["transition"] = {"type": "none"}
    pieces, kind, T = cut.layout(rec, c)
    assert (kind, T) == ("none", 0.0) and [p.out for p in pieces] == [0, 10, pytest.approx(10.6)]


def test_validate_parts(tmp_path):
    rec = _rec(tmp_path, _cfg(tmp_path))
    assert cut.validate(rec, [{"rid": R2, "s": 10, "e": 20}, {"rid": "other", "s": 0, "e": 5}]) == [
        {"s": 10, "e": 20}, {"rid": "other", "s": 0, "e": 5}]
    with pytest.raises(ValueError):  # 同一文件里倒着排 / 重叠
        cut.validate(rec, [{"s": 10, "e": 20}, {"s": 15, "e": 30}])
    with pytest.raises(ValueError):  # 太短
        cut.validate(rec, [{"s": 10, "e": 10.2}])
    with pytest.raises(ValueError):  # 第一段不在本文件
        cut.validate(rec, [{"rid": "other", "s": 0, "e": 5}, {"s": 10, "e": 20}])
    assert cut.own_range(rec, [{"s": 10, "e": 20}, {"rid": "other", "s": 0, "e": 5}, {"s": 30, "e": 40}]) == (10, 40)


def test_filter_graph(tmp_path):
    cfg = _cfg(tmp_path)
    r1 = _rec(tmp_path, cfg, rid=R1, dur=708.6, acodec=None)
    _rec(tmp_path, cfg, rid=R2)
    c = {"start": 650, "end": 662.5, "parts": [{"s": 650, "e": 662.5}, {"rid": R2, "s": 260, "e": 275}],
         "transition": {"type": "fadewhite", "sec": 0.6}}
    pieces, kind, T = cut.layout(r1, c)
    args, graph = cut.filter_graph(pieces, kind, T, (1920, 1080), 60, "clip.ass")
    assert args.count("-i") == 2 and args[args.index("-i") + 1].endswith(f"{R1}.flv")
    assert "xfade=transition=fadewhite:duration=0.600:offset=11.900[vc]" in graph
    assert "acrossfade=n=2:d=0.600[a]" in graph
    assert "anullsrc" in graph  # 第一段没有音轨，补静音
    assert graph.endswith("[vc]subtitles=clip.ass[v]")
    c["transition"] = {"type": "none"}
    _, graph = cut.filter_graph(*cut.layout(r1, c), (1920, 1080), 60, None)
    assert "concat=n=2:v=1:a=1[vc][a]" in graph and graph.endswith("[vc]null[v]")


def test_edits_overlay(tmp_path):
    """改字叠加在转写上，不动 transcript.json；改回原文 = 还原；清空 = 删掉。"""
    segs = [{"s": 1.0, "e": 2.0, "t": "然然可爱"}, {"s": 3.0, "e": 4.0, "t": "奶爷好"}]
    rec = _rec(tmp_path, _cfg(tmp_path), segs=segs)
    assert store.set_edit(rec, 3.0, "奶爷好", text="乃琳好")["text"] == "乃琳好"
    store.set_edit(rec, 1.0, "然然可爱", text="  ")
    got = load_edited(rec)
    assert got[0]["deleted"] and got[0]["t"] == "然然可爱"
    assert got[1] == {"s": 3.0, "e": 4.0, "t": "乃琳好", "orig": "奶爷好", "edited": True}
    assert rec.p("transcript.json").read_text(encoding="utf-8").count("奶爷好") == 1  # 原文没动
    # 只恢复删掉的那句；另一句改回原文 = 去掉修改
    store.set_edit(rec, 1.0, "然然可爱", deleted=False)
    assert store.set_edit(rec, 3.0, "奶爷好", text="奶爷好") is None
    assert load_edited(rec) == segs
    # 转写重跑过、原文对不上的修改不生效
    assert apply_edits(segs, [{"s": 3.0, "orig": "别的字", "text": "x"}]) == segs


def test_clip_segments_parts_and_edits(tmp_path, monkeypatch):
    """多段候选的字幕换算到成片时间轴；删掉的句子不上字幕；人工改过的字不被歌词纠错覆盖；改字后认歌缓存失效。"""
    from asoul_cut import lyrics, render

    cfg = _cfg(tmp_path)
    segs = [{"s": 100.0, "e": 103.0, "t": "第一句"}, {"s": 104.0, "e": 106.0, "t": "第二句"},
            {"s": 112.0, "e": 115.0, "t": "剪掉的"}, {"s": 121.0, "e": 124.0, "t": "第三句"}]
    rec = _rec(tmp_path, cfg, segs=segs)
    c = {"id": "c01", "start": 100, "end": 125, "parts": [{"s": 100, "e": 108}, {"s": 120, "e": 125}],
         "transition": {"type": "fade", "sec": 0.5}}
    store.set_edit(rec, 104.0, "第二句", deleted=True)
    got, _ = render.clip_segments(rec, c, log=lambda m: None)
    assert [(s["t"], s["s"], s["lo"], s["hi"]) for s in got] == [("第一句", 0.0, 0.0, 7.75), ("第三句", 8.5, 7.75, 12.5)]

    cfg["subtitle"]["lyrics"] = True
    calls = []

    def fake(ss, lib, log=print, raise_errors=False):
        calls.append(1)
        return [dict(s, t="歌词原文", song="某歌") for s in ss], [{"name": "某歌", "artist": "x", "fixed": []}]

    monkeypatch.setattr(lyrics, "correct", fake)
    monkeypatch.setattr(lyrics.Library, "__init__", lambda self, folder: setattr(self, "songs", [1]))
    store.set_edit(rec, 121.0, "第三句", text="人工改的")
    got, songs = render.clip_segments(rec, c, log=lambda m: None)
    assert [s["t"] for s in got] == ["歌词原文", "人工改的"] and got[1]["song"] == "某歌"
    render.clip_segments(rec, c, log=lambda m: None)
    assert len(calls) == 1  # 缓存
    store.set_edit(rec, 100.0, "第一句", text="再改一句")
    render.clip_segments(rec, c, log=lambda m: None)
    assert len(calls) == 2  # 改了字重认


def test_write_ass_clips_to_piece_window(tmp_path):
    out = tmp_path / "a.ass"
    write_ass([{"s": -1.0, "e": 2.0, "t": "前一段的", "lo": 0.0, "hi": 1.5},
               {"s": 1.0, "e": 4.0, "t": "后一段的", "lo": 1.5, "hi": 4.0}], out, 1920, 1080, "Microsoft YaHei", t1=4.0)
    ev = [l for l in out.read_text(encoding="utf-8-sig").splitlines() if l.startswith("Dialogue")]
    assert ev[0].startswith("Dialogue: 0,0:00:00.00,0:00:01.50") and ev[1].startswith("Dialogue: 0,0:00:01.50,0:00:04.00")


class FakeLLM:
    def __init__(self, pairs=None, fail=False):
        self.pairs, self.fail, self.prompts = pairs or [], fail, []

    def chat_json(self, system, prompt, schema, **kw):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("连不上")
        return {"pairs": self.pairs}


def _finder(tmp_path, llm):
    from asoul_cut.danmaku import Danmaku
    from asoul_cut.highlight import Finder

    cfg = _cfg(tmp_path)
    f = Finder.__new__(Finder)
    f.rec = _rec(tmp_path, cfg)
    f.cfg, f.h, f.duration, f.header, f.llm = cfg, cfg["highlight"], 3600, "", llm
    f.segs, f.dm = [], Danmaku([], 3600, cfg)
    f.raw_log = open(tmp_path / "raw.jsonl", "w", encoding="utf-8")
    return f


def _cand(s, e, title, score=5):
    return {"start": s, "end": e, "start_line": None, "end_line": None, "title": title, "summary": title,
            "reason": title, "category": "搞笑", "llm_score": score, "source": "llm"}


def test_merge_adjacent(tmp_path):
    """相邻候选一次问完：前两种关系才合并；中间不留的剪掉成多段；连着几对都该合的合成一个；编号写成 01 也认。"""
    cands = [_cand(100, 150, "甲"), _cand(160, 200, "乙", 8), _cand(201, 230, "丙"), _cand(400, 430, "丁"),
             _cand(440, 470, "戊")]
    llm = FakeLLM([
        {"id": "01", "link": "", "relation": "同一件事没讲完", "keep_middle": False, "title": "甲乙丙", "summary": "合"},
        {"id": "p2", "link": "", "relation": "同一个梗的后续", "keep_middle": False, "title": "", "summary": ""},
        {"id": "【p3】", "link": "", "relation": "话题相关但各自能成片", "keep_middle": True, "title": "", "summary": ""},
    ])
    f = _finder(tmp_path, llm)
    out = f.merge_adjacent([dict(c) for c in cands], log=lambda m: None)
    assert len(llm.prompts) == 1 and llm.prompts[0].count("【p") == 3  # 丙丁隔了 170 秒，不问
    assert [c["title"] for c in out] == ["甲乙丙", "丁", "戊"]
    m = out[0]
    assert m["source"] == "merged" and m["llm_score"] == 8 and m["category"] == "搞笑"
    assert m["parts"] == [{"s": 100, "e": 150}, {"s": 160, "e": 230}]  # 乙丙只隔 1 秒，连成一段
    assert [x["title"] for x in m["merged_from"]] == ["甲", "乙", "丙"] and "score" in m

    # LLM 出错：原样返回
    f = _finder(tmp_path, FakeLLM(fail=True))
    assert len(f.merge_adjacent([dict(c) for c in cands], log=lambda m: None)) == 5


def test_merge_respects_max_clip(tmp_path):
    """合并后不超过 max_clip_sec；中间都留会超时只好剪掉。"""
    from asoul_cut.highlight import merge_group

    g = [_cand(0, 100, "甲"), _cand(120, 200, "乙")]
    m = merge_group(g, [{"keep_middle": True}], max_sec=300)
    assert "parts" not in m and (m["start"], m["end"]) == (0, 200)
    m = merge_group(g, [{"keep_middle": True}], max_sec=190)
    assert m["parts"] == [{"s": 0, "e": 100}, {"s": 120, "e": 200}]


def test_publish_unmerges_reviewed(tmp_path):
    """实时模式收尾时合并出来的候选盖住了审核过的候选：拆回原样，审核结果留在原来那条上。"""
    from asoul_cut.follow import publish
    from asoul_cut.highlight import merge_group

    rec = _rec(tmp_path, _cfg(tmp_path))
    a, b = _cand(100, 150, "甲"), _cand(160, 200, "乙")
    publish(rec, [dict(a, score=0.5), dict(b, score=0.4)], partial=True)
    store.update(rec, "c01", lambda c: c.update(status="approved"))
    m = dict(merge_group([a, b], [{"keep_middle": False, "title": "甲乙"}], 300), score=0.6)
    publish(rec, [m], partial=False)
    got = {c["title"]: c for c in store.load(rec)["candidates"]}
    assert set(got) == {"甲", "乙"} and got["甲"]["status"] == "approved" and got["甲"]["id"] == "c01"

    # 没审核过：合并的候选替换掉原来两条
    rec2 = _rec(tmp_path, _cfg(tmp_path), rid="1-20261004-000000")
    publish(rec2, [dict(a, score=0.5), dict(b, score=0.4)], partial=True)
    publish(rec2, [m], partial=False)
    assert [c["title"] for c in store.load(rec2)["candidates"]] == ["甲乙"]


def test_merge_across_files(tmp_path, monkeypatch):
    """断流重连切成两个文件：交界处同一话题的两个候选合成跨文件候选，存在前一个文件里。"""
    from asoul_cut import highlight

    cfg = _cfg(tmp_path)
    r1 = _rec(tmp_path, cfg, rid=R1, dur=708.6, cands=[dict(_cand(650, 705, "前半"), id="c01", status="pending")])
    r2 = _rec(tmp_path, cfg, rid=R2, cands=[dict(_cand(3, 60, "后半"), id="c01", status="pending"),
                                            dict(_cand(300, 360, "别的"), id="c02", status="pending")])
    seen = []

    def judge(llm, header, blocks):
        seen.append(blocks[0])
        return {"p1": {"same": True, "keep_middle": False, "title": "完整", "summary": "接上了"}}

    monkeypatch.setattr(highlight, "judge_merge", judge)
    assert highlight.merge_across(r2, log=lambda m: None) == 1
    assert "没有录到" in seen[0]
    a = store.get(r1, "c01")
    assert a["parts"] == [{"s": 650, "e": 705}, {"rid": R2, "s": 3, "e": 60}] and a["title"] == "完整"
    assert (a["start"], a["end"]) == (650, 705)
    b = store.get(r2, "c01")
    assert b["status"] == "merged" and b["merged_into"] == f"{R1}/c01"
    assert highlight.merge_across(r1, log=lambda m: None) == 0  # 合过的不再合

    pieces, _, _ = cut.layout(r1, a)
    assert pieces[1].rec.id == R2


def test_review_cut_merge_split_edit(tmp_path):
    """审核界面：多段起止和转场一起保存；并入下一条（同文件连成一段、跨文件两段）再拆回；改字。"""
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, rid=R1, dur=708.6, cands=[dict(_cand(650, 705, "前半"), id="c01", status="pending")])
    _rec(tmp_path, cfg, rid=R2, segs=[{"s": 5.0, "e": 8.0, "t": "奶爷好"}],
         cands=[dict(_cand(3, 60, "后半"), id="c01", status="pending"),
                dict(_cand(62, 90, "接着"), id="c02", status="approved")])
    client = TestClient(create_app(cfg))
    url = f"/api/recs/{R2}/cands/c01"

    # 剪掉中间一段 + 换转场
    r = client.patch(url, json={"parts": [{"rid": R2, "s": 3, "e": 20}, {"rid": R2, "s": 30, "e": 60}],
                                "transition": {"type": "fadeblack", "sec": 9}})
    c = r.json()
    assert c["parts"] == [{"s": 3, "e": 20}, {"s": 30, "e": 60}] and c["transition"] == {"type": "fadeblack", "sec": 3.0}
    assert c["ai_range"] == [3, 60]
    assert client.patch(url, json={"parts": [{"s": 30, "e": 60}, {"s": 3, "e": 20}]}).status_code == 400
    assert client.patch(url, json={"transition": {"type": "不存在"}}).status_code == 400
    # 只改出点：动最后一段的终点
    assert client.patch(url, json={"end": 58}).json()["parts"][-1] == {"s": 30, "e": 58}
    # 恢复成一段
    c = client.patch(url, json={"parts": [{"s": 3, "e": 58}]}).json()
    assert c["parts"] is None and (c["start"], c["end"]) == (3, 58)

    # 同文件并入下一条：连成一段，被并的那条不再显示；拆分恢复合并前的样子（含审核结果）
    c = client.post(f"{url}/merge", json={"key": f"{R2}/c02"}).json()
    assert c["parts"] is None and (c["start"], c["end"]) == (3, 90)
    keys = [x["key"] for x in client.get(f"/api/streams/{R2}").json()["candidates"]]
    assert f"{R2}/c02" not in keys
    assert client.post(f"{url}/merge", json={"key": f"{R1}/c01"}).status_code == 400  # 不能往前并
    client.post(f"{url}/split")
    got = {x["id"]: x for x in client.get(f"/api/recs/{R2}").json()["candidates"]}
    assert (got["c01"]["start"], got["c01"]["end"]) == (3, 58) and got["c02"]["status"] == "approved"  # 合并前改过的起止
    assert "merged_into" not in got["c02"] and "merged_from" not in got["c01"]

    # 跨文件并入：两段，第二段带 rid
    c = client.post(f"/api/recs/{R1}/cands/c01/merge", json={"key": f"{R2}/c01"}).json()
    assert c["parts"] == [{"s": 650, "e": 705}, {"rid": R2, "s": 3, "e": 58}] and (c["start"], c["end"]) == (650, 705)
    d = client.get(f"/api/streams/{R1}").json()
    assert len(d["candidates"]) == 2 and d["transitions"][0][0] == "fade"
    client.post(f"/api/recs/{R1}/cands/c01/split")
    assert len(client.get(f"/api/streams/{R1}").json()["candidates"]) == 3

    # 改字：转写接口返回叠加后的文字和原文
    assert client.put(f"/api/recs/{R2}/edits", json={"s": 5.0, "orig": "奶爷好", "text": "乃琳好"}).json()["edit"]
    seg = client.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 10}).json()[0]
    assert (seg["t"], seg["orig"], seg["edited"]) == ("乃琳好", "奶爷好", True)
