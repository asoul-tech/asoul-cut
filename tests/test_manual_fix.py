"""审核页面的人工修正：一次给几句标说话人（选中按数字键）、补一句转写漏掉的话（出片、起标题都带上）。"""

from test_cut import R2, _cfg, _rec
from test_speakers import SEGS

from asoul_cut import render, store
from asoul_cut.transcript import load_edited, load_edits


def test_batch_labels(tmp_path):
    rec = _rec(tmp_path, _cfg(tmp_path), segs=SEGS)
    store.set_edit(rec, 3.0, "第二句", text="改过的第二句")
    n = store.set_labels(rec, [{"s": 1.0, "orig": "第一句"}, {"s": 3.0, "orig": "第二句"}], "乃琳")
    assert n == 2
    got = load_edited(rec)
    assert [(s.get("member"), s.get("member_src")) for s in got][:3] == [("乃琳", "句"), ("乃琳", "句"), (None, None)]
    assert got[1]["t"] == "改过的第二句"  # 标说话人不动改过的字
    # 「不标」也是单句标注；恢复自动：去掉单句标注，字是原文的整条修改去掉、改过字的留着
    store.set_labels(rec, [{"s": 5.0, "orig": "第三句"}], "")
    assert load_edited(rec)[2]["member_src"] == "句" and "member" not in load_edited(rec)[2]
    store.set_labels(rec, [{"s": 1.0, "orig": "第一句"}, {"s": 3.0, "orig": "第二句"}, {"s": 5.0, "orig": "第三句"}], "auto")
    edits = load_edits(rec)
    assert [(e["s"], e["text"], "member" in e) for e in edits] == [(3.0, "改过的第二句", False)]
    got = load_edited(rec)
    assert got[1].get("member") == "贝拉" and "member_src" not in got[1]  # 回到声纹认的


def test_added_lines(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    a = store.add_line(rec, 2.2, 2.9, " 漏掉的一句 ", member="嘉然")
    assert a["id"] == "a1" and a["text"] == "漏掉的一句"
    got = load_edited(rec)
    assert [s["t"] for s in got] == ["第一句", "漏掉的一句", "第二句", "第三句", "第四句"]
    assert (got[1]["added"], got[1]["member"], got[1]["member_src"]) == ("a1", "嘉然", "句")
    # 出片的字幕里有它（人工补的不按幻觉规则过滤）
    c = {"id": "c01", "start": 0.5, "end": 4.5}
    segs, _ = render.clip_segments(rec, c, log=lambda m: None)
    assert "漏掉的一句" in [s["t"] for s in segs]
    # 改字、改说话人（批量标也认补的句子）、改时间；清空 = 删掉；编号不复用
    store.set_line(rec, "a1", text="补的一句")
    store.set_labels(rec, [{"line": "a1"}], "贝拉")
    store.set_line(rec, "a1", s=4.2, e=4.8)
    got = load_edited(rec)
    assert [s["t"] for s in got][1:3] == ["第二句", "补的一句"] and got[2]["member"] == "贝拉"
    assert store.set_line(rec, "a1", text="  ") is None
    assert store.add_line(rec, 6.1, 6.9, "又一句")["id"] == "a2"
    assert [s["t"] for s in load_edited(rec)] == ["第一句", "第二句", "第三句", "又一句", "第四句"]
    for bad in [dict(s=1.0, e=1.1, text="太短"), dict(s=1.0, e=2.0, text=" ")]:
        try:
            store.add_line(rec, **bad)
        except ValueError:
            pass
        else:
            raise AssertionError(bad)


def test_fix_api(tmp_path):
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "title": "t", "status": "pending"}])
    client = TestClient(create_app(cfg))
    r = client.post(f"/api/recs/{R2}/lines", json={"s": 2.1, "e": 2.8, "text": "补一句"})
    lid = r.json()["line"]["id"]
    assert client.post(f"/api/recs/{R2}/lines", json={"s": 2.1, "e": 2.8, "text": ""}).status_code == 400
    r = client.put(f"/api/recs/{R2}/labels", json={"items": [{"s": 1.0, "orig": "第一句"}, {"line": lid}], "member": "小明"})
    assert r.json()["n"] == 2
    got = client.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 4}).json()
    assert [(s["t"], s.get("member"), s.get("added")) for s in got] == [
        ("第一句", "小明", None), ("补一句", "小明", lid), ("第二句", "贝拉", None)]
    # 只要和这段重叠的补句
    assert all(s["t"] != "补一句" for s in client.get(f"/api/recs/{R2}/transcript", params={"t0": 4, "t1": 9}).json())
    assert client.put(f"/api/recs/{R2}/lines/{lid}", json={"text": "改了"}).json()["line"]["text"] == "改了"
    assert client.put(f"/api/recs/{R2}/lines/a99", json={"text": "x"}).status_code == 404
    assert client.delete(f"/api/recs/{R2}/lines/{lid}").json() == {"line": None}
    assert len(client.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 9}).json()) == 4


def test_prefix_change_keeps_title_source(tmp_path):
    """审核页面「开头换成【…】」只换前缀：简介的标题出处还用那条 AI 标题的；内容改了的才变成【待确认】。"""
    from asoul_cut import pipeline

    cfg = _cfg(tmp_path)
    cfg["title"]["desc_source"] = True  # 这条查的是简介里写标题出处（设置页勾上时；默认不写）
    rec = _rec(tmp_path, cfg, segs=SEGS)
    item = {"title": "【贝拉】外卖员竟是乃琳", "desc": "介绍\n标题出处：引用了乃琳的原话「…」"}
    c = {"titles": {"items": [item], "titles": [item["title"]], "description": "介绍"}}
    assert pipeline.clip_desc(rec, c, "【A-SOUL】外卖员竟是乃琳") == item["desc"]
    assert pipeline.clip_desc(rec, c, "外卖员竟是乃琳") == item["desc"]
    assert "【待确认】" in pipeline.clip_desc(rec, c, "【A-SOUL】外卖员竟是贝拉")


def test_added_line_soft_delete(tmp_path):
    """补的句子按 D 删：只标记（字还在），不上字幕；恢复以后照旧。"""
    from asoul_cut import cut
    from asoul_cut.transcript import added_segs

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.0, "end": 60.0, "status": "pending"}])
    line = store.add_line(rec, 9.0, 11.0, "我补的一句")
    store.set_line(rec, line["id"], deleted=True)
    seg = next(s for s in load_edited(rec) if s.get("added") == line["id"])
    assert seg["deleted"] is True and seg["t"] == "我补的一句"  # 字还在
    assert added_segs([{"id": "a1", "s": 1.0, "e": 2.0, "text": "x", "deleted": True}])[0]["deleted"] is True
    pieces, _, _ = cut.layout(rec, store.get(rec, "c01"))
    assert not any(s["t"] == "我补的一句" for s in cut.segments(pieces, ""))
    store.set_line(rec, line["id"], deleted=False)
    assert "deleted" not in next(s for s in load_edited(rec) if s.get("added") == line["id"])
    assert any(s["t"] == "我补的一句" for s in cut.segments(pieces, ""))
