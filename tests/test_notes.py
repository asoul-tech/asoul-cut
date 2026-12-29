"""说明文字：
画面上方单独一层，挂在原片时间上，出片时按剪辑换算到成片时间；剪掉的部分里不出；字幕草稿也带；改了算「出完又改过」。"""

import pytest
from fastapi.testclient import TestClient
from test_cut import R1, R2, _cfg, _rec

from asoul_cut import cut, notes, render, store
from asoul_cut.review.server import create_app
from asoul_cut.subdraft import draft_text


def test_clean():
    got = notes.clean([{"s": 10, "e": 15, "text": "  这段是 昨天\n团播的游戏 ", "pos": "tl"},
                       {"s": 1, "e": 2, "text": "   "},  # 空字的不要
                       {"s": 3, "e": 6, "text": "别的文件", "rid": "other", "pos": "左下"},
                       {"s": 2, "e": 4, "text": "自己的文件", "rid": "me"}], rid="me")
    assert got == [{"s": 2.0, "e": 4.0, "text": "自己的文件", "pos": "top"},  # 和自己一样的 rid 不存
                   {"s": 10.0, "e": 15.0, "text": "这段是 昨天 团播的游戏", "pos": "tl"},
                   {"s": 3.0, "e": 6.0, "text": "别的文件", "pos": "top", "rid": "other"}]  # 不认识的位置算上方正中
    for bad in ([{"s": 5, "e": 5.1, "text": "太短"}], [{"s": "x", "e": 3, "text": "坏时间"}], [{"s": 1, "e": 3, "text": "字" * 61}],
                [{"s": -1, "e": 3, "text": "负的"}], [{"s": 1, "e": 3, "text": "多"}] * 21, "不是列表"):
        with pytest.raises(ValueError):
            notes.clean(bad, "me")
    assert notes.clean([], "me") == []


def test_events_follow_cut(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    # 一段：成片从 100 秒开始，说明 110～120 → 成片 10～20；超出范围的截掉
    c = {"start": 100, "end": 160, "notes": [{"s": 110, "e": 120, "text": "a", "pos": "top"}, {"s": 150, "e": 200, "text": "b", "pos": "tr"},
                                             {"s": 10, "e": 20, "text": "片段外", "pos": "top"}]}
    ev = notes.events(c, cut.layout(rec, c)[0])
    assert ev == [{"s": 10.0, "e": 20.0, "text": "a", "pos": "top"}, {"s": 50.0, "e": 60.0, "text": "b", "pos": "tr"}]
    # 剪掉中间 120～140：横跨剪掉部分的拆成两截，剪掉的那段不出
    c = {"start": 100, "end": 160, "parts": [{"s": 100, "e": 120}, {"s": 140, "e": 160}], "transition": {"type": "none"},
         "notes": [{"s": 115, "e": 145, "text": "跨", "pos": "top"}, {"s": 125, "e": 135, "text": "剪掉的", "pos": "top"}]}
    assert notes.events(c, cut.layout(rec, c)[0]) == [{"s": 15.0, "e": 20.0, "text": "跨", "pos": "top"},
                                                      {"s": 20.0, "e": 25.0, "text": "跨", "pos": "top"}]


def test_events_cross_file_and_ass(tmp_path):
    cfg = _cfg(tmp_path)
    r1 = _rec(tmp_path, cfg, rid=R1, dur=708.6)
    _rec(tmp_path, cfg, rid=R2)
    c = {"start": 650, "end": 700, "parts": [{"s": 650, "e": 700}, {"rid": R2, "s": 0, "e": 30}], "transition": {"type": "none"},
         "notes": [{"s": 690, "e": 700, "text": "第一段的", "pos": "top"}, {"rid": R2, "s": 5, "e": 10, "text": "第二个文件的", "pos": "tl"}]}
    pieces = cut.layout(r1, c)[0]
    assert notes.events(c, pieces) == [{"s": 40.0, "e": 50.0, "text": "第一段的", "pos": "top"},
                                       {"s": 55.0, "e": 60.0, "text": "第二个文件的", "pos": "tl"}]
    f = notes.write_ass(c, pieces, tmp_path / "n.ass", (1920, 1080), "微软雅黑")
    text = (tmp_path / f).read_text(encoding="utf-8-sig")
    assert "Style: 说明,微软雅黑,54," in text and ",3,13,0,8," in text  # 半透明底（BorderStyle 3）、默认上方正中
    assert "Dialogue: 1,0:00:40.00,0:00:50.00,说明,,0,0,0,,{\\an8\\fad(200,250)}第一段的" in text
    assert "{\\an7\\fad(200,250)}第二个文件的" in text
    assert notes.write_ass({"start": 650, "end": 700}, pieces, tmp_path / "x.ass", (1920, 1080), "微软雅黑") is None
    # 字幕草稿也带（样式「说明」）
    d = draft_text([{"s": 1, "e": 2, "t": "说话", "member": "嘉然"}], {"嘉然": "#E799B0"}, notes=notes.events(c, pieces))
    assert "Style: 说明," in d and d.count(",说明,,") == 2
    assert "Style: 说明," not in draft_text([{"s": 1, "e": 2, "t": "说话"}], {"嘉然": "#E799B0"})


def test_api_and_digest(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=[{"s": 101.0, "e": 103.0, "t": "你好"}],
               cands=[{"id": "c01", "start": 100, "end": 130, "status": "pending", "title": "t"}])
    client = TestClient(create_app(cfg))
    d0 = render.subs_digest(rec, store.get(rec, "c01"))
    r = client.put(f"/api/recs/{R2}/cands/c01/notes", json={"notes": [{"s": 100, "e": 105, "text": "这段是昨天团播的游戏"}]})
    assert r.status_code == 200 and r.json()["notes"] == [{"s": 100.0, "e": 105.0, "text": "这段是昨天团播的游戏", "pos": "top"}]
    c = store.get(rec, "c01")
    assert c["notes"][0]["text"] == "这段是昨天团播的游戏"
    assert render.subs_digest(rec, c) != d0  # 加了说明文字：以前出的字幕版算「出完又改过」
    assert client.put(f"/api/recs/{R2}/cands/c01/notes", json={"notes": [{"s": 100, "e": 100, "text": "坏"}]}).status_code == 400
    # 清空 = 不要了；没有说明文字时指纹和原来一样
    assert client.put(f"/api/recs/{R2}/cands/c01/notes", json={"notes": []}).json()["notes"] == []
    c = store.get(rec, "c01")
    assert "notes" not in c and render.subs_digest(rec, c) == d0
