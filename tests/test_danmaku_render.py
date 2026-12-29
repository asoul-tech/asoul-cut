"""弹幕版：XML 里弹幕的模式 / 颜色 / 表情 / 自动弹幕标记、要画哪些（过滤、多段换算时间、时间偏移）、排轨道不重叠、ASS、
SC 卡片（不再画侧栏：和字幕版一样贴勾了的，挪到弹幕区下面；「这段时间发出的」勾了在发出时贴、一列里叠放）、
出片命令（弹幕层在字幕下面、「SC：不贴」）、真跑一次 ffmpeg。"""

import io
import json
import subprocess
import xml.etree.ElementTree as ET

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_cut import R1, R2, _cfg, _rec

from asoul_cut import danmaku_render, media, render, sc, store
from asoul_cut.danmaku import event_from
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json

SEGS = [{"s": 11.0, "e": 14.0, "t": "第一句"}, {"s": 31.0, "e": 34.0, "t": "第二句"}]


def _raw(mode=1, color=0xFFFFFF, msg_type=0, dm_type=0):
    """B 站 DANMU_MSG 的 info（录播姬存在 raw 里），只填用得到的几位。"""
    return json.dumps([[0, mode, 25, color, 0, 0, 0, "h", 0, msg_type, 0, "", dm_type, "{}", "{}", {"extra": "{}"}],
                       "x", [1, "u"]])


def _d(t, text, mode=1, color=0xFFFFFF, msg_type=0, dm_type=0):
    el = ET.Element("d", {"p": f"{t},{mode},25,{color},0,0,123,0", "user": "观众", "raw": _raw(mode, color, msg_type, dm_type)})
    el.text = text
    return el


def _sc_el(t, user, price, text, dur=60):
    el = ET.Element("sc", {"ts": str(t), "user": user, "uid": "42", "price": str(price), "time": str(dur)})
    el.text = text
    return el


def _xml(path, els):
    """按录播姬的格式写弹幕 XML（一个元素一行）。"""
    body = "\n".join(ET.tostring(e, encoding="unicode") for e in els)
    path.write_text(f'<?xml version="1.0" encoding="utf-8"?>\n<i>\n{body}\n</i>\n', encoding="utf-8")


def _setup(tmp_path, els, cands=None, segs=SEGS):
    cfg = _cfg(tmp_path)
    cfg["sc"]["avatar"] = False
    cfg["title"]["banned_file"] = str(tmp_path / "my_banned.txt")
    (tmp_path / "my_banned.txt").write_text("香菜\n", encoding="utf-8")
    rec = _rec(tmp_path, cfg, segs=segs, cands=cands)
    _xml(tmp_path / f"{R2}.xml", els)
    return cfg, rec


def test_event_from_dm_details():
    """弹幕版要的：底部 / 顶部模式、颜色（白色不写）、表情弹幕、天选这类自动弹幕；人群弹幕要的发送人 UID（p 第 7 项）。"""
    assert event_from(_d(1.5, "普通")) == {"t": 1.5, "k": "dm", "x": "普通", "u": "观众", "uid": "123"}
    e = event_from(_d(2, "底部紫色", mode=4, color=0xE33FFF))
    assert e["m"] == 4 and e["col"] == "#E33FFF" and "emo" not in e
    assert event_from(_d(3, "顶部", mode=5))["m"] == 5
    assert event_from(_d(4, "赞", dm_type=1))["emo"] == 1
    assert event_from(_d(5, "参与天选", msg_type=1))["auto"] == 1
    # 没有 raw、p 不全也不出错
    assert event_from(ET.fromstring('<d p="6.0,1">短</d>')) == {"t": 6.0, "k": "dm", "x": "短", "u": ""}


def test_collect_filters_and_times(tmp_path):
    """要画的：片头前 scroll_sec 秒内的也算（时间是负的）；表情、自动、违禁词不画，礼物、SC 不算（SC 是卡片，sc.py 管）；
    多段候选的第二段按成片时间换算；时间偏移（offset，正数推后）整体往后挪、多算进开头之前发的；没有 XML 时退回 danmaku.json。"""
    gift = ET.Element("gift", {"ts": "16", "user": "送礼的", "uid": "1", "giftname": "小心心", "giftcount": "1"})
    els = [_d(1.0, "太早了"), _d(9.0, "片头前"), _d(12.0, "好好好", color=0x00FF00), _d(13.0, "赞", dm_type=1),
           _d(14.0, "参与天选", msg_type=1), _d(15.0, "香菜好吃"), gift, _sc_el(0.5, "早来的", 30, "片头前发的 SC"),
           _sc_el(17.0, "观众甲", 50, "今天好开心"), _sc_el(18.0, "香菜大王", 30, "名字里有违禁词"),
           _d(19.9, "转场里"), _d(31.0, "第二段的"), _d(45.0, "片尾后")]
    cands = [{"id": "c01", "start": 10.0, "end": 40.0, "status": "approved", "parts": [{"s": 10.0, "e": 20.0}, {"s": 30.0, "e": 40.0}],
              "transition": {"type": "fade", "sec": 0.5}}]
    cfg, rec = _setup(tmp_path, els, cands)
    c = store.get(rec, "c01")
    st = danmaku_render.settings(cfg, {"offset": 0, "scroll_sec": 8})
    dms, skipped = danmaku_render.collect(rec, c, st)
    assert [(d["t"], d["text"]) for d in dms] == [(-1.0, "片头前"), (2.0, "好好好"), (10.5, "第二段的")]
    assert dms[1]["color"] == "#00FF00" and dms[1]["mode"] == 1
    assert dict(skipped) == {"表情弹幕": 1, "抽奖等自动弹幕": 1, "违禁词": 1}
    # 推后 4 秒（默认）：都晚 4 秒；第一段按推后以后在片头前 8 秒内的算（1 秒发的「太早了」也进来了），转场处的照样不算
    dms, _ = danmaku_render.collect(rec, c, danmaku_render.settings(cfg, {"scroll_sec": 8}))
    assert danmaku_render.settings(cfg)["offset"] == 4.0
    assert [(d["t"], d["text"]) for d in dms] == [(-5.0, "太早了"), (3.0, "片头前"), (6.0, "好好好"), (14.5, "第二段的")]
    # 提前 3 秒：都早 3 秒；转场处发的落进第一段，第二段开头发的提前到了两段中间剪掉的地方，不画
    dms, _ = danmaku_render.collect(rec, c, danmaku_render.settings(cfg, {"offset": -3, "scroll_sec": 8}))
    assert [(d["t"], d["text"]) for d in dms] == [(-4.0, "片头前"), (-1.0, "好好好"), (6.9, "转场里")]

    # 没有 XML：用 danmaku.json（老数据没有颜色、模式）
    (tmp_path / f"{R2}.xml").unlink()
    save_json(rec.p("danmaku.json"), [{"t": 12.0, "k": "dm", "x": "老数据", "u": "u"}, {"t": 13.0, "k": "gift", "x": "礼物", "u": "u"}])
    dms, _ = danmaku_render.collect(rec, c, st)
    assert [(d["t"], d["text"], d["color"]) for d in dms] == [(2.0, "老数据", None)]


def test_layout_no_overlap(tmp_path):
    """排轨道：都在弹幕区里；同一轨道任何时刻前后两条不重叠；排不下的略过；max_onscreen 限同屏条数；顶部弹幕居中停住。"""
    cfg = _cfg(tmp_path)
    st = danmaku_render.settings(cfg)
    w, h = 1920, 1080
    texts = ["哈哈", "好好好好好", "这是一条比较长的弹幕内容啊啊啊", "?", "晚上好晚上好晚上好晚上好晚上好晚上好"]
    dms = [{"t": i * 0.04, "text": texts[i % len(texts)], "mode": 1, "color": None} for i in range(400)]
    dms.insert(10, {"t": 0.4, "text": "顶部弹幕", "mode": 5, "color": None})
    out = danmaku_render.layout(dms, w, h, st)
    size, row, n = danmaku_render.lanes(w, h, st)
    assert 0 < len(out) < len(dms) and n >= 8
    assert all(o["y"] + row <= h * st["area"] + 1 for o in out)
    top = next(o for o in out if o["text"] == "顶部弹幕")
    assert top["fixed"] and top["end"] == pytest.approx(0.4 + st["fixed_sec"])

    def x_at(o, t):  # 滚动弹幕左边在 t 时刻的位置
        return w - (w + o["w"]) * (t - o["t"]) / st["scroll_sec"]

    by_y: dict = {}
    for o in out:
        if not o["fixed"]:
            by_y.setdefault(o["y"], []).append(o)
    for items in by_y.values():
        for a, b in zip(items, items[1:]):
            for k in range(41):  # 两条同时在屏幕上的那段时间里取点查：后一条的左边永远在前一条的右边之后
                t = b["t"] + (a["end"] - b["t"]) * k / 40
                if t <= a["end"]:
                    assert x_at(b, t) >= x_at(a, t) + a["w"] - 0.5

    st["max_onscreen"] = 5
    capped = danmaku_render.layout(dms, w, h, st)
    for k in range(200):
        t = k * 0.1
        assert sum(o["t"] <= t < o["end"] for o in capped) <= 5


def test_write_ass(tmp_path):
    cfg = _cfg(tmp_path)
    st = {**danmaku_render.settings(cfg), "opacity": 0.8}
    placed = [{"t": -2.0, "end": 6.0, "y": 16, "w": 100.0, "text": "片头前{特效}\\n", "fixed": False, "color": "#00FF00"},
              {"t": 3.0, "end": 7.0, "y": 63, "w": 80.0, "text": "顶部", "fixed": True, "color": "#101010"}]
    f = tmp_path / "x_dm.ass"
    danmaku_render.write_ass(placed, f, 1920, 1080, "Microsoft YaHei", st)
    s = f.read_text(encoding="utf-8-sig")
    assert "PlayResX: 1920" in s and "&H33FFFFFF" in s  # 不透明度 0.8
    # 片头前 2 秒发的：从 0 秒起，位置走过了 2/8
    assert "Dialogue: 0,0:00:00.00,0:00:06.00,DM,,0,0,0,,{\\move(1414,16,-102,16)\\c&H00FF00&}片头前｛特效｝＼n" in s
    assert "{\\an8\\pos(960,63)\\c&H101010&\\3c&HFFFFFF&}顶部" in s  # 深色字换白描边


def _fake_ffmpeg(monkeypatch):
    calls = []

    def run(cmd, cwd=None, quiet=False, low=False):
        calls.append(cmd)
        (cwd / cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(media, "run", run)
    return calls


def test_render_danmaku_version(tmp_path, monkeypatch):
    """弹幕版：clip_danmaku.mp4；弹幕层先压、字幕压在最上面；SC 不再画侧栏，和字幕版一样贴勾了的卡片（_sc，回应SC 默认贴自己那条）、
    挪到弹幕区下面；renders 记画了几条、卡片指纹；「SC：不贴」（sc_on=False）一张都不贴、记 sc_off、不提示「出完又改过 SC 卡片」；
    多段候选走 filter_complex 也是两层；这段没有弹幕时只压字幕。"""
    sc_item = {"key": "k", "user": "观众甲", "uid": "", "price": 100, "text": "今天好开心", "t": 12.0, "read": 13.0, "read_end": 14.0}
    cands = [{"id": "c01", "start": 10.0, "end": 20.0, "status": "approved", "category": "回应SC", "sc": [sc_item], "sc_pick": {"k": True}},
             {"id": "c02", "start": 10.0, "end": 40.0, "status": "approved", "parts": [{"s": 10.0, "e": 20.0}, {"s": 30.0, "e": 40.0}]},
             {"id": "c03", "start": 50.0, "end": 55.0, "status": "approved"}]
    els = [_d(11.0, "好好好"), _d(12.5, "哈哈哈"), _d(31.0, "第二段"), _sc_el(12.0, "观众甲", 100, "今天好开心")]
    cfg, rec = _setup(tmp_path, els, cands)
    cfg["render"]["finish"]["sc"] = True  # 这里测贴 SC 卡片：全局默认不贴，打开
    calls = _fake_ffmpeg(monkeypatch)
    c1 = store.get(rec, "c01")
    assert sc.card_on(cfg, c1)
    p = render.render_clip(rec, c1, version="danmaku", log=lambda s: None)
    cmd = calls[-1]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert p.name == "clip_danmaku.mp4" and cmd[-1] == "clip_danmaku.mp4"
    assert "subtitles=clip_danmaku_dm.ass,subtitles=clip_danmaku.ass" in graph and graph.index("overlay=") < graph.index("subtitles=")
    assert "clip_danmaku_sc0.png" in cmd and not any("_scp" in x for x in cmd)
    # 卡片在弹幕区下面那一列（不是字幕版的画面上方）
    cw, x, y0, _ = danmaku_render.panel(1920, 1080, danmaku_render.settings(cfg))
    over = sc.overlays(rec, c1, rec.work, "probe", (1920, 1080), log=lambda s: None, region=danmaku_render.panel(1920, 1080, danmaku_render.settings(cfg)))
    sh = round(8 * cw / 400)
    assert len(over) == 1 and over[0]["x"] == x - sh and over[0]["y"] == y0 - sh and over[0]["at"] == 3.0
    dm_ass = rec.p("clips", "c01", "clip_danmaku_dm.ass").read_text(encoding="utf-8-sig")
    assert "好好好" in dm_ass and "哈哈哈" in dm_ass
    info = store.get(rec, "c01")["renders"]["danmaku"]
    assert info["danmaku"] == {"dm": 2, "shown": 2, "skipped": {}} and info["subs"] and info["cards"]
    row = {v["key"]: v for v in render.versions(rec, store.get(rec, "c01"))}["danmaku"]
    assert row["label"] == "弹幕版" and row["danmaku"]["shown"] == 2 and row["cards_stale"] is False
    o = render.latest_output(rec, store.get(rec, "c01"), "danmaku")
    assert o["params"]["sc_card"] is True and o["params"]["danmaku"]["offset"] == 4.0 and o["params"]["danmaku"]["scroll_sec"] == 10.0
    assert "弹幕推后 4 秒" in render.params_text(o) and "一条走 10 秒" in render.params_text(o) and "贴 SC 卡片" in render.params_text(o)
    # 「SC：不贴」：设置变了、出新的一条，一张卡片都不贴；之后改勾选也不提示这条要重出
    o2 = render.render_output(rec, store.get(rec, "c01"), version="danmaku", log=lambda s: None, sc_on=False)
    assert o2["n"] == 2 and o2["sc_off"] and o2["params"]["sc_card"] is False and not any("_sc" in x and x.endswith(".png") for x in calls[-1])
    assert "不贴 SC" in render.params_text(o2)
    store.update(rec, "c01", lambda x: x.pop("sc_pick"))  # 取消勾选
    rows = {r["id"]: r for r in render.output_rows(rec, store.get(rec, "c01"))}
    assert rows[o["id"]]["cards_stale"] is True and rows[o2["id"]]["cards_stale"] is False
    # 字幕版照旧贴在画面上方，不画弹幕
    store.update(rec, "c01", lambda x: x.update(sc_pick={"k": True}))
    render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    assert "clip_sc0.png" in calls[-1] and "_dm.ass" not in " ".join(calls[-1])

    # 多段：xfade 之后先弹幕层再字幕
    render.render_clip(rec, store.get(rec, "c02"), version="danmaku", log=lambda s: None)
    graph = calls[-1][calls[-1].index("-filter_complex") + 1]
    assert "xfade" in graph and graph.endswith("subtitles=clip_danmaku_dm.ass,subtitles=clip_danmaku.ass[v]")
    assert "第二段" in rec.p("clips", "c02", "clip_danmaku_dm.ass").read_text(encoding="utf-8-sig")
    # 这段没有弹幕也没有 SC：只压字幕（单段走 -vf）
    render.render_clip(rec, store.get(rec, "c03"), version="danmaku", log=lambda s: None)
    assert not rec.p("clips", "c03", "clip_danmaku_dm.ass").exists() and "_dm.ass" not in " ".join(calls[-1])

    # 审核接口：版本列表里有弹幕版、弹幕无字幕版；出片带 sc=0 排进队列时记着
    client = TestClient(create_app(cfg))
    v = client.get(f"/api/recs/{R2}/cands/c01/versions").json()
    assert [x["key"] for x in v["versions"]] == ["sub", "nosub", "danmaku", "danmaku_nosub"]
    assert "sc" not in v["dm"]["effective"] and v["dm"]["effective"]["offset"] == 4.0


def test_version_of_two_switches():
    """压不压字幕、加不加弹幕是两个互不相干的开关：四种组合各对上一版，页面拿 subs / danmaku 挑。"""
    assert render.version_of(True, False) == "sub" and render.version_of(False, False) == "nosub"
    assert render.version_of(True, True) == "danmaku" and render.version_of(False, True) == "danmaku_nosub"
    assert {(v["subs"], bool(v.get("danmaku"))) for v in render.VERSIONS.values()} == {(a, b) for a in (True, False) for b in (True, False)}


def test_render_danmaku_nosub(tmp_path, monkeypatch):
    """弹幕无字幕版：clip_danmaku_nosub.mp4；只压弹幕层、不写字幕 .ass / .srt；SC 卡片照样贴勾了的（_sc）；
    出片记录不记字幕指纹，「出完又改过字」不提示；和弹幕版各存各的。"""
    sc_item = {"key": "k", "user": "观众甲", "uid": "", "price": 100, "text": "今天好开心", "t": 12.0, "read": 13.0, "read_end": 14.0}
    cands = [{"id": "c01", "start": 10.0, "end": 20.0, "status": "approved", "category": "回应SC", "sc": [sc_item], "sc_pick": {"k": True}},
             {"id": "c02", "start": 10.0, "end": 40.0, "status": "approved", "parts": [{"s": 10.0, "e": 20.0}, {"s": 30.0, "e": 40.0}]}]
    els = [_d(11.0, "好好好"), _d(12.5, "哈哈哈"), _d(31.0, "第二段"), _sc_el(12.0, "观众甲", 100, "今天好开心")]
    cfg, rec = _setup(tmp_path, els, cands)
    cfg["render"]["finish"]["sc"] = True  # 这里测贴 SC 卡片：全局默认不贴，打开
    calls = _fake_ffmpeg(monkeypatch)
    o = render.render_output(rec, store.get(rec, "c01"), version="danmaku_nosub", log=lambda s: None)
    cmd = calls[-1]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert o["path"].name == "clip_danmaku_nosub.mp4" and o["version"] == "danmaku_nosub"
    assert "subtitles=clip_danmaku_nosub_dm.ass[v]" in graph and graph.count("subtitles=") == 1
    assert "clip_danmaku_nosub_sc0.png" in cmd and not any("_scp" in x for x in cmd)
    d = rec.p("clips", "c01")
    assert (d / "clip_danmaku_nosub_dm.ass").exists()
    assert not (d / "clip_danmaku_nosub.ass").exists() and not (d / "clip_danmaku_nosub.srt").exists()
    assert "subs" not in o and "sub_style" not in o["params"] and o["danmaku"]["shown"] == 2 and "sc" not in o["danmaku"]
    row = {v["key"]: v for v in render.versions(rec, store.get(rec, "c01"))}["danmaku_nosub"]
    assert row["label"] == "弹幕无字幕版" and row["exists"] and not row["subs"] and "stale" not in row and "srt" not in row
    # 再出弹幕版（压字幕）：另一个文件，两条出片记录都在
    render.render_output(rec, store.get(rec, "c01"), version="danmaku", log=lambda s: None)
    assert "subtitles=clip_danmaku_dm.ass,subtitles=clip_danmaku.ass" in calls[-1][calls[-1].index("-filter_complex") + 1]
    assert [x["version"] for x in render.outputs(rec, store.get(rec, "c01"))] == ["danmaku_nosub", "danmaku"]
    # 多段：xfade 之后只压弹幕层
    render.render_clip(rec, store.get(rec, "c02"), version="danmaku_nosub", log=lambda s: None)
    graph = calls[-1][calls[-1].index("-filter_complex") + 1]
    assert "xfade" in graph and graph.endswith("subtitles=clip_danmaku_nosub_dm.ass[v]")
    # 审核接口出片：version 不认识的 400；sc=0 排进出片队列，重新排的时候还记着
    client = TestClient(create_app(cfg))
    assert client.post(f"/api/recs/{R2}/cands/c01/finish?version=danmaku_xx").status_code == 400


def test_line_height(tmp_path):
    """行距（line_height）：每条轨道高 = 字号 × 行距，越大轨道越少、排出来上下隔得越开；超了范围报错；
    行距还是 1.1 的不记进出片记录（老记录的设置不变），改了才记、算设置变了。"""
    cfg = _cfg(tmp_path)
    st = danmaku_render.settings(cfg)
    assert st["line_height"] == 1.1
    size, row, n = danmaku_render.lanes(1920, 1080, st)
    assert row == round(size * 1.1)
    wide = danmaku_render.settings(cfg, {"line_height": 2.0})
    size2, row2, n2 = danmaku_render.lanes(1920, 1080, wide)
    assert size2 == size and row2 == size * 2 and n2 < n
    dms = [{"t": i * 0.05, "text": "哈哈哈哈", "mode": 1, "color": None} for i in range(60)]
    ys = sorted({o["y"] for o in danmaku_render.layout(dms, 1920, 1080, wide)})
    assert len(ys) >= 2 and all(b - a == row2 for a, b in zip(ys, ys[1:]))
    with pytest.raises(ValueError, match="行距要在 1～3 之间"):
        danmaku_render.clean_opts({"line_height": 0.5})
    assert danmaku_render.clean_opts({"line_height": "1.6"}) == {"line_height": 1.6}
    assert "line_height" not in danmaku_render.record_opts(danmaku_render.opts_of(cfg, {}))
    assert danmaku_render.record_opts(danmaku_render.opts_of(cfg, {"dm_opts": {"line_height": 1.5}}))["line_height"] == 1.5
    assert "行距 ×1.5" in render.params_text({"params": {"danmaku": {"dm": True, "area": 0.45, "line_height": 1.5}}})


def test_sent_cards_stack_in_column(tmp_path):
    """「这段时间发出的」SC：默认不贴（念到的也不贴）；全贴 / 单独勾了在发出的时候贴、停 sent_sec 秒（B 站给的更短就照它的，¥2 只停 5 秒），
    有违禁词的不贴；和念到的卡片一起排在一列里：放满了先撤最早的、每张至少 5 秒，同一时刻不重叠，都在那一列里（弹幕版在弹幕区下面，
    字幕版在画面上方、不超过 72% 高）。只有念到的卡片时和原来一样（一张撤了下一张才出、都在最上面）。"""
    long_text = "很长的一条 SC 内容，" * 6
    sent = [(-5.0, 60), (1.0, 60), (2.0, 5), (3.0, 60), (4.0, 60)]
    els = [_sc_el(t, f"观众{i}", 30, long_text, dur=dur) for i, (t, dur) in enumerate(sent)]
    els.append(_sc_el(6.0, "香菜大王", 30, "名字有违禁词"))
    read = {"key": "r", "user": "念的", "uid": "", "price": 50, "text": "念到的那条", "t": -20.0, "read": 2.5, "read_end": 4.0}
    cfg, rec = _setup(tmp_path, els, [{"id": "c01", "start": 0.0, "end": 40.0, "status": "approved", "category": "回应SC", "sc": [read]}])
    c = store.get(rec, "c01")
    items = sc.sent_in(rec, c, {"r"})
    assert [x["user"] for x in items] == ["观众1", "观众2", "观众3", "观众4", "香菜大王"]  # 片头之前发的（-5 秒）不算
    assert [x["banned"] for x in items] == [False, False, False, False, True] and items[1]["at"] == 2.0
    assert sc.cards(rec, c) == []  # 默认一张都不贴，念到的那条也不贴
    store.update(rec, "c01", lambda x: x.update(sc_pick={"r": True}))
    assert [x["key"] for x in sc.cards(rec, store.get(rec, "c01"))] == ["r"]
    store.update(rec, "c01", lambda x: x.update(sc_sent=True))
    c = store.get(rec, "c01")
    got = sc.cards(rec, c)
    assert [x["user"] for x in got] == ["观众1", "观众2", "念的", "观众3", "观众4"]  # 违禁词那条不贴
    by = {x["user"]: x for x in got}
    assert by["观众2"]["until"] - by["观众2"]["at"] == pytest.approx(5.0) and by["观众1"]["until"] == 21.0 and by["观众1"].get("sent")
    # 单独去掉一条
    store.update(rec, "c01", lambda x: x["sc_pick"].update({items[3]["key"]: False}))
    c = store.get(rec, "c01")
    assert "观众4" not in [x["user"] for x in sc.cards(rec, c)]
    store.update(rec, "c01", lambda x: x["sc_pick"].pop(items[3]["key"]))
    c = store.get(rec, "c01")

    st = danmaku_render.settings(cfg)
    for size, region in (((1920, 1080), danmaku_render.panel(1920, 1080, st)), ((1920, 1080), None)):
        out = sc.overlays(rec, c, rec.work, "x", size, log=lambda s: None, region=region, max_lines=3 if region else 4)
        assert len(out) == 5
        if region:
            cw, x, y0, y1 = region
            sh = round(8 * cw / 400)
            lo, hi = y0 - sh, y1 + sh
        else:
            cw, x, y = sc.place(*size, cfg)
            sh = round(8 * cw / 400)
            lo, hi = y - sh, size[1] * 0.72 - sh
        height = {o["file"]: Image.open(rec.work / o["file"]).height for o in out}
        for o in out:
            assert o["until"] - o["at"] >= 1 and o["x"] == x - sh and lo <= o["y"] and o["y"] + height[o["file"]] <= hi + 1
            for q in out:  # 同一时刻在那一列里的不重叠
                if q is not o and o["at"] < q["until"] and q["at"] < o["until"]:
                    assert o["y"] + height[o["file"]] <= q["y"] or q["y"] + height[q["file"]] <= o["y"]
        assert 5 - 1e-6 <= out[0]["until"] - out[0]["at"] < 20  # 第一张被后来的挤掉、提前撤了，但至少留了 5 秒
        assert all(o["until"] - o["at"] >= 4 - 1e-6 for o in out)  # 别的都贴满（念到的最短 4 秒、¥2 的 5 秒）

    # 只有念到的：和原来一样，贴在最上面、时间不变
    store.update(rec, "c01", lambda x: x.pop("sc_sent"))
    c = store.get(rec, "c01")
    (only,) = sc.overlays(rec, c, rec.work, "y", (1920, 1080), log=lambda s: None)
    cw, x, y = sc.place(1920, 1080, cfg)
    sh = round(8 * cw / 400)
    (card,) = sc.cards(rec, c)
    assert (only["x"], only["y"], only["at"], only["until"]) == (x - sh, y - sh, card["at"], card["until"])


def test_sent_cards_api(tmp_path, monkeypatch):
    """审核接口：/sc 分「这段回应的」items 和「这段时间发出的」sent（默认不贴、有违禁词的标出来）、片段开始前发的 nearby；
    sc_card 带 group=sent 是这一组全贴、带 key 单独勾；整条恢复默认两组都清。"""
    read = {"key": "r", "user": "念的", "uid": "", "price": 50, "text": "念到的那条", "t": 1.0, "read": 12.5, "read_end": 14.0}
    els = [_sc_el(1.0, "念的", 50, "念到的那条"), _sc_el(5.0, "早发的", 30, "片段前发的"), _sc_el(12.0, "观众甲", 30, "这段发的一"),
           _sc_el(15.0, "观众乙", 30, "这段发的二"), _sc_el(16.0, "香菜大王", 30, "违禁")]
    cfg, rec = _setup(tmp_path, els, [{"id": "c01", "start": 10.0, "end": 20.0, "status": "approved", "category": "回应SC", "sc": [read]}])
    save_json(rec.p("sc.json"), {"version": 1, "scs": sc.from_events(danmaku_render.events(rec)[0]), "matches": {}})
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}/cands/c01"
    d = client.get(base + "/sc").json()
    assert [x["key"] for x in d["items"]] == ["r"] and not d["items"][0]["on"] and not d["on"]  # 默认一张都不贴
    assert [(x["user"], x["on"], x["banned"]) for x in d["sent"]] == [("观众甲", False, False), ("观众乙", False, False), ("香菜大王", False, True)]
    assert [x["user"] for x in d["nearby"]] == ["念的", "早发的"] or [x["user"] for x in d["nearby"]] == ["早发的"]
    assert not d["sent_all"] and not d["set"]
    k1 = d["sent"][0]["key"]
    d = client.put(base + "/sc_card", json={"key": k1, "on": True}).json()
    assert [x["on"] for x in d["sent"]] == [True, False, False] and d["sent"][0]["card"] is not None and d["set"]
    assert store.get(rec, "c01")["sc_pick"] == {k1: True}
    d = client.put(base + "/sc_card", json={"group": "sent", "on": True}).json()
    assert d["sent_all"] and [x["on"] for x in d["sent"]] == [True, True, False]  # 违禁的不贴
    c = store.get(rec, "c01")
    assert c["sc_sent"] is True and "sc_pick" not in c
    # 「这段回应的」一组全不贴：发出的那组不动
    d = client.put(base + "/sc_card", json={"on": False}).json()
    assert not d["items"][0]["on"] and d["sent_all"]
    assert client.put(base + "/sc_card", json={"group": "xx", "on": True}).status_code == 400
    assert client.put(base + "/sc_card", json={"key": "nope", "on": True}).status_code == 404
    d = client.put(base + "/sc_card", json={"on": None}).json()
    c = store.get(rec, "c01")
    assert not any(k in c for k in ("sc_card", "sc_sent", "sc_pick")) and not d["on"] and not d["items"][0]["on"]
    assert not any(x["on"] for x in d["sent"])
    # 出片带 sc=0：排进出片队列时记着（重新排上也不贴）
    from asoul_cut.review import server

    seen = []
    monkeypatch.setattr(server.Jobs, "submit", lambda self, key, fn, redo=None, what="", **kw: seen.append(redo) or {"queued": True})
    assert client.post(base + "/finish?version=danmaku&sc=0").status_code == 200
    assert client.post(base + "/finish?version=danmaku").status_code == 200
    assert seen[0]["sc"] is False and seen[1]["sc"] is False  # 不给 sc = 跟全局（默认不贴），排队时就定下来


def test_real_ffmpeg_danmaku(tmp_path):
    """真的跑一次 ffmpeg（合成 4 秒视频、CPU 编码）：弹幕在上面飘（推后 1.5 秒才出来）、勾了的「这段时间发出的」SC 卡片在弹幕区下面、
    字幕在底部，各在各的地方。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    els = [_d(0.5, "测试弹幕测试弹幕"), _sc_el(1.0, "观众", 1000, "今天的歌好好听")]
    cfg, rec = _setup(tmp_path, els, segs=[{"s": 0.2, "e": 3.8, "t": "底部的字幕"}])
    cfg["render"].update(max_height=360, cq=35)
    cfg["render"]["finish"]["sc"] = True  # 这里测贴 SC 卡片：全局默认不贴，打开
    save_json(rec.p("meta.json"), {**rec.meta, "width": 640, "height": 360, "fps": 25.0, "duration": 4.0})
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=25:d=4",
                    "-f", "lavfi", "-i", "sine=f=440:d=4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(rec.src)], check=True)
    store.save(rec, {"candidates": [{"id": "c01", "start": 0.0, "end": 4.0, "status": "approved", "sc_sent": True,
                                     "dm_opts": {"offset": 1.5}}]})
    out = render.render_clip(rec, store.get(rec, "c01"), version="danmaku", log=lambda s: None)

    def frame(t):
        png = subprocess.run([ff, "-v", "error", "-ss", str(t), "-i", str(out), "-frames:v", "1", "-f", "image2pipe",
                              "-vcodec", "png", "-"], capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(png)).convert("RGB")

    st = danmaku_render.settings(cfg)
    cw, x, y0, y1 = danmaku_render.panel(640, 360, st)

    def bright(im, box):
        return int((np.asarray(im.crop(box), dtype=int).sum(axis=2) > 600).sum())

    before, during = frame(0.3), frame(2.5)
    top = (0, 0, 640, int(360 * st["area"]))
    assert bright(before, top) == 0 and bright(frame(1.6), top) == 0 and bright(during, top) > 20  # 弹幕 0.5 秒发、推后 1.5 秒
    card = (x + cw // 2, y0 + 8)  # 1000 档卡片上半部浅红底
    assert sum(before.getpixel(card)) < 60 and during.getpixel(card)[0] > 200
    assert bright(during, (0, int(360 * 0.88), 640, 360)) > 20  # 字幕还在底部

    # 弹幕无字幕版：弹幕、SC 照样在，底部没有字幕
    out = render.render_clip(rec, store.get(rec, "c01"), version="danmaku_nosub", log=lambda s: None)
    during = frame(2.5)
    assert out.name == "clip_danmaku_nosub.mp4" and bright(during, top) > 20 and during.getpixel(card)[0] > 200
    assert bright(during, (0, int(360 * 0.88), 640, 360)) == 0


def test_offset_per_stream(tmp_path):
    """弹幕时间偏移每场直播一个：审核页面改任何一条的偏移 = 改这场的
    （这场每个文件存一份），这场别的片段跟着变、出片也用它；这场没调过用设置页的全局值，全局改了调过的场不变；调完以后才切出来的文件跟同一场；
    别的场不受影响；11-22 以前单独设的照旧，「跟本场」只去掉它；改别的项、「恢复默认」不动本场的；「改回全局」。"""
    cands = [{"id": "c01", "start": 10.0, "end": 20.0, "status": "approved"},
             {"id": "c02", "start": 30.0, "end": 40.0, "status": "approved", "dm_opts": {"offset": 1.5, "area": 0.3}, "dm_tfix": 1}]
    cfg, rec = _setup(tmp_path, [_d(12.0, "好好好")], cands)  # R2：20:33:26 开始
    one = [{"id": "c01", "start": 1.0, "end": 9.0, "status": "approved"}]
    first = _rec(tmp_path, cfg, rid=R1, dur=700.0, cands=one)  # 同一场的前一个文件（到 20:33:15）
    other = _rec(tmp_path, cfg, rid="22637261-20261005-200000", dur=600.0, cands=one)  # 第二天另一场
    dr = danmaku_render
    assert [dr.stream_offset(r) for r in (first, rec, other)] == [None, None, None]
    client = TestClient(create_app(cfg))

    def dm(r, cid="c01"):
        return client.get(f"/api/recs/{r.id}/cands/{cid}/versions").json()["dm"]

    d = dm(rec)
    assert d["offset_src"] == "global" and d["effective"]["offset"] == 4.0 and d["stream_offset"] is None

    # 在 c01 上改偏移：改的是这一场，c01 自己不存
    d = client.put(f"/api/recs/{R2}/cands/c01/dm_opts", json={"opts": {"offset": -2.5}}).json()
    assert d["offset_src"] == "stream" and d["effective"]["offset"] == -2.5 and d["stream_offset"] == -2.5 and "offset" not in d["opts"]
    assert "dm_opts" not in store.get(rec, "c01")
    assert dr.own_offset(first) == dr.own_offset(rec) == -2.5 and dr.own_offset(other) is None
    assert dm(first)["effective"]["offset"] == -2.5 and dm(other)["effective"]["offset"] == 4.0
    # 出片、记进出片记录的也是它：12 秒发的弹幕提前 2.5 秒，在成片 -0.5 秒
    dms, _ = dr.collect(rec, store.get(rec, "c01"))
    assert [(x["t"], x["text"]) for x in dms] == [(-0.5, "好好好")]
    assert render.render_params(rec, store.get(rec, "c01"), "danmaku")["danmaku"]["offset"] == -2.5
    assert dr.overlay(rec, store.get(rec, "c01"), (1920, 1080))["offset"] == -2.5

    # c02 以前单独设的偏移照旧（比本场的优先）；「跟本场」（offset = null）只去掉偏移，别的单独设的还在，本场的不动
    d = dm(rec, "c02")
    assert d["offset_src"] == "clip" and d["effective"]["offset"] == 1.5
    d = client.put(f"/api/recs/{R2}/cands/c02/dm_opts", json={"opts": {"offset": None}}).json()
    assert d["offset_src"] == "stream" and d["effective"]["offset"] == -2.5 and d["opts"] == {"area": 0.3}
    assert "dm_tfix" not in store.get(rec, "c02") and dr.own_offset(rec) == -2.5
    # 改别的项、「恢复默认」不动本场的偏移
    client.put(f"/api/recs/{R2}/cands/c01/dm_opts", json={"opts": {"area": 0.5}})
    client.put(f"/api/recs/{R2}/cands/c02/dm_opts", json={"opts": None})
    assert dr.stream_offset(rec) == -2.5 and dm(rec, "c02")["effective"]["offset"] == -2.5

    # 设置页的全局值改了：调过的这场不变，别的场跟着变
    cfg["render"]["danmaku"]["offset"] = 6.0
    assert dm(rec)["effective"]["offset"] == -2.5 and dm(other)["effective"]["offset"] == 6.0
    # 调完以后录播姬才切出来的文件（21:40:00，接着 R2 的结尾）跟同一场
    later = _rec(tmp_path, cfg, rid="22637261-20261004-214000", dur=300.0, cands=one)
    assert dr.own_offset(later) is None and dr.stream_offset(later) == -2.5

    # 改回全局：这场每个文件都去掉；直接设一个数；不是数字的 400
    assert client.put(f"/api/streams/{R2}/dm_offset", json={"offset": None}).json() == {"offset": None, "default": 6.0}
    assert [dr.stream_offset(r) for r in (first, rec, later)] == [None, None, None] and dm(rec)["offset_src"] == "global"
    assert client.put(f"/api/streams/{R1}/dm_offset", json={"offset": 3}).json()["offset"] == 3.0
    assert dr.stream_offset(later) == 3.0 and dr.stream_offset(other) is None
    assert client.put(f"/api/recs/{R2}/cands/c01/dm_opts", json={"opts": {"offset": "abc"}}).status_code == 400
    assert dr.stream_offset(rec) == 3.0


# ---------- 画表情----------

def _emo_raw(dm_type=0, img=None, emots=None):
    """带表情的 DANMU_MSG info：表情弹幕 info[13] 是图（dict），文字里的小表情在 info[15].extra 的 emots。"""
    extra = json.dumps({"emots": emots} if emots else {})
    return json.dumps([[0, 1, 25, 0xFFFFFF, 0, 0, 0, "h", 0, 0, 0, "", dm_type, img or "{}", "{}", {"extra": extra}], "x", [1, "u"]])


def _de(t, text, **kw):
    el = ET.Element("d", {"p": f"{t},1,25,16777215,0,0,123,0", "user": "观众", "raw": _emo_raw(**kw)})
    el.text = text
    return el


BIG = {"url": "http://i0.hdslb.com/bfs/garb/big.png", "width": 162, "height": 162}
DOG = {"[dog]": {"url": "http://i0.hdslb.com/bfs/live/dog.png", "width": 20, "height": 20}}


def _png(color, size=(40, 40)):
    b = io.BytesIO()
    Image.new("RGBA", size, color).save(b, "PNG")
    return b.getvalue()


def test_overlay_chain_moving():
    """跟着弹幕走的图：时间上不重叠的共用一个 overlay（按时间分槽），一个槽一份 ffconcat 图片清单、一个输入；
    x 按 t 匀速走，y、enable 按时间二分取正在的那一段。不限张数：上千张也只有「同屏最多几张」个 overlay。"""
    from asoul_cut import cut

    items = [{"at": 2.0, "until": 12.0, "x": 1920.0, "x1": -50.0, "y": 30}, {"at": 12.0, "until": 16.0, "x": 900.0, "x1": 900.0, "y": 5}]
    slots = cut.moving_slots(items + [{"at": 5.0, "until": 15.0, "x": 1920.0, "x1": -50.0, "y": 90}])
    assert [len(s) for s in slots] == [2, 1]  # 2～12 和 12～16 共用一个槽，5～15 另一个
    y = cut.by_time(items, lambda o: str(o["y"]))
    en = cut.by_time(items, lambda o: f"gte(t,{o['at']:.3f})*lt(t,{o['until']:.3f})")
    assert y == "if(lt(t,12.000),30,5)" and en == "if(lt(t,12.000),gte(t,2.000)*lt(t,12.000),gte(t,12.000)*lt(t,16.000))"
    ovs = [{"file": "sc0.png", "at": 1, "until": 3, "x": 10, "y": 20},
           {"seq": "c_emo_s0.ffconcat", "n": 2, "x": "1", "y": y, "enable": en}, {"seq": "c_emo_s1.ffconcat", "n": 1, "x": "2", "y": "90", "enable": "1"}]
    args, fc = cut.overlay_chain(ovs, 1, "vc", "vo", 30)
    assert args.count("-i") == 3 and args[args.index("c_emo_s0.ffconcat") - 5:args.index("c_emo_s0.ffconcat")] == ["-f", "concat", "-safe", "0", "-i"]
    assert fc.count("overlay=") == 3 and f"overlay=x='1':y='{y}':enable='{en}':eof_action=pass" in fc
    assert fc.endswith("[vo]")
    # 二分：256 张也只套 8 层 if
    many1 = [{"at": float(i), "until": i + 0.5, "y": i} for i in range(256)]
    assert cut.by_time(many1, lambda o: str(o["y"])).count("if(") == 255  # 一共 255 个 if，但一条路上只有 8 个
    # 分槽：上千张、同屏最多 3 张 → 槽数只看同屏的（满 SLOT_MAX 张另开）
    many = [{"file": f"e{i % 7}.png", "at": i * 1.0, "until": i * 1.0 + 3, "x": 1920, "x1": -50, "y": 0} for i in range(1200)]
    slots = cut.moving_slots(many)
    assert sum(len(s) for s in slots) == 1200 and all(len(s) <= cut.SLOT_MAX for s in slots)
    assert len(slots) <= 3 * (1200 // cut.SLOT_MAX + 1)
    for s in slots:
        assert all(float(x["until"]) <= float(y["at"]) for x, y in zip(s, s[1:]))


def test_emote_codes_are_dropped_without_raw_data():
    """录播姬没开「原始数据」时没有表情标记：方括号里的表情代码去掉，剩下的字照画；整条都是代码的不剩字。"""
    f = lambda t: danmaku_render.EMOTE_CODE.sub("", t).strip()  # noqa: E731
    assert f("[2026嘉然的画册动态表情包_扶我下]") == "" and f("好耶[dog][dog]") == "好耶" and f("馍一熬[笑") == "馍一熬[笑"
