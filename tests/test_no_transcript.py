"""直播中整条还没转写（第一块转写还没出来、转写还没跟上这一段）时出片：成片照出，不起标题、不出草稿；单独起标题说清楚。

出片在起标题那一步读 transcript.json 报 FileNotFoundError。"""

import pytest
from fastapi.testclient import TestClient
from test_cut import R1, R2, _cfg, _rec
from test_versions import SEGS, _fake_ffmpeg

from asoul_cut import cover, cut, pipeline, render, store, title
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json

CAND = {"id": "c01", "start": 0.0, "end": 30.0, "status": "approved", "source": "manual", "title": "直播中切的 15:57",
        "live_cut": {"at": 1.0, "edge": 30.0, "back": 60.0}}


def _live(tmp_path, cfg, transcript=None):
    """transcript None = 还没有 transcript.json（跟直播刚开，第一块还没转写出来）。"""
    rec = _rec(tmp_path, cfg, cands=[dict(CAND)])
    if transcript is None:
        rec.p("transcript.json").unlink()
    else:
        save_json(rec.p("transcript.json"), transcript)
    return rec


def _fakes(monkeypatch):
    """假 ffmpeg、假封面；起标题、字幕草稿记下有没有被调到。"""
    _fake_ffmpeg(monkeypatch)
    covers, called = [], {"titles": 0, "draft": 0}

    def fake_cover(rec, c, text=None, force=False, resample=False):
        covers.append(text)
        c["cover"] = {"file": f"clips/{c['id']}/cover.jpg", "text": text}

    def fake_titles(*a, **kw):
        called["titles"] += 1
        return {"titles": ["【嘉然】标题"], "tags": ["嘉然"], "cover_text": "封面字", "description": "简介"}

    def fake_draft(rec, c, force=False, log=print):
        called["draft"] += 1

    monkeypatch.setattr(cover, "make_cover", fake_cover)
    monkeypatch.setattr(title, "generate", fake_titles)
    monkeypatch.setattr(pipeline, "draft", fake_draft)
    return covers, called


def test_finish_without_transcript(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["draft"] = True
    rec = _live(tmp_path, cfg)
    _, called = _fakes(monkeypatch)
    logs = []

    # 无字幕版：照出，不起标题、不出草稿，日志说为什么；
    m = pipeline.finish_clip(rec, "c01", log=logs.append, version="nosub")
    assert m["version"] == "nosub" and m["video"].endswith("clip_nosub.mp4") and m["title"] == ""
    c = store.get(rec, "c01")
    assert "titles" not in c and [o["version"] for o in c["outputs"]] == ["nosub"]
    assert called == {"titles": 0, "draft": 0}
    assert any("整段都还没转写" in s for s in logs) and any("先不出字幕草稿" in s for s in logs)

    # 字幕版也不崩：没有句子可压（出片前审核页面提示过转写没跟上）
    m = pipeline.finish_clip(rec, "c01", log=logs.append, version="sub")
    assert m["version"] == "sub" and called["titles"] == 0
    assert "Dialogue:" not in rec.p("clips", "c01", "clip.ass").read_text(encoding="utf-8")

    # 转写跟上以后：字幕版标「出完又改过字」该重出，再出片照常起标题、出草稿
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 10.0, "segments": SEGS})
    c = store.get(rec, "c01")
    assert cut.transcribed_sec(rec, c) == 10.0
    assert {v["key"]: v for v in render.versions(rec, c)}["sub"]["stale"] is True
    pipeline.finish_clip(rec, "c01", force=True, log=logs.append, version="sub")
    assert called == {"titles": 1, "draft": 1} and store.get(rec, "c01")["titles"]["titles"] == ["【嘉然】标题"]


def test_draft_asr_source_still_runs(tmp_path, monkeypatch):
    """这条选了用火山重新识别出草稿：不靠这边的转写，照出。"""
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["draft"] = True
    rec = _live(tmp_path, cfg)
    store.update(rec, "c01", lambda x: x.update(draft_source="asr"))
    _, called = _fakes(monkeypatch)
    pipeline.finish_clip(rec, "c01", log=lambda s: None, version="nosub")
    assert called == {"titles": 0, "draft": 1}


def test_transcribed_sec(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _live(tmp_path, cfg)
    c = store.get(rec, "c01")
    assert cut.transcribed_sec(rec, c) == 0.0 and cut.segments(cut.layout(rec, c)[0], "") == []
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 0.0, "segments": []})  # 第一块转写出来前的样子
    assert cut.transcribed_sec(rec, c) == 0.0
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 12.5, "segments": SEGS})
    assert cut.transcribed_sec(rec, c) == 12.5
    save_json(rec.p("transcript.json"), {"segments": SEGS})  # 跟完了（不是 partial）：整条都有
    assert cut.transcribed_sec(rec, c) == 30.0

    # 跨文件（断流重连后接到的新文件还没转写）：新文件那段没有句子，前一段照旧
    r1 = _rec(tmp_path, cfg, rid=R1, dur=708.6, segs=[{"s": 655.0, "e": 657.0, "t": "前一个文件的话"}])
    c2 = {"id": "c09", "start": 650, "end": 662.5, "parts": [{"s": 650, "e": 662.5}, {"rid": R2, "s": 0, "e": 15}]}
    rec.p("transcript.json").unlink()
    pieces, _, _ = cut.layout(r1, c2)
    assert [s["t"] for s in cut.segments(pieces, "")] == ["前一个文件的话"]
    assert cut.transcribed_sec(r1, c2) == 12.5


def test_titles_need_transcript(tmp_path, monkeypatch):
    """单独点「生成标题」：整条还没转写时说清楚、不调模型（只看得到直播标题和弹幕，起了也是编的）。"""
    cfg = _cfg(tmp_path)
    rec = _live(tmp_path, cfg)

    def no_llm(*a, **kw):
        raise AssertionError("整条还没转写时不该调模型")

    monkeypatch.setattr(title, "make_llm", no_llm)
    with pytest.raises(title.NoTranscript, match="整段都还没转写"):
        title.generate(rec, store.get(rec, "c01"), force=True)
    # 转写只跟到这条开头之前（跟直播时转写还没轮到这一段）也一样
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 20.0, "segments": SEGS})
    store.update(rec, "c01", lambda x: x.update(start=25.0, end=40.0))
    with pytest.raises(title.NoTranscript):
        title.generate(rec, store.get(rec, "c01"), force=True)

    client = TestClient(create_app(cfg))
    r = client.post(f"/api/recs/{R2}/cands/c01/titles")
    assert r.status_code == 400 and "整段都还没转写" in r.json()["detail"]


def test_text_fields_without_titles(tmp_path, monkeypatch):
    """还没有 AI 标题（直播中切的、整条还没转写）：页面照样有标题、简介框。"""
    cfg = _cfg(tmp_path)
    rec = _live(tmp_path, cfg)
    client = TestClient(create_app(cfg))

    d = client.get(f"/api/recs/{R2}/cands/c01/text").json()
    assert d["title"] == "" and d["auto_desc"] == d["desc"] == title.manual_desc(rec, "", 0.0)

    def no_llm(*a, **kw):
        raise AssertionError("整条还没转写时检查不该调模型")

    monkeypatch.setattr(title, "check", no_llm)
    r = client.post(f"/api/recs/{R2}/cands/c01/check", json={"title": "【嘉然】自己写的标题", "desc": ""}).json()
    assert r["no_text"] and r["desc_empty"] and r["title"] is None and r["title_banned"] == []
    # 转写跟上了但这段一句都没有（11-07 嘉然 3D 场开头 10 分钟火山 +0 句）：一样不调模型
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 60.0, "segments": []})
    assert cut.transcribed_sec(rec, store.get(rec, "c01")) == 30.0
    r = client.post(f"/api/recs/{R2}/cands/c01/check", json={"title": "【嘉然】自己写的标题", "desc": "简介"}).json()
    assert r["no_text"] and not r["desc_empty"]

    # auto_desc 还是没改过时的那份
    client.patch(f"/api/recs/{R2}/cands/c01", json={"chosen_title": "【嘉然】自己写的标题", "desc": "自己写的简介"})
    d2 = client.get(f"/api/recs/{R2}/cands/c01/text").json()
    assert d2["title"] == "【嘉然】自己写的标题" and d2["desc"] == "自己写的简介" and d2["auto_desc"] == d["auto_desc"]
