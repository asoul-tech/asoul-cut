"""封面换成自己的背景图：整张图放缩到封面大小换掉抽出来的画面，图层照旧画在上面；
换画面、改封面字、出片、恢复自动排版、换封面样式都接着用；审核界面的接口。不调模型、不联网。"""

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_cover_edit import _setup, _sticker
from test_styles import _app_cfg

from asoul_cut import cover, store

GREEN = (0, 200, 0)


def _png(size=(1920, 1080), color=(255, 0, 0), stripe=False, mode="RGB") -> bytes:
    """一张图：stripe = 顶上 5% 是绿条（看「整张放进去」时整张都在、「铺满」时被裁掉）。"""
    im = Image.new(mode, size, color if mode == "RGB" else (*color, 0))
    if stripe:
        im.paste(GREEN, (0, 0, size[0], max(1, size[1] // 20)))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _upload(rec, data, name="我的图.png"):
    jpg, w, h = cover.normalize_bg(rec.cfg, data)
    got = {}
    c = store.update(rec, "c01", lambda c: got.update(cover.add_upload(rec, c, jpg, w, h, name)))
    return c, got


def _px(rec, xy):
    return Image.open(rec.p("clips", "c01", "cover.jpg")).convert("RGB").getpixel(xy)


def _near(a, b, tol=40):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def test_normalize_bg(tmp_path):
    cfg, rec = _setup(tmp_path)
    jpg, w, h = cover.normalize_bg(cfg, _png((8000, 4500)))
    assert (w, h) == (3840, 2160) and jpg[:2] == b"\xff\xd8"  # 太大的缩到封面两倍
    jpg, w, h = cover.normalize_bg(cfg, _png((200, 100), color=(255, 255, 255), mode="RGBA"))  # 全透明
    assert Image.open(io.BytesIO(jpg)).getpixel((50, 50)) == (0, 0, 0)  # 透明的地方垫黑
    with pytest.raises(ValueError, match="不是能用的图片"):
        cover.normalize_bg(cfg, b"not an image")
    with pytest.raises(ValueError, match="太大"):
        cover.normalize_bg(cfg, b"x" * (cover.BG_MAX_FILE + 1))


def test_upload_and_use_bg_keeps_layers(tmp_path):
    """传了只存不换；换上后封面底下是这张图、图层照旧（贴的红块还在原处）；点回画面就换回去，传过的图留着。"""
    cfg, rec = _setup(tmp_path)
    src = _sticker(tmp_path, color=(255, 0, 0, 255))
    c = store.get(rec, "c01")
    layers = cover.editor_state(rec, c)["layers"] + [{"type": "image", "src": src, "x": 100, "y": 100, "w": 200, "h": 200}]
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers))
    c, got = _upload(rec, _png(color=(0, 0, 255)))
    assert got["file"].startswith("clips/c01/cover_bg/") and got["name"] == "我的图.png" and (got["w"], got["h"]) == (1920, 1080)
    assert "bg" not in c["cover"] and len(c["cover"]["uploads"]) == 1
    c2, again = _upload(rec, _png(color=(0, 0, 255)), "同一张.png")  # 同一张只存一份
    assert again["file"] == got["file"] and len(c2["cover"]["uploads"]) == 1

    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    assert c["cover"]["bg"] == {"file": got["file"], "name": "同一张.png", "fit": "fill"} and c["cover"]["manual"]
    assert "自己传的图" in c["cover"]["why"]
    assert _near(_px(rec, (1500, 300)), (0, 0, 255)) and _near(_px(rec, (200, 200)), (255, 0, 0))  # 背景蓝、贴的红块还在
    assert len(c["cover"]["edit"]["layers"]) == len(layers)
    # 改封面字、恢复自动排版：接着用自己的图
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, text="新的/封面字"))
    assert c["cover"]["bg"]["file"] == got["file"] and _near(_px(rec, (1500, 300)), (0, 0, 255))
    c = store.update(rec, "c01", lambda c: cover.reset_edit(rec, c))
    assert "edit" not in c["cover"] and c["cover"]["bg"]["file"] == got["file"]
    assert _near(_px(rec, (1500, 100)), (0, 0, 255), 10)  # 自己的图默认不压暗
    # 点回第 2 张画面
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=1))
    assert "bg" not in c["cover"] and c["cover"]["pick"] == 1 and len(c["cover"]["uploads"]) == 1
    assert not _near(_px(rec, (1500, 300)), (0, 0, 255))


def test_fit_modes(tmp_path):
    """比例不一样：铺满裁掉上下（顶上的绿条没了），整张放进去整张都在（两边模糊垫底）。"""
    cfg, rec = _setup(tmp_path)
    c, got = _upload(rec, _png((1000, 1000), stripe=True))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    assert not _near(_px(rec, (960, 5)), GREEN)
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"], fit="contain"))
    assert c["cover"]["bg"]["fit"] == "contain" and _near(_px(rec, (960, 5)), GREEN)
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, text="字"))  # 没给 fit：沿用
    assert c["cover"]["bg"]["fit"] == "contain"


def test_shade_follows_global_when_switching_to_own_bg(tmp_path):
    """编辑过的封面从画面换成自己的图：没特意选过压暗的接着跟全局（全局 auto 时自己的图不压）；特意选过的不动。"""
    cfg, rec = _setup(tmp_path)
    cfg["cover"]["shade"] = "auto"
    c = store.get(rec, "c01")
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, cover.editor_state(rec, c)["layers"]))
    c, got = _upload(rec, _png())
    assert c["cover"]["edit"]["shade"] == ""
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    assert c["cover"]["edit"]["shade"] == "" and _near(_px(rec, (100, 1050)), (255, 0, 0))  # 自己的图底下没压黑
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, c["cover"]["edit"]["layers"], shade="top", pick=0, bg=""))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    assert c["cover"]["edit"]["shade"] == "top"


def test_legacy_edit_default_shade_follows_global(tmp_path):
    """11-16 之前存的 cover.edit（没有 sv）：压暗等于当时默认的（横屏大字 = 下面压暗）认成跟全局，换成自己的图时按换之前的画面认；
    不是默认的（上面压暗）当成特意选的。"""
    cfg, rec = _setup(tmp_path)
    c = store.get(rec, "c01")
    layers = cover.editor_state(rec, c)["layers"]
    legacy = {"layers": layers, "shade": "bottom", "layout": "", "at": 1}
    assert cover.norm_edit(legacy, False, False)["shade"] == ""
    assert cover.norm_edit({**legacy, "shade": "top"}, False, False)["shade"] == "top"
    assert cover.norm_edit({**legacy, "shade": "none"}, True, False)["shade"] == ""  # 竖屏原来就不压
    assert cover.norm_edit({**legacy, "sv": 2}, False, False)["shade"] == "bottom"  # 新存的不猜
    c = store.update(rec, "c01", lambda c: c["cover"].update(edit=legacy))
    c, got = _upload(rec, _png())
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    assert c["cover"]["edit"]["shade"] == "" and c["cover"]["edit"]["sv"] == 2


def test_global_shade_setting(tmp_path):
    """全局 [cover] shade：默认不压暗（画面底下颜色不变）；改成下面压暗，没编辑过的封面重画时底下压黑；编辑器里单独选的不跟全局。"""
    cfg, rec = _setup(tmp_path)
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=0))
    base = _px(rec, (30, 1060))
    assert _near(base, (20, 90, 140), 25)
    cfg["cover"]["shade"] = "bottom"
    store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=0))
    assert sum(_px(rec, (30, 1060))) < sum(base) - 100
    c = store.get(rec, "c01")
    st = cover.editor_state(rec, c)
    assert st["shade"] == "" and st["shade_global"] == "下面压暗"
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, st["layers"], shade="none", pick=0))
    assert _near(_px(rec, (30, 1060)), base, 25)
    cfg["cover"]["shade"] = "nonsense"
    assert cover.global_shade(cfg) == "none"


def test_make_cover_keeps_bg_without_vlm(tmp_path, monkeypatch):
    """出片（范围变了、重新渲染）：自己的图接着用；候选画面照样重抽，但不问看图模型。"""
    cfg, rec = _setup(tmp_path)
    c, got = _upload(rec, _png(color=(0, 0, 255)))
    store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    monkeypatch.setattr(cover, "pick_index", lambda *a: pytest.fail("用自己的图时不该问看图模型"))
    c = store.update(rec, "c01", lambda c: (c.update(end=c["end"] - 1), cover.make_cover(rec, c, force=True, resample=True)))
    cv = c["cover"]
    assert cv["bg"]["file"] == got["file"] and cv["manual"] and len(cv["uploads"]) == 1 and cv["range"] == cover.range_key(c)
    assert _near(_px(rec, (1500, 300)), (0, 0, 255))
    # 图文件被人删了：退回候选画面，不报错
    rec.p(got["file"]).unlink()
    c = store.update(rec, "c01", lambda c: cover.make_cover(rec, c, force=True))
    assert "bg" not in c["cover"]


def test_portrait_frames_with_own_bg(tmp_path):
    """竖屏素材换成自己的图：按横屏排（大字在下面居中，不留右边给人），不做模糊 + 人放右边。"""
    cfg, rec = _setup(tmp_path, portrait=True)
    c, got = _upload(rec, _png(color=(0, 0, 255)))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=got["file"]))
    st = cover.editor_state(rec, c)
    assert not st["portrait"] and st["shade"] == "" and st["bg"]["file"] == got["file"]
    assert st["layers"][0]["align"] == "center"
    assert _near(_px(rec, (1700, 300)), (0, 0, 255), 10)
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, "quote"))  # 换样式也接着用
    assert c["cover"]["bg"]["file"] == got["file"]


def test_save_edit_with_bg_and_drop(tmp_path):
    """编辑器保存时带 bg：换上自己的图；bg="" 换回第 pick 张画面。正在用的不让删，别的删掉连文件一起删；最多留 BG_KEEP 张。"""
    cfg, rec = _setup(tmp_path)
    c, a = _upload(rec, _png(color=(0, 0, 255)), "a.png")
    c, b = _upload(rec, _png(color=(0, 255, 255)), "b.png")
    layers = cover.editor_state(rec, c)["layers"]
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers, shade="none", pick=0, bg=b["file"], fit="contain"))
    assert c["cover"]["bg"] == {"file": b["file"], "name": "b.png", "fit": "contain"} and "自己传的图" in c["cover"]["why"]
    with pytest.raises(ValueError, match="正在用"):
        store.update(rec, "c01", lambda c: cover.drop_upload(rec, c, b["file"]))
    c = store.update(rec, "c01", lambda c: cover.drop_upload(rec, c, a["file"]))
    assert [u["file"] for u in c["cover"]["uploads"]] == [b["file"]] and not rec.p(a["file"]).exists()
    with pytest.raises(ValueError, match="不在"):
        store.update(rec, "c01", lambda c: cover.repick(rec, c, bg="clips/c01/cover_bg/nope.jpg"))
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers, pick=2, bg=""))
    assert "bg" not in c["cover"] and c["cover"]["pick"] == 2
    for i in range(cover.BG_KEEP + 2):
        c, _ = _upload(rec, _png((64, 36), color=(i * 10, 0, 0)))
    assert len(c["cover"]["uploads"]) == cover.BG_KEEP and len(list(rec.p("clips", "c01", "cover_bg").glob("*.jpg"))) == cover.BG_KEEP


def test_bg_api(tmp_path):
    from asoul_cut.review import server

    cfg = _app_cfg(tmp_path)
    _setup(tmp_path, cfg)
    client = TestClient(server.create_app(cfg))
    rid = next((tmp_path / "work").iterdir()).name
    base = f"/api/recs/{rid}/cands/c01/cover"
    assert client.post(base + "/bg?name=x.png", content=b"").status_code == 400
    assert client.post(base + "/bg?name=x.png", content=b"junk").status_code == 400
    r = client.post(base + "/bg?name=小图.png", content=_png((300, 300))).json()
    up = r["upload"]
    assert up["url"] == f"/files/{rid}/{up['file']}" and "会糊" in r["warn"] and len(r["uploads"]) == 1
    assert client.get(up["url"]).status_code == 200
    assert client.get(base + f"/bg?pick=0&shade=none&bg={up['file']}&fit=contain").headers["content-type"] == "image/jpeg"
    assert client.get(base + "/bg?pick=0&shade=none&bg=clips/c01/cover_bg/nope.jpg").status_code == 400
    d = client.put(base, json={"bg": up["file"]}).json()
    assert d["bg"]["file"] == up["file"] and d["uploads"][0]["url"] == up["url"] and d["cover"]["bg"]["fit"] == "fill"
    st = client.get(base + "/edit").json()
    assert st["bg"]["file"] == up["file"] and st["uploads"][0]["url"] == up["url"] and st["fits"] == cover.FITS
    r = client.put(base + "/edit", json={"layers": st["layers"], "shade": "none", "pick": 1, "bg": "", "fit": "fill"}).json()
    assert "bg" not in r["cover"] and r["cover"]["pick"] == 1
    assert client.get(base).json()["uploads"][0]["file"] == up["file"]
    assert client.delete(base + f"/bg?file={up['file']}").json()["uploads"] == []
    assert client.delete(base + f"/bg?file={up['file']}").status_code == 400
