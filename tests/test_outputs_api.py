"""审核页面的接口：出片记录（列出、删掉）、这一条的弹幕设置（改、恢复默认）、设置页的弹幕版默认值、"""

import json

from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec
from test_danmaku_render import _fake_ffmpeg

from asoul_cut import config, pipeline, render, store
from asoul_cut import setup as setupmod
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json

SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句"}, {"s": 2.2, "e": 3.0, "t": "第二句"}]


def test_outputs_and_dm_api(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved"}])
    _fake_ffmpeg(monkeypatch)
    for v in ("nosub", "danmaku", "danmaku"):
        render.render_output(rec, store.get(rec, "c01"), version=v, force=True, log=lambda s: None)
    pipeline.write_manifest(rec, store.get(rec, "c01"), log=lambda s: None)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}/cands/c01"
    d = client.get(base + "/versions").json()
    assert [(o["id"], o["label"], o["exists"]) for o in d["outputs"]] == [("o1", "无字幕版", True), ("o2", "弹幕版", True),
                                                                           ("o3", "弹幕版", True)]
    assert d["outputs"][1]["params_text"].startswith("弹幕区 45%") and d["dm"]["opts"] == {}
    assert {v["key"]: v["count"] for v in d["versions"]} == {"sub": 0, "nosub": 1, "danmaku": 2, "danmaku_nosub": 0}

    # 弹幕设置：改的几项合在一起存，和默认一样的不存；不合格的 400；null 恢复默认。
    # 时间偏移是这场直播的，不进候选；恢复默认不动它
    r = client.put(base + "/dm_opts", json={"opts": {"area": 0.3, "offset": -2}}).json()
    assert r["opts"] == {"area": 0.3} and r["effective"]["area"] == 0.3 and r["default"]["area"] == 0.45
    assert r["effective"]["offset"] == -2.0 and r["stream_offset"] == -2.0 and r["offset_src"] == "stream"
    assert r["default"]["offset"] == 4.0 and r["default"]["scroll_sec"] == 10.0
    r = client.put(base + "/dm_opts", json={"opts": {"max_onscreen": 12, "area": 0.45}}).json()
    assert r["opts"] == {"max_onscreen": 12}
    bad = client.put(base + "/dm_opts", json={"opts": {"opacity": 2}})
    assert bad.status_code == 400 and "不透明度要在 5%～100% 之间" in bad.json()["detail"]
    bad = client.put(base + "/dm_opts", json={"opts": {"offset": "很多"}})
    assert bad.status_code == 400 and "偏移" in bad.json()["detail"] and "要填数字" in bad.json()["detail"]
    # 老候选里存着的不显示、下次改别的时候顺手去掉
    assert client.put(base + "/dm_opts", json={"opts": {"sc": False}}).status_code == 400
    store.update(rec, "c01", lambda x: x["dm_opts"].update(sc=False))
    assert client.get(base + "/versions").json()["dm"]["opts"] == {"max_onscreen": 12}
    client.put(base + "/dm_opts", json={"opts": {"scroll_sec": 12}})
    assert store.get(rec, "c01")["dm_opts"] == {"max_onscreen": 12, "scroll_sec": 12.0}
    r = client.put(base + "/dm_opts", json={"opts": None}).json()
    assert r["opts"] == {} and "dm_opts" not in store.get(rec, "c01") and r["effective"]["offset"] == -2.0

    # 打开所在文件夹：选中这条的成片；latest = 最近出的那条；没有的 404；成片没了打开这条的文件夹；只许本机
    from asoul_cut.review import server

    opened = []
    monkeypatch.setattr(server, "reveal_file", opened.append)
    r = client.post(base + "/outputs/o2/open").json()
    assert r["n"] == 2 and opened[-1] == rec.p("clips", "c01", "clip_danmaku.mp4")
    assert client.post(base + "/outputs/latest/open").json()["n"] == 3 and opened[-1].name == "clip_danmaku_3.mp4"
    assert client.post(base + "/outputs/o9/open").status_code == 404
    rec.p("clips", "c01", "clip_nosub.mp4").unlink()
    assert client.post(base + "/outputs/o1/open").status_code == 200 and opened[-1] == rec.p("clips", "c01")
    lan = TestClient(create_app(cfg), client=("192.168.1.5", 50000))
    assert lan.post(base + "/outputs/o2/open").status_code == 403 and len(opened) == 3

    # 删出片记录：清单正指着的（最近的 o3）删了，清单改指 o2；没有的 404；出片中不让删
    assert load_json(rec.p("clips", "c01", "info.json"))["output"] == "o3"
    r = client.delete(base + "/outputs/o3").json()
    assert r["deleted"] == "o3" and [o["id"] for o in r["outputs"]] == ["o1", "o2"]
    assert not rec.p("clips", "c01", "clip_danmaku_3.mp4").exists() and load_json(rec.p("clips", "c01", "info.json"))["output"] == "o2"
    assert client.delete(base + "/outputs/o9").status_code == 404
    # 别的网站发来的删除请求挡掉
    assert client.delete(base + "/outputs/o2", headers={"Origin": "http://evil.example"}).status_code == 403


def test_setup_danmaku_defaults(tmp_path, monkeypatch):
    """设置页：弹幕版默认值写进 config.toml 的 [render.danmaku]（注释留着），不合格的不写。"""
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(setupmod, "ROOT", tmp_path)
    (tmp_path / "config.toml").write_text("# 我的配置\n[render]\nmax_height = 720  # 竖屏\n", encoding="utf-8")
    cfg = config.load_config()
    assert setupmod.status(cfg)["danmaku"]["opts"]["area"] == 0.45
    client = TestClient(create_app(cfg))
    opts = {"dm": True, "offset": 6, "scroll_sec": 12, "area": 0.3, "opacity": 0.7, "font_scale": 1.2, "max_onscreen": 0}
    r = client.put("/api/setup/danmaku", json={"opts": opts})
    msg = r.json()["message"]
    assert r.status_code == 200 and "弹幕区 30%" in msg and "弹幕推后 6 秒" in msg and "12 秒走完一条" in msg
    text = (tmp_path / "config.toml").read_text(encoding="utf-8")
    assert "# 竖屏" in text and "[render.danmaku]" in text
    assert cfg["render"]["danmaku"]["area"] == 0.3 and cfg["render"]["max_height"] == 720  # 审核页面拿着的 cfg 也换了
    assert config.load_config()["render"]["danmaku"]["offset"] == 6 and config.load_config()["render"]["danmaku"]["scroll_sec"] == 12
    assert client.put("/api/setup/danmaku", json={"opts": {**opts, "sc": False}}).status_code == 400  # 没有 SC 侧栏开关了
    r = client.put("/api/setup/danmaku", json={"opts": {**opts, "area": 1.5}})
    assert r.status_code == 400 and "弹幕区大小" in r.json()["detail"]

