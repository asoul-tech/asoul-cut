
import subprocess

import pytest
from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import cover, media, pipeline, render, store, title
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json

SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句"}, {"s": 2.2, "e": 3.0, "t": "第二句"}]


def _fake_ffmpeg(monkeypatch):
    """假 ffmpeg：记下命令，在 cwd 里写出输出文件。"""
    calls = []

    def run(cmd, cwd=None, quiet=False, low=False):
        calls.append(cmd)
        (cwd / cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(media, "run", run)
    return calls


def test_versions_stored_apart(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved"}])
    calls = _fake_ffmpeg(monkeypatch)
    c = store.get(rec, "c01")

    # 无字幕版：不写字幕文件、滤镜里没有 subtitles，存成 clip_nosub.mp4
    p = render.render_clip(rec, c, version="nosub", log=lambda s: None)
    assert p.name == "clip_nosub.mp4" and calls[-1][-1] == "clip_nosub.mp4"
    assert not any("subtitles=" in x for x in calls[-1])
    assert not rec.p("clips", "c01", "clip_nosub.ass").exists() and not rec.p("clips", "c01", "clip.mp4").exists()
    # 字幕版：clip.mp4 + clip.ass / clip.srt，无字幕版那份不动
    p2 = render.render_clip(rec, c, version="sub", log=lambda s: None)
    assert p2.name == "clip.mp4" and "subtitles=clip.ass" in calls[-1][calls[-1].index("-vf") + 1]
    assert rec.p("clips", "c01", "clip.srt").exists() and p.exists()

    # 元数据：候选里记了两版；versions() 都在，字幕版没过期
    renders = store.get(rec, "c01")["renders"]
    assert set(renders) == {"sub", "nosub"} and renders["sub"]["subs"] and "subs" not in renders["nosub"]
    vs = {v["key"]: v for v in render.versions(rec, store.get(rec, "c01"))}
    assert vs["sub"]["exists"] and vs["nosub"]["exists"] and vs["sub"]["stale"] is False
    assert vs["sub"]["label"] == "字幕版" and vs["nosub"]["file"] == "clips/c01/clip_nosub.mp4"
    # 出完字幕版又改了字：stale，提示要重出
    store.set_edit(rec, 1.0, "第一句", text="改过的第一句")
    vs = {v["key"]: v for v in render.versions(rec, store.get(rec, "c01"))}
    assert vs["sub"]["stale"] is True
    render.render_clip(rec, store.get(rec, "c01"), version="sub", force=True, log=lambda s: None)
    assert {v["key"]: v for v in render.versions(rec, store.get(rec, "c01"))}["sub"]["stale"] is False
    assert render.latest_version(rec, store.get(rec, "c01")) == "sub"

    with pytest.raises(ValueError, match="不认识的成片版本"):
        render.check_version("danmu")


def test_finish_version_and_manifest(tmp_path, monkeypatch):
    """之后出字幕版：清单指向字幕版，封面和字幕草稿不重做（同一版重出才重做）。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved",
                                                 "chosen_title": "【嘉然】标题"}])
    _fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(title, "generate", lambda *a, **kw: {"titles": ["【嘉然】标题"], "tags": ["嘉然"], "cover_text": "封面字",
                                                           "description": "简介"})
    covers = []

    def fake_cover(rec, c, text=None, force=False, resample=False):
        covers.append(force)
        c["cover"] = {"file": f"clips/{c['id']}/cover.jpg", "text": text}

    monkeypatch.setattr(cover, "make_cover", fake_cover)
    drafts = []  # 字幕草稿换成假的：真的会读 secrets.toml、送云端识别
    monkeypatch.setattr(pipeline, "draft", lambda rec, c, force=False, log=print: drafts.append(force))
    cfg["subtitle"]["draft"] = True
    m = pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None, version="nosub")
    assert m["version"] == "nosub" and m["video"].endswith("clip_nosub.mp4")
    assert load_json(rec.p("clips", "c01", "info.json"))["version"] == "nosub"
    m = pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None, version="sub")
    assert m["version"] == "sub" and m["video"].endswith("clip.mp4")
    pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None, version="sub")
    assert covers == [True, False, True]  # 第一次挑封面；第一次出字幕版沿用；字幕版重出才重挑
    # 字幕草稿不看 force：重出也不强制重做，按草稿自己的缓存判断（见 test_draft_source）
    assert drafts == [False, False, False]
    # 不指定版本写清单：用最近出的那一版
    assert pipeline.write_manifest(rec, store.get(rec, "c01"), log=lambda s: None)["version"] == "sub"

    # 接口：出片带 version、查各版本
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}/cands/c01"
    assert client.post(base + "/finish", params={"version": "danmu"}).status_code == 400
    v = client.get(base + "/versions").json()
    assert [x["key"] for x in v["versions"]] == list(render.VERSIONS) and v["latest"] == "sub"
    assert all(x["exists"] for x in v["versions"] if x["key"] in ("sub", "nosub"))


def test_real_ffmpeg_two_versions(tmp_path):
    """真的跑一次 ffmpeg（合成 3 秒小视频、CPU 编码）：两版都出得来、时长一样、文件不一样。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    cfg = _cfg(tmp_path)
    cfg["render"].update(max_height=180, cq=35)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 2.5, "status": "approved"}])
    rec.meta.update(width=320, height=180, fps=25)
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=3",
                    "-f", "lavfi", "-i", "sine=f=440:d=3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(rec.src)], check=True)
    c = store.get(rec, "c01")
    a = render.render_clip(rec, c, version="nosub", log=lambda s: None)
    b = render.render_clip(rec, c, version="sub", log=lambda s: None)
    assert a != b and a.stat().st_size > 0 and b.stat().st_size > 0 and a.read_bytes() != b.read_bytes()
    for f in (a, b):
        out = subprocess.run([media.ffprobe({"paths": {}}), "-v", "error", "-show_entries", "format=duration", "-of",
                              "csv=p=0", str(f)], capture_output=True, text=True).stdout
        assert float(out) == pytest.approx(2.0, abs=0.2)
