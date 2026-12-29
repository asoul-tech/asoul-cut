"""预览挪出跟随任务：审核界面打开一场时后台按条补、页面轮询；新建片段（人工添加）接口。
收尾时 31 条预览做了 7 分钟，挡住排队的下一场；审核页面也没有手动加片段的按钮。"""

import time

from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import render, store
from asoul_cut.review import server
from asoul_cut.review.server import create_app


def _cands():
    return [{"id": "c01", "start": 10.0, "end": 40.0, "title": "一", "status": "pending"},
            {"id": "c02", "start": 50.0, "end": 80.0, "title": "落选的", "status": "pending", "dropped": True},
            {"id": "c03", "start": 90.0, "end": 120.0, "title": "三", "status": "approved"}]


def _wait(fn, sec=5.0):
    end = time.time() + sec
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_background_previews(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "AUTO_PREVIEW", True)
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=600.0, cands=_cands())
    rec.src.write_bytes(b"flv")
    made, fail = [], {"c03"}

    def fake(r, c, force=False):  # 不跑 ffmpeg：写个空文件当预览
        if c["id"] in fail:
            raise RuntimeError("这条截不出来")
        made.append(c["id"])
        f = r.p("previews", f"{c['id']}.mp4")
        f.write_bytes(b"x")
        return {"file": f"previews/{c['id']}.mp4", "offset": c["start"] - 5, "duration": c["end"] - c["start"] + 10}

    monkeypatch.setattr(render, "render_preview", fake)
    client = TestClient(create_app(cfg))
    client.post("/api/player", json={"prefer": "preview"})  # 选了看预览才整场补（默认直接播原片、不整场补，见 test_live_follow）
    client.get(f"/api/streams/{R2}")  # 打开这场：没预览的排进后台
    assert _wait(lambda: store.get(rec, "c01").get("preview"))
    st = client.get(f"/api/recs/{R2}/previews").json()
    assert _wait(lambda: client.get(f"/api/recs/{R2}/previews").json()["state"] == "done")
    st = client.get(f"/api/recs/{R2}/previews").json()
    # 落选的不做；出错的那条不挡别的，也不跟着轮询一遍遍重试（同样的起止），页面上说为什么
    assert made == ["c01"] and st["missing"] == [] and "截不出来" in st["failed"]["c03"]
    fail.clear()
    store.update(rec, "c03", lambda c: c.update(end=121.0))  # 改了起止就再试
    client.get(f"/api/recs/{R2}/previews")
    assert _wait(lambda: store.get(rec, "c03").get("preview")) and made == ["c01", "c03"]
    assert render.preview_ok(rec, store.get(rec, "c01")) and render.preview_ok(rec, store.get(rec, "c03"))
    assert client.get(f"/api/recs/{R2}/cands/c01").json()["preview"]["file"] == "previews/c01.mp4"
    assert client.get(f"/api/recs/{R2}/cands/c99").status_code == 404
    # 改了起止超出原来那段：预览不能用了，要重截
    store.update(rec, "c01", lambda c: c.update(end=60.0))
    assert not render.preview_ok(rec, store.get(rec, "c01"))
    # 运行状态里看得到这个任务，名字好认
    rt = client.get("/api/runtime").json()
    assert "预览" in str(rt) and "补预览" in str(rt)


def test_previews_missing_source(tmp_path, monkeypatch):
    """录播文件挪走了 / 别人发来的工作目录：不跑 ffmpeg，直接说找不到录播文件；文件没了的旧预览当没有。"""
    monkeypatch.setattr(server, "AUTO_PREVIEW", True)
    cfg = _cfg(tmp_path)
    cands = _cands()
    cands[0]["preview"] = {"file": "previews/c01.mp4", "offset": 5.0, "duration": 40.0}  # 记着有，文件不在
    rec = _rec(tmp_path, cfg, dur=600.0, cands=cands)
    monkeypatch.setattr(render, "render_preview", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该跑")))
    client = TestClient(create_app(cfg))
    d = client.get(f"/api/streams/{R2}").json()
    assert next(c for c in d["candidates"] if c["id"] == "c01")["preview"] is None
    assert client.get(f"/api/recs/{R2}/cands/c01").json()["preview"] is None
    assert _wait(lambda: client.get(f"/api/recs/{R2}/previews").json()["failed"].get("c01", "").startswith("找不到录播文件"))
    assert set(client.get(f"/api/recs/{R2}/previews").json()["failed"]) == {"c01", "c03"}


def test_new_candidate_api(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=600.0, cands=_cands())
    client = TestClient(create_app(cfg))
    c = client.post(f"/api/recs/{R2}/cands", json={"start": 128.4, "end": 330.0, "title": "  心跳同频舞台  "}).json()
    assert c["id"] == "c04" and (c["start"], c["end"]) == (128.4, 330.0) and c["title"] == "心跳同频舞台"
    assert c["source"] == "manual" and c["status"] == "pending" and c["category"] == ""
    assert [x["id"] for x in store.load(rec)["candidates"]] == ["c01", "c02", "c03", "c04"]  # 按时间排
    # 超出录播结尾的截到结尾；结束不晚于开始的不收；描述空着写「手动添加」
    c = client.post(f"/api/recs/{R2}/cands", json={"start": 590.0, "end": 700.0, "title": ""}).json()
    assert (c["end"], c["title"]) == (600.0, "手动添加")
    assert client.post(f"/api/recs/{R2}/cands", json={"start": 100.0, "end": 100.5}).status_code == 400


def test_follow_finalize_skips_previews():
    """跟随直播收尾不再渲染预览（挡住排队的下一场、整份写回会冲掉审核页面这几分钟里改的）。"""
    import inspect

    from asoul_cut import follow

    src = inspect.getsource(follow._follow)
    assert "render_preview" not in src and "预览在审核页面后台生成" in src
