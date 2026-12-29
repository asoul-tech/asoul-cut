"""合集：这场直播里的几条候选按播出顺序拼成一条，每章开头贴章节标题。"""

import copy
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from test_cut import R1, R2, _cfg, _rec

from asoul_cut import cut, follow, render, store
from asoul_cut.review.server import create_app

CANDS = [{"id": "c01", "start": 10.0, "end": 30.0, "title": "唱第一首", "summary": "唱了第一首", "status": "approved", "source": "llm", "category": "歌舞"},
         {"id": "c02", "start": 25.0, "end": 50.0, "title": "唱第二首", "status": "approved", "source": "llm", "category": "歌舞"},
         {"id": "c03", "start": 200.0, "end": 230.0, "title": "唱第三首", "status": "pending", "source": "topic", "category": "歌舞"}]


def test_make_collection(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, rid=R2, cands=copy.deepcopy(CANDS))
    client = TestClient(create_app(cfg))
    url = f"/api/streams/{R2}/collection"
    assert client.post(url, json={"keys": [f"{R2}/c01"]}).status_code == 400          # 至少两条
    r = client.post(url, json={"keys": [f"{R2}/c03", f"{R2}/c01", f"{R2}/c02"]})
    assert r.status_code == 200
    c = r.json()
    # 按播出顺序；c01、c02 重叠连成一段，c02 那一章从段内第 15 秒开始
    assert c["source"] == "collection" and c["parts"] == [{"s": 10.0, "e": 50.0}, {"s": 200.0, "e": 230.0}]
    assert [(x["part"], x["at"], x["title"]) for x in c["chapters"]] == [(0, 0.0, "唱第一首"), (0, 15.0, "唱第二首"), (1, 0.0, "唱第三首")]
    assert c["title"] == "合集：唱第一首、唱第二首、唱第三首" and c["category"] == "歌舞" and c["status"] == "pending"
    assert c["transition"]["type"] == cfg["render"]["transition"]
    assert all(store.get(rec, x)["in_collection"] == c["key"] for x in ("c01", "c02", "c03"))
    assert client.post(url, json={"keys": [c["key"], f"{R2}/c01"]}).status_code == 400  # 合集不能再放进合集
    # 实时模式重算候选时合集留着（没审过也不丢）
    follow.publish(rec, [dict(CANDS[0])], partial=True)
    got = {x["id"]: x for x in store.load(rec)["candidates"]}
    assert got[c["id"]]["source"] == "collection" and got[c["id"]]["chapters"]


def test_collection_across_files(tmp_path):
    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, rid=R1, dur=708.6, cands=[{"id": "c01", "start": 600.0, "end": 650.0, "title": "前一个文件的", "status": "approved"}])
    _rec(tmp_path, cfg, rid=R2, cands=copy.deepcopy(CANDS))
    client = TestClient(create_app(cfg))
    c = client.post(f"/api/streams/{R2}/collection", json={"keys": [f"{R2}/c03", f"{R1}/c01"]}).json()
    assert c["rid"] == R1 and c["parts"] == [{"s": 600.0, "e": 650.0}, {"rid": R2, "s": 200.0, "e": 230.0}]


def test_chapter_ass(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    c = {"start": 10, "end": 230, "parts": [{"s": 10, "e": 50}, {"s": 200, "e": 230}], "transition": {"type": "fade", "sec": 0.5},
         "chapters": [{"part": 0, "title": "唱{第一}首"}, {"part": 0, "at": 15, "title": "唱第二首"}, {"part": 1, "title": "唱第三首"}]}
    pieces, kind, T = cut.layout(rec, c)
    name = render.chapter_ass(c, pieces, T, tmp_path / "x_ch.ass", (1920, 1080), "Microsoft YaHei")
    text = (tmp_path / name).read_text(encoding="utf-8-sig")
    assert text.count("Dialogue:") == 3 and "1 / 3　唱｛第一｝首" in text and "{\\fad(250,350)}" in text
    assert "0:00:15.20" in text   # 第二章：段内第 15 秒
    assert "0:00:39.95" in text   # 第三章从转场正中间（39.5 + 0.25）再过 0.2 秒开始
    assert render.chapter_ass({"start": 0, "end": 5}, pieces[:1], 0, tmp_path / "y.ass", (1920, 1080), "x") is None
    assert render.side_files(tmp_path, "x") == [tmp_path / "x_ch.ass"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="没有 ffmpeg")
def test_render_collection(tmp_path):
    """真跑 ffmpeg（CPU、小画面）：两章的合集出片，章节标题那层压进去了。"""
    cfg = _cfg(tmp_path)
    cfg["render"]["video_codec"] = "libx264"
    rec = _rec(tmp_path, cfg, dur=12.0)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30:d=12",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=12", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", str(rec.src)], check=True)
    from asoul_cut.session import load_json, save_json

    m = load_json(rec.p("meta.json"))
    save_json(rec.p("meta.json"), {**m, "width": 320, "height": 180, "fps": 30.0})
    rec = type(rec).from_work(cfg, rec.work)
    c = {"id": "c09", "start": 1, "end": 11, "parts": [{"s": 1, "e": 4}, {"s": 7, "e": 11}], "transition": {"type": "fade", "sec": 0.5},
         "chapters": [{"part": 0, "title": "第一章"}, {"part": 1, "title": "第二章"}]}
    out = render._render(rec, c, tmp_path, "clip", 180, False, "96k", subs=False, log=lambda *_: None)
    assert out.exists() and (tmp_path / "clip_ch.ass").exists()
