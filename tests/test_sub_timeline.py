"""审核页面的字幕时间轴：拆开、合并、拖起止、还原（原文不动，叠加在 transcript_edits.json）、波形、出片时怎么显示。"""

import wave as stdwave

import numpy as np
import pytest
from test_cut import R2, _cfg, _rec

from asoul_cut import render, store, waveform
from asoul_cut.transcript import load_edited, split_point


def _w(text, t0, step):
    """逐字时间：每个字 step 秒（标点粘在前一个字上）。"""
    out, t = [], t0
    for ch in text:
        if ch in "，。？！" and out:
            out[-1][2] += ch
            continue
        out.append([round(t, 3), round(t + step * 0.9, 3), ch])
        t += step
    return out


LONG = "所以每当小琳走在落叶上时，心里想的都是和奶淇琳度过每一个秋天"
SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句", "spk": "0:1", "w": _w("第一句", 1.0, 0.3)},
        {"s": 10.0, "e": 0, "t": LONG, "spk": "0:2", "member": "乃琳", "w": _w(LONG, 10.0, 0.25)},
        {"s": 30.0, "e": 31.0, "t": "嗯，应该会很幸福吧。", "spk": "0:2", "w": _w("嗯，应该会很幸福吧。", 30.0, 0.12)}]
SEGS[1]["e"] = SEGS[1]["w"][-1][1]
K_LONG = {"s": 10.0, "orig": LONG}


def _rec_tl(tmp_path):
    return _rec(tmp_path, _cfg(tmp_path), segs=[dict(s) for s in SEGS])


def test_split_point_by_time_and_char():
    line = {"s": SEGS[1]["s"], "e": SEGS[1]["e"], "text": LONG, "w": SEGS[1]["w"]}
    k = LONG.index("心")
    # 光标放在「心」前面：第二句从「心」开始念的时候开始
    assert split_point(line, at_char=k) == (k, pytest.approx(SEGS[1]["w"][12][0]))
    # 播放位置在「心」附近（逗号后面优先）
    assert split_point(line, at_time=SEGS[1]["w"][12][0] + 0.2)[0] == k
    # 离标点远：拆在最近的字缝
    j = LONG.index("和")  # 逗号粘在前一个字上，「和」是第 j - 1 个字
    assert split_point(line, at_time=SEGS[1]["w"][j - 1][0] + 0.02)[0] == j
    assert split_point(line, at_time=SEGS[1]["w"][j - 1][0] - 0.2)[0] == j - 1
    with pytest.raises(ValueError):
        split_point(line, at_char=0)
    # 没有逐字时间：按字数比例，时间就用给的
    k2, t2 = split_point({"s": 0, "e": 10, "text": "一二三四五六七八九十"}, at_time=3.2)
    assert (k2, t2) == (3, 3.2)


def test_split_join_restore(tmp_path):
    rec = _rec_tl(tmp_path)
    store.set_edit(rec, 10.0, LONG, text=LONG.replace("小琳", "小林"))  # 原来改过的字
    a, b = store.split_line(rec, K_LONG, at_char=LONG.index("心"))
    assert a["text"] == "所以每当小林走在落叶上时，" and b["text"].startswith("心里想的")
    assert a["src"] == b["src"] == [[10.0, LONG]]
    assert a["e"] <= b["s"] and a["e"] == pytest.approx(SEGS[1]["w"][11][1])  # 第一句到它最后一个字念完
    got = load_edited(rec)
    assert [s["t"][:4] for s in got] == ["第一句", "所以每当", "心里想的", "嗯，应该"]  # 原句不出了
    assert all(s.get("op") == "split" for s in got[1:3])
    assert [s.get("member") for s in got[1:3]] == ["乃琳", "乃琳"]  # 跟着原句声纹认的
    # 按编号整批标的说话人照样管它们
    store.set_speaker(rec, "0:2", "嘉然")
    assert load_edited(rec)[1]["member"] == "嘉然"
    # 后一半再拆、再标人、改字，都走补句那套
    c, d = store.split_line(rec, {"line": b["id"]}, at_time=SEGS[1]["w"][LONG.index("度") - 1][0])
    assert c["id"] == b["id"] and d["text"].startswith("度过")
    store.set_labels(rec, [{"line": d["id"]}], "乃琳")
    store.set_line(rec, c["id"], text="心里想的都是和奶淇琳")
    got = load_edited(rec)
    assert [s["t"] for s in got[2:4]] == ["心里想的都是和奶淇琳", "度过每一个秋天"] and got[3]["member"] == "乃琳"
    # 删掉替的句子只标记（原句不冒出来），能恢复
    assert store.set_line(rec, d["id"], text="")["deleted"] is True
    got = load_edited(rec)
    assert got[3]["deleted"] and LONG not in [s["t"] for s in got]
    store.set_line(rec, d["id"], deleted=False)
    # 合并：拆开的两句并回一句；和下一句原句合并
    j = store.join_lines(rec, {"line": a["id"]}, {"line": c["id"]})
    assert j["text"] == "所以每当小林走在落叶上时，心里想的都是和奶淇琳" and j["src"] == [[10.0, LONG], [10.0, LONG]]
    j2 = store.join_lines(rec, {"line": d["id"]}, {"s": 30.0, "orig": SEGS[2]["t"]})
    assert j2["text"] == "度过每一个秋天嗯，应该会很幸福吧。" and j2["e"] == 31.0
    assert len(load_edited(rec)) == 3
    # 还原：连着的（拆开的另一半、并进来的原句）一起回到转写原来的样子，原来的改字还在
    assert store.restore_line(rec, {"line": j["id"]}) == 2
    got = load_edited(rec)
    assert [s["t"] for s in got] == ["第一句", LONG.replace("小琳", "小林"), SEGS[2]["t"]]
    assert got[1]["edited"] and not any(s.get("src") for s in got)


def test_retime_and_plain_lines(tmp_path):
    rec = _rec_tl(tmp_path)
    x = store.retime_line(rec, {"s": 1.0, "orig": "第一句"}, 0.8, 2.6)
    got = load_edited(rec)
    assert (got[0]["s"], got[0]["e"], got[0]["op"], got[0]["t"]) == (0.8, 2.6, "time", "第一句")
    store.retime_line(rec, {"line": x["id"]}, 0.9, 2.4)
    assert load_edited(rec)[0]["e"] == 2.4
    assert store.restore_line(rec, {"s": 1.0, "orig": "第一句"}) == 1  # 按原句也能还原
    assert load_edited(rec)[0] == SEGS[0]
    # 人工补的句子：拆开还是两句补的（没有逐字时间按比例），合并吃掉补句、还原时放回去
    p = store.add_line(rec, 20.0, 24.0, "补的一句话然后还有半句")
    p1, p2 = store.split_line(rec, {"line": p["id"]}, at_time=21.85)
    assert not p1.get("src") and p2["s"] == 21.85 and (p1["text"], p2["text"]) == ("补的一句话", "然后还有半句")
    with pytest.raises(ValueError):
        store.restore_line(rec, {"line": p1["id"]})
    j = store.join_lines(rec, {"line": p2["id"]}, {"s": 30.0, "orig": SEGS[2]["t"]})
    assert j["absorbed"][0]["id"] == p2["id"]
    store.restore_line(rec, {"line": j["id"]})
    assert [s["t"] for s in load_edited(rec)][-2:] == ["然后还有半句", SEGS[2]["t"]]
    for bad in [lambda: store.split_line(rec, {"s": 1.0, "orig": "第一句"}, at_char=3),
                lambda: store.retime_line(rec, {"s": 1.0, "orig": "第一句"}, 2, 2)]:
        with pytest.raises(ValueError):
            bad()
    with pytest.raises(KeyError):
        store.split_line(rec, {"line": "a99"}, at_char=1)


def test_split_lines_in_clip(tmp_path):
    """拆开的句子出片时就是两句字幕；字幕指纹跟着变（页面标「出完又改过字」）。"""
    rec = _rec_tl(tmp_path)
    c = {"id": "c01", "start": 0.5, "end": 32}
    before = render.subs_digest(rec, c)
    store.split_line(rec, K_LONG, at_char=LONG.index("心"))
    segs, _ = render.clip_segments(rec, c, log=lambda m: None)
    assert [s["t"][:4] for s in segs] == ["第一句", "所以每当", "心里想的", "嗯，应该"]
    assert render.subs_digest(rec, c) != before


def test_timeline_api(tmp_path):
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=[dict(s) for s in SEGS], cands=[{"id": "c01", "start": 0.5, "end": 32, "title": "t", "status": "pending"}])
    cl = TestClient(create_app(cfg))
    got = cl.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 40}).json()
    long = got[1]
    assert long["scr"][1][0] == pytest.approx(SEGS[1]["w"][12][0]) and long["scr"][1][1].startswith("心里")  # 出片时一屏放不下，在「心」换屏
    assert long["dt"] == LONG.replace("，", " ")
    assert got[0]["he"] == pytest.approx(2.8) and "he" not in got[1] or got[1]["he"] <= 30  # 说完多停 0.8 秒
    r = cl.post(f"/api/recs/{R2}/split", json={"item": {"s": 10.0, "orig": LONG}, "at_char": LONG.index("心")})
    a, b = r.json()["lines"]
    got = cl.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 40}).json()
    assert [s.get("added") for s in got] == [None, a["id"], b["id"], None] and got[1]["op"] == "split"
    assert cl.put(f"/api/recs/{R2}/times", json={"item": {"line": a["id"]}, "s": 10.0, "e": 12.9}).json()["line"]["e"] == 12.9
    assert cl.put(f"/api/recs/{R2}/lines/{b['id']}", json={"deleted": True}).json()["line"]["deleted"]
    assert cl.post(f"/api/recs/{R2}/join", json={"a": {"line": a["id"]}, "b": {"line": b["id"]}}).status_code == 400  # 删掉的先恢复
    cl.put(f"/api/recs/{R2}/lines/{b['id']}", json={"deleted": False})
    assert cl.post(f"/api/recs/{R2}/join", json={"a": {"line": a["id"]}, "b": {"line": b["id"]}}).status_code == 200
    assert cl.post(f"/api/recs/{R2}/restore", json={"item": {"s": 10.0, "orig": LONG}}).json() == {"n": 1}
    assert cl.post(f"/api/recs/{R2}/split", json={"item": {"line": "a99"}, "at_char": 1}).status_code == 404
    assert cl.post(f"/api/recs/{R2}/split", json={"item": {"s": 10.0}, "at_char": 1}).status_code == 400
    # 波形：读工作目录的 audio.wav
    sr = 16000
    x = np.zeros(sr * 4, dtype="<i2")
    x[sr: sr + 800] = 20000  # 第 1 秒有声音
    with stdwave.open(str(rec.p("audio.wav")), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes(x.tobytes())
    w = cl.get(f"/api/recs/{R2}/wave", params={"t0": 0.5, "t1": 2, "step": 0.1}).json()
    assert w["step"] == pytest.approx(0.1) and len(w["peaks"]) == 15
    assert w["peaks"][5] == 255 and w["peaks"][0] == 0


def test_wave_reads_live_header(tmp_path):
    """跟直播时边写边读：头部的长度还没回填也照文件实际大小读。"""
    rec = _rec(tmp_path, _cfg(tmp_path))
    from asoul_cut.follow import WavWriter

    ww = WavWriter(rec.p("audio.wav"))
    ww.write(np.full(16000 * 2, 1000, dtype="<i2").tobytes())  # 写了 2 秒没 flush
    ww.f.flush()
    out = waveform.peaks(rec, 0, 3, 0.5)
    assert len(out["peaks"]) == 4
    ww.close()
