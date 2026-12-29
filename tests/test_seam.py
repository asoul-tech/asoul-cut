"""跨录播文件无缝接上：录播姬「根据视频时间 / 文件大小自动分段」切开的前后两个文件是接着录的，
前一段到文件结尾、后一段从下一个文件开头开始的，出片时不加转场、不淡入淡出（cut.seamless / runs）；
审核页面新建片段能跨几个文件（POST /api/streams/{rid}/cands）、并入下一条把中间补上、段的结尾不超过文件长度。
断流重连（中间丢了一段）照旧用转场。最后一个用例真跑 ffmpeg（合成小视频切成三个文件）。"""

import copy
import subprocess

import pytest
from fastapi.testclient import TestClient

from asoul_cut import cut, media, store
from asoul_cut.config import DEFAULTS
from asoul_cut.review.server import create_app
from asoul_cut.session import Recording, save_json

# 录播姬每 10 分钟分段：A、B 接着录（差 0.4 秒），C 是断流重连后的（空了 14 秒多）
A, B, C = "22637261-20261113-200000", "22637261-20261113-201000", "22637261-20261113-202000"
STARTS = {A: "2026-11-13T20:00:00.2000000+08:00", B: "2026-11-13T20:10:00.6000000+08:00", C: "2026-11-13T20:20:15.0000000+08:00"}


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["subtitle"]["lyrics"] = False
    return cfg


def _rec(tmp_path, cfg, rid, dur=600.0, cands=None, start=None, src=None, **meta) -> Recording:
    w = tmp_path / "work" / rid
    w.mkdir(parents=True, exist_ok=True)
    src = src or tmp_path / f"{rid}.flv"
    save_json(w / "meta.json", {"duration": dur, "width": 1920, "height": 1080, "fps": 60.0, "acodec": "aac", "source": str(src),
                                "record_info": {"roomid": "22637261", "name": "嘉然今天吃什么", "title": "测试",
                                                "start_time": start or STARTS[rid]}, **meta})
    save_json(w / "transcript.json", {"segments": []})
    rec = Recording(src=src, work=w, cfg=cfg)
    store.save(rec, {"candidates": cands or []})
    return rec


def _cand(cid, s, e, **kw):
    return {"id": cid, "start": s, "end": e, "title": cid, "summary": "", "status": "pending", "source": "llm", **kw}


def test_contiguous_and_layout(tmp_path):
    cfg = _cfg(tmp_path)
    ra, rb, rc = (_rec(tmp_path, cfg, x) for x in (A, B, C))
    assert cut.contiguous(ra, rb) and not cut.contiguous(rb, rc) and not cut.contiguous(rb, ra)

    # A 结尾 + B 整个（无缝）+ C 开头（断流重连，转场）
    c = {"start": 550, "end": 600, "transition": {"type": "fade", "sec": 0.5},
         "parts": [{"s": 550, "e": 600}, {"rid": B, "s": 0, "e": 600}, {"rid": C, "s": 0, "e": 30}]}
    pieces, kind, T = cut.layout(ra, c)
    assert [p.seam for p in pieces] == [False, True, False] and (kind, T) == ("fade", 0.5)
    assert [p.out for p in pieces] == [0, 50, 649.5] and cut.total(pieces) == pytest.approx(679.5)
    assert [(p.lo, p.hi) for p in pieces] == [(0, 50), (50, 649.75), (649.75, 679.5)]
    assert cut.runs(pieces) == [[0, 1], [2]]

    # 全都无缝接上：没有转场，时长不减
    c2 = {"start": 550, "end": 600, "transition": {"type": "fade", "sec": 0.5}, "parts": [{"s": 550, "e": 600}, {"rid": B, "s": 0, "e": 20}]}
    pieces, kind, T = cut.layout(ra, c2)
    assert (kind, T) == ("none", 0.0) and cut.total(pieces) == 70 and pieces[1].lo == 50
    # 没到文件结尾（中间剪掉了一秒）：照旧用转场
    c2["parts"][0]["e"] = 599
    assert cut.layout(ra, c2)[1] == "fade"
    # 同一个文件里的两段不算
    pieces, kind, _ = cut.layout(ra, {"start": 0, "end": 600, "parts": [{"s": 0, "e": 10}, {"s": 20, "e": 600}]})
    assert not any(p.seam for p in pieces) and kind != "none"


def test_filter_graph_groups_seams(tmp_path):
    cfg = _cfg(tmp_path)
    ra = _rec(tmp_path, cfg, A)
    _rec(tmp_path, cfg, B)
    _rec(tmp_path, cfg, C)
    c = {"start": 550, "end": 600, "transition": {"type": "fade", "sec": 0.5},
         "parts": [{"s": 550, "e": 600}, {"rid": B, "s": 0, "e": 600}, {"rid": C, "s": 0, "e": 30}]}
    pieces, kind, T = cut.layout(ra, c)
    _, graph = cut.filter_graph(pieces, kind, T, (1920, 1080), 60, None)
    assert "[v0][a0][v1][a1]concat=n=2:v=1:a=1[gv0][ga0]" in graph
    assert "[gv0][v2]xfade=transition=fade:duration=0.500:offset=649.500[vc]" in graph
    assert "[ga0][a2]acrossfade=n=2:d=0.500[a]" in graph
    chains = cut.audio_chains(pieces, kind, T, join=False)
    assert "afade=t=out" not in chains[0] and "afade" not in chains[1]  # 无缝接上的两头不淡

    # 硬切：无缝接上那一处不淡，断流重连那一处照旧两头淡一下
    c["transition"] = {"type": "none"}
    pieces, kind, T = cut.layout(ra, c)
    chains = cut.audio_chains(pieces, kind, T, join=False)
    assert "afade=t=in" in chains[0] and "afade=t=out" not in chains[0]
    assert "afade=t=in" not in chains[1] and "afade=t=out" in chains[1] and "afade=t=in" in chains[2]


def test_validate_clamps_to_file_end(tmp_path):
    cfg = _cfg(tmp_path)
    ra = _rec(tmp_path, cfg, A)
    _rec(tmp_path, cfg, B, dur=598.0)
    assert cut.validate(ra, [{"s": 550, "e": 640}, {"rid": B, "s": 0, "e": 700}]) == [
        {"s": 550, "e": 600.0}, {"rid": B, "s": 0, "e": 598.0}]
    save_json(ra.p("live.json"), {"status": "running"})  # 正在录的不截（时长一直在涨）
    assert cut.validate(ra, [{"s": 550, "e": 640}])[0]["e"] == 640


def test_review_api_span_and_merge(tmp_path):
    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, A, cands=[_cand("c01", 500, 580)])
    _rec(tmp_path, cfg, B, cands=[_cand("c01", 100, 200), _cand("c02", 590, 598)])
    _rec(tmp_path, cfg, C, cands=[_cand("c01", 5, 20)])
    client = TestClient(create_app(cfg))

    d = client.get(f"/api/streams/{A}").json()
    assert [p["cont"] for p in d["parts"]] == [False, True, False]

    # 新建片段跨三个文件（开播后的时间：C 的文件名是 20:20:00，offset 1200）
    r = client.post(f"/api/streams/{A}/cands", json={"start": 550, "end": 1230, "title": "跨文件"})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["rid"] == A and c["files"] == 3 and c["source"] == "manual"
    assert c["parts"] == [{"s": 550, "e": 600}, {"rid": B, "s": 0, "e": 600}, {"rid": C, "s": 0, "e": 30}]
    assert (c["start"], c["end"]) == (550, 600)
    # 开始时间落在 A 的最后零点几秒：放在 B 里
    c = client.post(f"/api/streams/{A}/cands", json={"start": 599.6, "end": 640}).json()
    assert c["rid"] == B and not c.get("parts") and (c["start"], c["end"]) == (0, 40)
    assert client.post(f"/api/streams/{A}/cands", json={"start": 5000, "end": 5100}).status_code == 400

    # 并入下一条：A 和 B 接着录的，中间补上（A 到结尾、B 从开头）
    c = client.post(f"/api/recs/{A}/cands/c01/merge", json={"key": f"{B}/c01"}).json()
    assert c["parts"] == [{"s": 500, "e": 600.0}, {"rid": B, "s": 0.0, "e": 200}]
    rb = Recording.from_work(cfg, tmp_path / "work" / B)
    assert cut.layout(Recording.from_work(cfg, tmp_path / "work" / A), c)[1] == "none"  # 无缝接上
    assert store.get(rb, "c01")["status"] == "merged"
    # B → C 是断流重连：照旧两段、中间不补
    c = client.post(f"/api/recs/{B}/cands/c02/merge", json={"key": f"{C}/c01"}).json()
    assert c["parts"] == [{"s": 590, "e": 598}, {"rid": C, "s": 5, "e": 20}]


def test_real_ffmpeg_seam(tmp_path):
    """合成 6 秒小视频，按 2 秒一个文件切成三个（像录播姬自动分段），A 后半 + B 整个（无缝）+ C 一段（转场），真出一次片。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    cfg = _cfg(tmp_path)
    whole = tmp_path / "whole.flv"
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=6",
                    "-f", "lavfi", "-i", "sine=f=440:d=6", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
                    "-c:a", "aac", "-shortest", str(whole)], check=True)
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(whole), "-c", "copy", "-f", "segment",
                    "-segment_time", "2", "-reset_timestamps", "1", str(tmp_path / "seg%d.flv")], check=True)
    recs, t = [], 0.0
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 11, 13, 20, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    for i, rid in enumerate((A, B, C)):
        src = tmp_path / f"seg{i}.flv"
        dur = media.probe(cfg, src)["duration"]
        st = (t0 + timedelta(seconds=t)).isoformat(timespec="microseconds")
        recs.append(_rec(tmp_path, cfg, rid, dur=dur, src=src, start=st, width=320, height=180, fps=25.0))
        t += dur
    ra, rb, rc = recs
    c = {"start": 1.0, "end": ra.duration, "transition": {"type": "fade", "sec": 0.3},
         "parts": [{"s": 1.0, "e": ra.duration}, {"rid": B, "s": 0, "e": rb.duration}, {"rid": C, "s": 0.6, "e": 1.8}]}
    pieces, kind, T = cut.layout(ra, c)
    assert [p.seam for p in pieces] == [False, True, False] and kind == "fade"
    want = cut.total(pieces)
    args, graph = cut.filter_graph(pieces, kind, T, (320, 180), 25, None)
    out = tmp_path / "out.mp4"
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args, "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)], check=True)
    got = media.probe(cfg, out)["duration"]
    assert got == pytest.approx(want, abs=0.15)
