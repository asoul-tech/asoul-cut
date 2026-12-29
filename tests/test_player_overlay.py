"""审核页面播放器上叠字幕 / 弹幕：叠的弹幕和出弹幕版同一套
（danmaku_render.overlay：哪些画、排在哪一行、什么时候出来、怎么走和写出来的 ASS 一样，另给这个文件里各段在成片里的位置；
这一条关了「画滚动弹幕」也照样画）；接口；转写接口给出片时不上字幕的句子标 nosub，它也不挡前一句的多停。"""

import re

from fastapi.testclient import TestClient
from test_cut import R1, R2, _rec
from test_danmaku_render import _d, _setup

from asoul_cut import danmaku_render, render, store
from asoul_cut.review.server import create_app

ELS = [_d(9.0, "片头前"), _d(12.0, "好好好", color=0x00FF00), _d(13.0, "黑字", color=0x101010), _d(15.0, "顶部", mode=5),
       _d(31.0, "第二段的"), _d(45.0, "片尾后")]
CAND = {"id": "c01", "start": 10.0, "end": 40.0, "status": "approved", "parts": [{"s": 10.0, "e": 20.0}, {"s": 30.0, "e": 40.0}],
        "transition": {"type": "fade", "sec": 0.5}, "dm_opts": {"offset": 0, "scroll_sec": 8}}


def test_overlay_same_as_render(tmp_path):
    """叠的就是出弹幕版排的那些：同样的几条、同一行、同样的成片时间；滚动的起止位置和 ASS 的 \\move 一样，字号、描边和 ASS 样式一样；
    parts 是这个文件里各段在成片里从第几秒开始（第二段接在第一段后面、扣掉 0.5 秒转场）。"""
    cfg, rec = _setup(tmp_path, ELS, [CAND])
    c = store.get(rec, "c01")
    size = render.out_size(rec)
    assert size == (1920, 1080)
    ov = danmaku_render.overlay(rec, c, size)
    assert ov["parts"] == [{"s": 10.0, "e": 20.0, "out": 0.0}, {"s": 30.0, "e": 40.0, "out": 9.5}]
    assert [(i["t"], i["text"]) for i in ov["items"]] == [(-1.0, "片头前"), (2.0, "好好好"), (3.0, "黑字"), (5.0, "顶部"), (10.5, "第二段的")]
    assert ov["total"] == 5 and ov["shown"] == 5
    by = {i["text"]: i for i in ov["items"]}
    assert by["好好好"]["color"] == "#00FF00" and "dark" not in by["好好好"]
    assert by["黑字"]["dark"] == 1  # 深色字描边换白
    assert by["顶部"]["fixed"] == 1 and "x1" not in by["顶部"]

    # 和真写出来的 ASS 比：每条滚动弹幕的起止时间、y、终点 x 一样（片头前发的那条 ASS 从 0 秒、走到一半的位置开始，按同一条直线）
    st = danmaku_render.settings(cfg, c["dm_opts"])
    placed = danmaku_render.layout(danmaku_render.collect(rec, c, st)[0], *size, st)
    ass = tmp_path / "dm.ass"
    danmaku_render.write_ass(placed, ass, *size, cfg["render"]["font"], st)
    text = ass.read_text(encoding="utf-8-sig")
    style = re.search(r"^Style: DM,[^,]+,(\d+),(?:[^,]*,){12}1,([\d.]+),", text, re.M)
    assert int(style.group(1)) == ov["size"] and float(style.group(2)) == ov["outline"]
    assert 0.6 * ov["size"] < ov["em"] < ov["size"]  # libass 字号是行高，CSS 字号小一些
    ts = lambda s: (lambda h, m, x: int(h) * 3600 + int(m) * 60 + float(x))(*s.split(":"))  # noqa: E731
    rows = re.findall(r"^Dialogue: 0,([\d:.]+),([\d:.]+),DM,,0,0,0,,\{\\move\(([-\d]+),(\d+),([-\d]+),\d+\)[^}]*\}(.+)$", text, re.M)
    assert {r[5] for r in rows} == {"片头前", "好好好", "黑字", "第二段的"}
    for a, b, x0, y, x1, name in rows:
        it = by[name]
        assert int(y) == it["y"] and int(x1) == it["x1"] and abs(ts(b) - it["end"]) < 0.02
        # ASS 从 a 秒、x0 开始；页面按 x(t) = 成片宽 + (x1 - 成片宽)·(t - 开始)/(结束 - 开始) 算 a 秒时的位置，要对得上
        x_at_a = ov["w"] + (it["x1"] - ov["w"]) * (ts(a) - it["t"]) / (it["end"] - it["t"])
        assert abs(x_at_a - int(x0)) <= 1

    # 这一条弹幕版设置里关了滚动弹幕：预览是全局开关、和出片无关，照样画；出片那边照旧不画
    c_off = {**c, "dm_opts": {**c["dm_opts"], "dm": False}}
    assert danmaku_render.overlay(rec, c_off, size)["items"] == ov["items"]
    assert danmaku_render.prepare(rec, c_off, tmp_path, "x", size, log=lambda s: None)["ass"] is None
    # 偏移跟着这一条的弹幕版设置：推后 2 秒，都晚 2 秒
    later = danmaku_render.overlay(rec, {**c, "dm_opts": {"offset": 2, "scroll_sec": 8}}, size)
    assert [i["t"] for i in later["items"] if i["text"] in ("好好好", "第二段的")] == [4.0, 12.5]


def test_overlay_other_file_parts(tmp_path):
    """片段有一段在别的录播文件里：parts 只给这个文件（播放器放的）的几段，成片时间照整条算。"""
    cand = {**CAND, "parts": [{"rid": R1, "s": 100.0, "e": 110.0}, {"s": 30.0, "e": 40.0}]}
    cfg, rec = _setup(tmp_path, ELS, [cand])
    _rec(tmp_path, cfg, rid=R1)
    ov = danmaku_render.overlay(rec, store.get(rec, "c01"), render.out_size(rec))
    assert ov["parts"] == [{"s": 30.0, "e": 40.0, "out": 9.5}]
    assert [i["text"] for i in ov["items"]] == ["第二段的"]


def test_overlay_api(tmp_path):
    cfg, rec = _setup(tmp_path, ELS, [CAND])
    client = TestClient(create_app(cfg))
    r = client.get(f"/api/recs/{R2}/cands/c01/dm_overlay")
    assert r.status_code == 200
    d = r.json()
    assert (d["w"], d["h"]) == (1920, 1080) and len(d["items"]) == 5 and d["span"] == 8.0
    assert client.get(f"/api/recs/{R2}/cands/c99/dm_overlay").status_code == 404


def test_transcript_nosub(tmp_path):
    """转写接口：出片时不上字幕的句子（单独一两个字挂 5 秒以上、复读提示词）标 nosub，人改过的不标；它不挡前一句说完多停。"""
    segs = [{"s": 10.0, "e": 12.0, "t": "第一句话"}, {"s": 12.3, "e": 20.0, "t": "我"}, {"s": 30.0, "e": 38.0, "t": "嗯"},
            {"s": 40.0, "e": 42.0, "t": "最后一句"}]
    cfg, rec = _setup(tmp_path, [], [CAND], segs=segs)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}"
    got = {s["t"]: s for s in client.get(f"{base}/transcript?t0=0&t1=60").json()}
    assert got["我"].get("nosub") and got["嗯"].get("nosub") and not got["第一句话"].get("nosub")
    assert got["第一句话"]["he"] > 12.3  # 后面那个「我」出片时不上字幕：第一句照样多停，不在 12.3 秒被它截住
    # 人改过的字照样上字幕（和 cut.segments 一样）
    assert client.put(f"{base}/edits", json={"s": 30.0, "orig": "嗯", "text": "嗯嗯"}).status_code == 200
    got = {s["t"]: s for s in client.get(f"{base}/transcript?t0=0&t1=60").json()}
    assert not got["嗯嗯"].get("nosub") and got["我"].get("nosub")
