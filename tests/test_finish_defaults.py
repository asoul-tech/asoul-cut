"""出片默认：字幕 / 弹幕 / SC 三个开关的全局默认在 [render.finish]（设置页「出片默认」），每条候选可以单独选
（finish_opts，没写的项跟全局）；页面、接口、命令行不给版本 / SC 时都按「这条单独选的 > 全局」。不联网、不跑 ffmpeg。"""

import pytest
from fastapi.testclient import TestClient
from test_danmaku_render import _sc_el, _setup
from test_cut import R2
from test_setup import root  # noqa: F401（夹具）

from asoul_cut import pipeline, render, store
from asoul_cut import setup as setupmod
from asoul_cut.config import load_config
from asoul_cut.review import server
from asoul_cut.review.server import create_app


def test_defaults_and_choice(tmp_path):
    """全局默认：压字幕、不加弹幕、不贴 SC（写错的项按默认）；单独选的 > 全局，没写的项跟全局。"""
    cfg, rec = _setup(tmp_path, [_sc_el(1.0, "观众", 30, "SC")], [{"id": "c01", "start": 0.0, "end": 8.0, "status": "approved"}])
    assert render.finish_defaults(cfg) == {"subs": True, "danmaku": False, "sc": False}
    cfg["render"]["finish"] = {"subs": False, "danmaku": "yes", "sc": True}
    assert render.finish_defaults(cfg) == {"subs": False, "danmaku": False, "sc": True}
    c = {"finish_opts": {"subs": True, "danmaku": True}}
    assert render.finish_choice(cfg, c) == {"subs": True, "danmaku": True, "sc": True}
    assert render.finish_choice(cfg, {}) == {"subs": False, "danmaku": False, "sc": True}
    for bad, err in (({"x": True}, "不认识"), ({"sc": 1}, "true / false / null")):
        with pytest.raises(ValueError, match=err):
            render.clean_finish_opts(bad)


def test_patch_and_finish_follow_choice(tmp_path, monkeypatch):
    """接口：PATCH finish_opts 存进候选（null = 回到跟全局、全空就去掉）；/finish 不给 version / sc 时按这条单独选的 > 全局排进队列，
    给了就照给的；/api/streams 带全局默认。"""
    cfg, rec = _setup(tmp_path, [_sc_el(1.0, "观众", 30, "SC")], [{"id": "c01", "start": 0.0, "end": 8.0, "status": "approved"}])
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}/cands/c01"
    c = client.patch(base, json={"finish_opts": {"sc": True, "danmaku": True}}).json()
    assert c["finish_opts"] == {"sc": True, "danmaku": True}
    c = client.patch(base, json={"finish_opts": {"danmaku": None}}).json()
    assert c["finish_opts"] == {"sc": True}
    assert client.patch(base, json={"finish_opts": {"nope": True}}).status_code == 400
    assert client.patch(base, json={"finish_opts": {"sc": "on"}}).status_code == 400
    seen = []
    monkeypatch.setattr(server.Jobs, "submit", lambda self, key, fn, redo=None, what="", **kw: seen.append(redo) or {"queued": True})
    assert client.post(base + "/finish").status_code == 200
    assert (seen[-1]["version"], seen[-1]["sc"]) == ("sub", True)  # 这条单独选了贴 SC
    client.patch(base, json={"finish_opts": {"sc": None}})
    assert "finish_opts" not in store.get(rec, "c01")
    cfg["render"]["finish"] = {"subs": False, "danmaku": True, "sc": False}  # 设置页改了全局
    assert client.post(base + "/finish").status_code == 200
    assert (seen[-1]["version"], seen[-1]["sc"]) == ("danmaku_nosub", False)
    assert client.post(base + "/finish?version=sub&sc=1").status_code == 200
    assert (seen[-1]["version"], seen[-1]["sc"]) == ("sub", True)
    s = client.get(f"/api/streams/{R2}").json()
    assert s["finish_defaults"] == {"subs": False, "danmaku": True, "sc": False}


def test_finish_clip_without_args_uses_choice(tmp_path, monkeypatch):
    """不经过页面的出片（命令行 finish 不写 --version / --sc）：版本和贴不贴 SC 按这条单独选的 > 全局。"""
    cfg, rec = _setup(tmp_path, [_sc_el(1.0, "观众", 30, "SC")], [{"id": "c01", "start": 0.0, "end": 8.0, "status": "approved",
                                                                   "titles": {"titles": ["标题"], "cover_text": "字"}}])
    got = {}

    def fake_render(rec, c, force=False, log=print, version=None, sc_on=None):
        got.update(version=version, sc_on=sc_on)
        raise RuntimeError("停在这")
    monkeypatch.setattr(render, "render_output", fake_render)
    monkeypatch.setattr(pipeline.title, "generate", lambda rec, c, **kw: c.get("titles") or {})
    store.update(rec, "c01", lambda c: c.update(finish_opts={"danmaku": True}))
    with pytest.raises(RuntimeError, match="停在这"):
        pipeline.finish_clip(rec, "c01", log=lambda *a, **k: None)
    assert got == {"version": "danmaku", "sc_on": False}
    with pytest.raises(RuntimeError, match="停在这"):
        pipeline.finish_clip(rec, "c01", log=lambda *a, **k: None, version="nosub", sc_on=True)
    assert got == {"version": "nosub", "sc_on": True}


def test_setup_save_finish(root):  # noqa: F811
    """设置页「出片默认」：只写给了的项进 [render.finish] / [cover] shade，原来的注释留着；写错的压暗不让存。"""
    cfg = load_config()
    st = setupmod.finish_status(cfg)
    assert (st["subs"], st["danmaku"], st["sc"], st["shade"]) == (True, False, False, "none")
    assert [x["value"] for x in st["shades"]] == ["none", "bottom", "top", "auto"]
    msg = setupmod.save_finish(cfg, sc=True, shade="bottom")
    assert "贴 SC" in msg and "下面压暗" in msg
    assert cfg["render"]["finish"] == {"subs": True, "danmaku": False, "sc": True} and cfg["cover"]["shade"] == "bottom"
    text = (root / "config.toml").read_text(encoding="utf-8")
    assert "# 短边上限" in text and "[render.finish]" in text and "subs" not in text
    with pytest.raises(RuntimeError, match="压暗"):
        setupmod.save_finish(cfg, shade="dark")
    assert setupmod.save_finish(cfg) == "没有要改的"
    assert setupmod.status(cfg)["finish"]["sc"] is True
