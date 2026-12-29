"""剪辑和截图：拼上后面的片段时中间不带上、多段候选的弹幕规则不算剪掉的部分；播放器截的一帧做封面（有封面 / 还没封面）、截原片的一帧。
页面上拖一段、选几句的操作在临时审核页面里用无头 Edge 走的，这里只测后端。"""

import io
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_cover_bg import _png
from test_cover_edit import _setup as _cover_setup
from test_cut import R1, R2, _cand, _cfg, _rec
from test_styles import _app_cfg

from asoul_cut import categories, cover, media, store
from asoul_cut.review import server
from asoul_cut.review.server import create_app


def _two_cands(tmp_path):
    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, rid=R2, cands=[dict(_cand(100, 160, "聊到一半"), id="c01", status="pending"),
                                       dict(_cand(300, 330, "别的事"), id="c02", status="pending"),
                                       dict(_cand(600, 650, "又接着聊"), id="c03", status="pending")])
    return cfg, TestClient(create_app(cfg)), f"/api/recs/{R2}/cands/c01"


def test_join_later_keeps_gap(tmp_path):
    """拼上后面的片段：隔着别的候选也能拼，中间不带上；拆回原来的还能恢复。"""
    _, client, url = _two_cands(tmp_path)
    c = client.post(f"{url}/merge", json={"key": f"{R2}/c03", "keep_gap": True}).json()
    assert c["parts"] == [{"s": 100, "e": 160}, {"s": 600, "e": 650}] and (c["start"], c["end"]) == (100, 650)
    keys = [x["key"] for x in client.get(f"/api/streams/{R2}").json()["candidates"]]
    assert f"{R2}/c03" not in keys and f"{R2}/c02" in keys  # 被拼进来的不再显示，隔着的那条不受影响
    client.post(f"{url}/split")
    got = {x["id"]: x for x in client.get(f"/api/recs/{R2}").json()["candidates"]}
    assert got["c01"].get("parts") is None and (got["c01"]["start"], got["c01"]["end"]) == (100, 160) and got["c03"]["status"] == "pending"


def test_merge_without_keep_gap_unchanged(tmp_path):
    """「并入下一条」（不带 keep_gap）照旧连中间一起接成一段。"""
    _, client, url = _two_cands(tmp_path)
    c = client.post(f"{url}/merge", json={"key": f"{R2}/c02"}).json()
    assert c["parts"] is None and (c["start"], c["end"]) == (100, 330)


def test_join_overlapping_becomes_one(tmp_path):
    """要拼的和前面挨着 / 压着的：连成一段，不会因为重叠报错。"""
    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, rid=R2, cands=[dict(_cand(100, 160, "前"), id="c01", status="pending"), dict(_cand(150, 200, "后"), id="c02", status="pending")])
    client = TestClient(create_app(cfg))
    c = client.post(f"/api/recs/{R2}/cands/c01/merge", json={"key": f"{R2}/c02", "keep_gap": True}).json()
    assert c["parts"] is None and (c["start"], c["end"]) == (100, 200)


def test_join_across_files(tmp_path):
    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, rid=R1, dur=708.6, cands=[dict(_cand(650, 705, "前半"), id="c01", status="pending")])
    _rec(tmp_path, cfg, rid=R2, cands=[dict(_cand(30, 60, "后半"), id="c01", status="pending")])
    client = TestClient(create_app(cfg))
    c = client.post(f"/api/recs/{R1}/cands/c01/merge", json={"key": f"{R2}/c01", "keep_gap": True}).json()
    assert c["parts"] == [{"s": 650, "e": 705}, {"rid": R2, "s": 30, "e": 60}]


def test_danmaku_rules_skip_cut_out_part():
    """多段时弹幕规则只算留下的部分：中间被剪掉的话题刷的弹幕不算。"""
    calls = []

    class Dm:
        def window(self, s, e, top_n=1):
            calls.append((s, e))
            return {"count": 10, "reactions": {"music": 4}}

    c = {"start": 100, "end": 650, "parts": [{"s": 100, "e": 160}, {"s": 600, "e": 650}]}
    w = categories._dm_kept(Dm(), c)
    assert calls == [(100, 160), (600, 650)] and w == {"count": 20, "reactions": {"music": 8}}
    calls.clear()
    categories._dm_kept(Dm(), {"start": 1, "end": 2})  # 一段的和原来一样
    assert calls == [(1, 2)]


# ---------- 截图做封面 ----------

def _app(tmp_path, with_cover=True):
    cfg = _app_cfg(tmp_path)
    _, rec = _cover_setup(tmp_path, cfg)
    if not with_cover:
        def strip(c):
            c.pop("cover", None)
            c.pop("cover_hist", None)
        store.update(rec, "c01", strip)
        rec.p("clips", "c01", "cover.jpg").unlink()
    client = TestClient(server.create_app(cfg))
    return cfg, rec, client, f"/api/recs/{rec.id}/cands/c01/cover"


def test_shot_replaces_background_keeps_text(tmp_path):
    _, rec, client, base = _app(tmp_path)
    before = store.get(rec, "c01")
    r = client.post(f"{base}/shot?name=截图 0:01:02.png", content=_png((1920, 1080), color=(255, 0, 0)))
    assert r.status_code == 200
    d = r.json()
    assert d["warn"] == "" and d["bg"]["fit"] == "fill" and d["uploads"][0]["name"] == "截图 0:01:02.png"
    c = store.get(rec, "c01")
    assert c["cover"]["text"] == before["cover"]["text"] and c["cover"]["manual"] and d["cand"]["id"] == "c01"
    assert c["cover"].get("choices")  # 候选画面还在，能换回去
    assert [h["why"] for h in c["cover_hist"]][:2] == ["播放器截图", "之前的"]  # 封面历史记了前后两版
    assert Image.open(rec.p("clips", "c01", "cover.jpg")).convert("RGB").getpixel((30, 30))[0] > 150  # 换成红的了（字在底部，角落是背景）


def test_shot_without_cover_makes_pre_cover(tmp_path, monkeypatch):
    _, rec, client, base = _app(tmp_path, with_cover=False)
    monkeypatch.setattr(cover, "sample_frames", lambda *a, **k: pytest.fail("不该抽帧"))
    monkeypatch.setattr(cover, "pick_index", lambda *a, **k: pytest.fail("不该问看图模型"))
    d = client.post(f"{base}/shot?name=x.png", content=_png((1280, 720))).json()
    c = store.get(rec, "c01")
    assert c["cover"]["pre"] is True and c["cover"]["manual"] is True and c["cover"]["choices"] == []
    assert c["cover"]["bg"]["file"] == d["uploads"][0]["file"] and rec.p("clips", "c01", "cover.jpg").is_file()
    assert client.get(base).status_code == 200
    assert client.get(base + "/edit").json()["bg"]["file"] == c["cover"]["bg"]["file"]  # 编辑器打得开
    r = client.put(base, json={"text": "换一句封面字"})  # 没有候选画面也能改封面字
    assert r.status_code == 200 and r.json()["cover"]["text"] == "换一句封面字"


def test_shot_rejects_junk_and_busy(tmp_path):
    _, rec, client, base = _app(tmp_path)
    assert client.post(f"{base}/shot", content=b"").status_code == 400
    assert client.post(f"{base}/shot", content=b"not an image").status_code == 400
    assert "会糊" in client.post(f"{base}/shot", content=_png((300, 200))).json()["warn"]
    assert client.post(f"/api/recs/{rec.id}/cands/c99/cover/shot", content=_png()).status_code == 404


def test_frame_endpoint(tmp_path, monkeypatch):
    _, rec, client, _ = _app(tmp_path)
    rec.src.write_bytes(b"x")
    monkeypatch.setattr(media, "grab_frame", lambda cfg, src, t: (_ for _ in ()).throw(RuntimeError("读不出来")))
    assert client.get(f"/api/recs/{rec.id}/frame?t=3").status_code == 500
    seen = []
    monkeypatch.setattr(media, "grab_frame", lambda cfg, src, t: seen.append(t) or _png((64, 36)))
    r = client.get(f"/api/recs/{rec.id}/frame?t=3.5")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and seen == [3.5]
    rec.src.unlink()
    assert client.get(f"/api/recs/{rec.id}/frame?t=3").status_code == 404


def test_grab_frame_real_ffmpeg(tmp_path):
    """真跑一次 ffmpeg：截到的是那一秒的画面、原分辨率。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    src = tmp_path / "a.mp4"
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=320x180:r=25:d=1",
                    "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=25:d=1", "-filter_complex", "[0][1]concat=n=2:v=1[v]", "-map", "[v]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True)
    cfg = {"paths": {}}
    a = Image.open(io.BytesIO(media.grab_frame(cfg, src, 0.5))).convert("RGB")
    b = Image.open(io.BytesIO(media.grab_frame(cfg, src, 1.5))).convert("RGB")
    assert a.size == (320, 180) and a.getpixel((10, 10))[0] > 200 and b.getpixel((10, 10))[2] > 200
    with pytest.raises(RuntimeError):
        media.grab_frame(cfg, src, 99)
