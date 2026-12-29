"""字幕草稿开关（[subtitle] draft，设置页第 5 步）：关了出片不再另出草稿，成片和清单照旧。"""

from fastapi.testclient import TestClient
from test_cut import _cfg, _rec
from test_versions import SEGS, _fake_ffmpeg

from asoul_cut import cover, pipeline, title
from asoul_cut import setup as setupmod
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json


def test_draft_toggle(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    p = tmp_path / "config.toml"
    p.write_text("[subtitle]\nlyrics = true  # 认歌\n", encoding="utf-8")
    cfg["_config_path"] = str(p)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved",
                                                 "chosen_title": "【嘉然】标题"}])
    _fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(title, "generate", lambda *a, **kw: {"titles": ["【嘉然】标题"], "tags": ["嘉然"], "cover_text": "封面字",
                                                           "description": "简介"})

    def fake_cover(rec, c, text=None, force=False, resample=False):
        c["cover"] = {"file": f"clips/{c['id']}/cover.jpg", "text": text}

    monkeypatch.setattr(cover, "make_cover", fake_cover)
    drafts = []  # 真的字幕草稿会读 secrets.toml、送云端识别
    monkeypatch.setattr(pipeline, "draft", lambda rec, c, force=False, log=print: drafts.append(c["id"]))

    # 关掉：写进 config.toml（别的注释留着），正在用的 cfg 原地换掉
    assert "不再顺手出 draft.ass" in setupmod.save_draft(cfg, False)
    text = p.read_text(encoding="utf-8")
    assert cfg["subtitle"]["draft"] is False and "draft = false" in text and "# 认歌" in text
    m = pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None)
    assert drafts == [] and m["video"].endswith("clip.mp4")  # 没出草稿，成片和清单照旧
    assert load_json(rec.p("clips", "c01", pipeline.MANIFEST))["output"] == m["output"]

    # 接口：设置页读到开关、改了马上生效
    client = TestClient(create_app(cfg))
    assert client.get("/api/setup").json()["draft"]["on"] is False
    r = client.put("/api/setup/draft", json={"on": True})
    assert r.status_code == 200 and "已打开" in r.json()["message"] and cfg["subtitle"]["draft"] is True
    rec.cfg = cfg  # 审核界面每个请求都按现在的 cfg 新建 Recording（finish_clip 的 bind_rec 给的是副本）
    pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None)
    assert "c01" in drafts
    assert client.put("/api/setup/draft", json={"on": False}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert cfg["subtitle"]["draft"] is True
