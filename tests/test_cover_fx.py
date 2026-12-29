"""封面编辑器第二轮：背景当成一层（放大缩小、挪、转、翻，cover.edit.bgt）、背景滤镜（bgfx）、
特效图层（集中线、速度线、放射光、暗角）、文字旋转、收藏的字体。没用这些的封面和原来一模一样。不调模型、不联网。"""

import io
import json
import shutil
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from test_cover_bg import _png, _upload
from test_cover_edit import _setup
from test_styles import _app_cfg
from test_title import _cfg, _rec

from asoul_cut import cover, coverfx, fonts, store

W, H = 1920, 1080
RED, BLUE = (220, 30, 30), (30, 30, 220)
WIN = Path("C:/Windows/Fonts")


@pytest.fixture(autouse=True)
def _restore_sample(monkeypatch):
    monkeypatch.setattr(cover, "sample_frames", cover.sample_frames)


def _halves(size=(640, 360)) -> Image.Image:
    """左半红、右半蓝的图（看挪、转、翻、放大裁到哪）。"""
    im = Image.new("RGB", size, RED)
    im.paste(BLUE, (size[0] // 2, 0, size[0], size[1]))
    return im


def _near(a, b, tol=30):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _diff(a: Image.Image, b: Image.Image) -> float:
    return float(np.abs(np.asarray(a.convert("RGB"), dtype=np.int16) - np.asarray(b.convert("RGB"), dtype=np.int16)).mean())


def _text(rot=None, **kw):
    L = {"type": "text", "role": "", "lines": ["旋转的字"], "x": W / 2, "y": 400, "size": 120, "lh": 1.18, "align": "center",
         "fills": ["#FFFFFF"], "stroke": "#000000", "sw": 6, "shadow": None, **kw}
    if rot is not None:
        L["rot"] = rot
    return L


# ---------- 文字旋转 ----------

def test_text_rotation(tmp_path):
    cfg = _cfg(tmp_path)
    plain = Image.new("RGB", (W, H), (40, 90, 140))

    def ink(L):
        c = plain.copy()
        cover.draw_layers(cfg, c, [L])
        return ImageChops.difference(c, plain).getbbox()

    a, b = plain.copy(), plain.copy()
    cover.draw_layers(cfg, a, [_text()])
    cover.draw_layers(cfg, b, [_text(rot=0)])
    assert ImageChops.difference(a, b).getbbox() is None  # 不转的和原来逐像素一样
    flat, r90, r180 = ink(_text()), ink(_text(rot=90)), ink(_text(rot=180))
    assert flat[2] - flat[0] > flat[3] - flat[1]  # 横着的字宽大于高
    assert r90[3] - r90[1] > r90[2] - r90[0]  # 转 90 度竖过来了
    mid = lambda bb: ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2)  # noqa: E731
    x0, y0, w, h = cover.text_box(cfg, _text())
    for bb in (r90, r180):  # 绕字的外框中心转：转完中心还在那（描边、字形左右不对称差几个像素）
        assert abs(mid(bb)[0] - (x0 + w / 2)) < 12 and abs(mid(bb)[1] - (y0 + h / 2)) < 12


def test_clean_layers_rot_and_fx(tmp_path):
    cfg = _cfg(tmp_path)
    out = cover.clean_layers(cfg, [_text(), _text(rot=0), _text(rot=30), _text(rot=360), _text(rot=-45.04)])
    assert ["rot" in L for L in out] == [False, False, True, False, True] and out[2]["rot"] == 30 and out[4]["rot"] == -45.0
    fx = cover.clean_layers(cfg, [{"type": "fx", "kind": "focus", "role": "main", "hidden": True}])[0]
    assert fx == {**coverfx.fx_defaults("focus"), "role": "", "hidden": True}  # 缺的参数用默认值；特效不能当封面字
    for bad, why in (({"type": "fx", "kind": "rainbow"}, "不认识"), ({"type": "fx", "kind": "focus", "color": "red"}, "#RRGGBB"),
                     ({"type": "fx", "kind": "speed", "n": 9999}, "密度"), ({"type": "fx", "kind": "rays", "opacity": 2}, "不透明度"),
                     ({**_text(), "rot": "x"}, "旋转"), ({"type": "blob"}, "文字、图片和特效")):
        with pytest.raises(ValueError, match=why):
            cover.clean_layers(cfg, [bad])


# ---------- 背景当成一层 ----------

@pytest.mark.parametrize("case", ["fill", "contain", "portrait"])
def test_default_bgt_matches_old_layout(tmp_path, case):
    """调背景时编辑器从 default_bgt 开始：按它放出来的和原来的三种排法（铺满 / 整张放进去 / 竖屏人放右边）看着一样。"""
    cfg = _cfg(tmp_path)
    size = (360, 640) if case == "portrait" else (800, 600) if case == "contain" else (1280, 720)
    im = Image.linear_gradient("L").resize(size).convert("RGB")
    im.paste(RED, (0, 0, size[0] // 3, size[1] // 3))
    fit = "contain" if case == "contain" else ("fill" if case == "fill" else None)
    old = cover.background(cfg, im, "none", fit)
    t = coverfx.default_bgt(W, H, *size, fit, case == "portrait")
    new = cover.background(cfg, im, "none", fit, bgt=t)
    assert _diff(old, new) < 2.0


def test_bgt_zoom_move_rotate_flip(tmp_path):
    cfg = _cfg(tmp_path)
    im = _halves()
    px = lambda t, xy: cover.background(cfg, im, "none", "fill", bgt=t).getpixel(xy)  # noqa: E731
    base = {"k": 1.0, "cx": W / 2, "cy": H / 2, "rot": 0, "flip": False}
    assert _near(px(base, (100, 540)), RED) and _near(px(base, (1820, 540)), BLUE)
    assert _near(px({**base, "rot": 180}, (100, 540)), BLUE) and _near(px({**base, "flip": True}, (100, 540)), BLUE)
    assert _near(px({**base, "rot": 90}, (960, 100)), RED)  # 顺时针转 90 度：原来左边（红）转到上面
    # 往右挪半个画面：右半边是图的左半（红），左半边露出模糊垫底（红蓝糊在一起）
    moved = cover.background(cfg, im, "none", "fill", bgt={**base, "cx": W})
    assert _near(moved.getpixel((1440, 540)), RED) and not _near(moved.getpixel((100, 540)), RED, 5)
    # 放大 4 倍、对准左边红的那半：整张都是红的（四周裁掉了）
    z = cover.background(cfg, im, "none", "fill", bgt={**base, "k": 4, "cx": W / 2 + W, "cy": H / 2})
    assert all(_near(z.getpixel(xy), RED) for xy in ((10, 10), (1900, 1070), (960, 540)))
    # 缩小一半：四周是模糊垫底、中间是图
    s = cover.background(cfg, im, "none", "fill", bgt={**base, "k": 0.5})
    assert _near(s.getpixel((700, 540)), RED) and _near(s.getpixel((1220, 540)), BLUE)
    assert _diff(s, cover.background(cfg, im, "none", "fill")) > 5


def test_clean_bgt():
    assert coverfx.clean_bgt(None, W, H) is None and coverfx.clean_bgt({}, W, H) is None
    t = coverfx.clean_bgt({"k": 2, "cx": 100, "cy": 200, "rot": 15, "flip": 1}, W, H)
    assert t == {"k": 2.0, "cx": 100.0, "cy": 200.0, "rot": 15.0, "flip": True}
    for bad in ({"k": 50}, {"k": 0}, {"cx": "x"}, {"cx": 1e9}, "abc"):
        with pytest.raises(ValueError):
            coverfx.clean_bgt(bad, W, H)


# ---------- 背景滤镜 ----------

def test_bgfx_matrix_and_presets():
    assert coverfx.fx_matrix(None) is None and coverfx.fx_matrix({"blur": 3}) is None
    im = Image.new("RGB", (4, 4), (200, 120, 40))
    assert coverfx.apply_bgfx(im, None) is im
    g = coverfx.apply_bgfx(im, {"s": 0}).getpixel((0, 0))
    assert g[0] == g[1] == g[2]  # 饱和度 0 = 黑白
    assert coverfx.apply_bgfx(im, {"b": 1.2}).getpixel((0, 0)) == (240, 144, 48)
    c = coverfx.apply_bgfx(Image.new("RGB", (2, 2), (128, 128, 128)), {"c": 1.5}).getpixel((0, 0))
    assert all(abs(v - 128) <= 1 for v in c)  # 对比度绕中间灰
    w = coverfx.apply_bgfx(Image.new("RGB", (2, 2), (100, 100, 100)), {"t": 1}).getpixel((0, 0))
    assert w[0] > 100 > w[2]  # 暖：红多蓝少
    assert coverfx.clean_bgfx({"b": 1.0, "s": 1, "blur": 0}) is None  # 都是默认 = 不加滤镜
    assert coverfx.clean_bgfx({"b": 1.2, "s": 1}) == {"b": 1.2}
    for bad in ({"b": 9}, {"blur": -1}, {"s": "x"}, [1]):
        with pytest.raises(ValueError):
            coverfx.clean_bgfx(bad)
    for k, p in coverfx.BG_PRESETS.items():  # 一点就换的几种都是合法的
        got = coverfx.clean_bgfx({x: v for x, v in p.items() if x in coverfx.BGFX_KEYS})
        assert (got is None) == (k == "none")


def test_bgfx_only_background_and_order(tmp_path):
    """滤镜只改背景：上面的字、贴的图不变；先滤镜再压暗。"""
    cfg = _cfg(tmp_path)
    im = Image.new("RGB", (640, 360), (60, 160, 90))
    a = cover.background(cfg, im, "bottom", "fill", bgfx={"s": 0})
    top = a.getpixel((960, 100))
    assert top[0] == top[1] == top[2]
    assert a.getpixel((960, 1070))[1] < top[1]  # 下面照样压暗
    canvas = cover.background(cfg, im, "none", "fill", bgfx={"s": 0})
    cover.draw_layers(cfg, canvas, [_text(fills=["#FF0000"], sw=0, size=200, y=300)])
    assert any(_near(canvas.getpixel((x, 400)), (255, 0, 0), 10) for x in range(700, 1300, 5))  # 字还是红的


def test_top_layer_matches_background(tmp_path):
    """编辑器自己画画面 + 盖上 top_layer（压暗 + 叠加图）= background 画出来的。"""
    cfg = _cfg(tmp_path)
    ov = tmp_path / "ov.png"
    Image.new("RGBA", (200, 100), (255, 255, 0, 160)).save(ov)
    cfg["cover"]["overlays"] = [{"file": str(ov), "x": 0.2, "y": 0.2, "w": 0.3, "opacity": 0.8}]
    im = Image.linear_gradient("L").resize((640, 360)).convert("RGB")
    for shade in ("bottom", "top", "none"):
        want = cover.background(cfg, im, shade, "fill")
        got = Image.alpha_composite(cover.base_layer(cfg, im, "fill").convert("RGBA"), cover.top_layer(cfg, shade)).convert("RGB")
        assert _diff(want, got) < 0.6, shade


# ---------- 特效图层 ----------

@pytest.mark.parametrize("kind", list(coverfx.FX_KINDS))
def test_fx_render(kind):
    L = coverfx.clean_fx(coverfx.fx_defaults(kind), 1)
    im = coverfx.fx_image(W, H, L)
    a = np.asarray(im.getchannel("A"))
    assert im.size == (W, H) and im.mode == "RGBA" and a.max() > 0
    assert coverfx.fx_image(W, H, dict(L)).tobytes() == im.tobytes()  # 同样的参数画得一样
    if coverfx.FX_KINDS[kind]["seed"]:
        assert coverfx.fx_image(W, H, {**L, "seed": 7}).tobytes() != im.tobytes()
    if kind in ("focus", "rays", "vignette"):
        assert a[H // 2, W // 2] == 0  # 中间是空的
    if kind == "vignette":
        assert a[2, 2] > 100
    assert np.asarray(coverfx.fx_image(W, H, {**L, "opacity": 0}).getchannel("A")).max() == 0
    png = coverfx.fx_png(W, H, {"kind": kind})
    assert Image.open(io.BytesIO(png)).size == (W, H)


def test_fx_center_moves(tmp_path):
    L = coverfx.clean_fx({"kind": "focus", "cx": 0.25, "cy": 0.3}, 1)
    a = np.asarray(coverfx.fx_image(W, H, L).getchannel("A"))
    assert a[int(H * 0.3), int(W * 0.25)] == 0 and a[:, W - 200:].mean() > 5 and a[int(H * 0.3) - 40:int(H * 0.3) + 40, int(W * 0.25) - 40:int(W * 0.25) + 40].max() == 0


# ---------- 存、出片、换画面 ----------

def test_save_edit_with_bg_and_fx(tmp_path):
    cfg, rec = _setup(tmp_path)
    c = store.get(rec, "c01")
    st = cover.editor_state(rec, c)
    assert st["bgv"] == 2 and st["bgt"] is None and st["bgfx"] is None and set(st["catalog"]["fx"]) == set(coverfx.FX_KINDS)
    before = Image.open(rec.p("clips", "c01", "cover.jpg")).convert("RGB")
    layers = [{"type": "fx", "kind": "focus"}] + st["layers"] + [{**_text(rot=-12), "role": ""}]
    bgt = {"k": 1.5, "cx": 900, "cy": 500, "rot": 3, "flip": True}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers, bgt=bgt, bgfx={"s": 1.4, "b": 1.0}))
    e = c["cover"]["edit"]
    assert e["bgt"] == {**bgt, "k": 1.5, "cx": 900.0, "cy": 500.0, "rot": 3.0} and e["bgfx"] == {"s": 1.4}
    assert e["layers"][0]["kind"] == "focus" and e["layers"][-1]["rot"] == -12
    assert cover.editor_state(rec, c)["bgt"]["k"] == 1.5
    after = Image.open(rec.p("clips", "c01", "cover.jpg")).convert("RGB")
    assert _diff(before, after) > 3
    # 换画面（审核页面点第 2 张）：调过的大小位置、滤镜、特效都留着
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=1))
    assert c["cover"]["edit"]["bgt"]["k"] == 1.5 and c["cover"]["edit"]["bgfx"] == {"s": 1.4}
    # 出片（重画封面）照着画
    c = store.update(rec, "c01", lambda c: cover.make_cover(rec, c, force=True) and None)
    assert store.get(rec, "c01")["cover"]["edit"]["bgt"]["k"] == 1.5
    # 不调了：存的时候不给（null）就没有
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers))
    assert "bgt" not in c["cover"]["edit"] and "bgfx" not in c["cover"]["edit"]
    # 恢复自动排版：都不要了
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers, bgt=bgt))
    c = store.update(rec, "c01", lambda c: cover.reset_edit(rec, c))
    assert "edit" not in c["cover"]


def test_repick_fit_or_other_image_drops_bgt(tmp_path):
    """审核页面点了铺法、换成别的自己的图：编辑器里调过的背景大小位置不要了（比例可能不一样）；画面换画面留着。"""
    cfg, rec = _setup(tmp_path)
    _, a = _upload(rec, _png((1600, 1200), color=(0, 0, 255)), "a.png")
    _, b = _upload(rec, _png((1200, 1600), color=(0, 255, 0)), "b.png")
    st = cover.editor_state(rec, store.get(rec, "c01"))
    bgt = {"k": 2, "cx": 900, "cy": 500, "rot": 0, "flip": False}
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, st["layers"], bg=a["file"], bgt=bgt))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, text="新的封面字"))
    assert c["cover"]["edit"]["bgt"]["k"] == 2  # 只改封面字：留着
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, fit="contain"))
    assert "bgt" not in c["cover"]["edit"] and c["cover"]["bg"]["fit"] == "contain"
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, st["layers"], bg=a["file"], bgt=bgt))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=b["file"]))
    assert "bgt" not in c["cover"]["edit"]
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, st["layers"], pick=0, bg="", bgt=bgt))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=2))
    assert c["cover"]["edit"]["bgt"]["k"] == 2  # 画面换画面：留着
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, bg=a["file"]))
    assert "bgt" not in c["cover"]["edit"]  # 从画面换成自己的图：不要了


def test_hist_restore_keeps_bg_and_fx(tmp_path):
    cfg, rec = _setup(tmp_path)
    st = cover.editor_state(rec, store.get(rec, "c01"))
    layers = [{"type": "fx", "kind": "vignette"}] + st["layers"]
    c = store.update(rec, "c01", lambda c: cover.changing(rec, c, "编辑器", lambda: cover.save_edit(
        rec, c, layers, bgt={"k": 3, "cx": 960, "cy": 540}, bgfx={"sep": 0.5})))
    vid = c["cover_hist"][0]["id"]
    want = rec.p("clips", "c01", "cover.jpg").read_bytes()
    store.update(rec, "c01", lambda c: cover.changing(rec, c, "恢复自动排版", lambda: cover.reset_edit(rec, c)))
    c = store.update(rec, "c01", lambda c: cover.restore(rec, c, vid))
    assert c["cover"]["edit"]["bgt"]["k"] == 3 and c["cover"]["edit"]["bgfx"] == {"sep": 0.5}
    assert rec.p("clips", "c01", "cover.jpg").read_bytes() == want


# ---------- 收藏的字体 ----------

need = pytest.mark.skipif(not (WIN / "simhei.ttf").is_file(), reason="这台电脑没有黑体（拿它当测试字体）")


@pytest.fixture
def fontdir(tmp_path, monkeypatch):
    d = tmp_path / "fonts"
    d.mkdir()
    if (WIN / "simhei.ttf").is_file():
        shutil.copyfile(WIN / "simhei.ttf", d / "simhei.ttf")
        shutil.copyfile(WIN / "simhei.ttf", d / "simhei2.ttf")
    monkeypatch.setattr(fonts, "system_dirs", lambda: [])
    return d


@need
def test_font_favs(tmp_path, fontdir):
    cfg = _cfg(tmp_path)
    cfg["cover"]["fonts"] = str(fontdir)
    assert fonts.favs(cfg) == []
    assert fonts.set_fav(cfg, "lib:simhei2.ttf") == ["lib:simhei2.ttf"]
    assert fonts.set_fav(cfg, "lib:simhei.ttf") == ["lib:simhei2.ttf", "lib:simhei.ttf"]
    assert fonts.set_fav(cfg, "lib:simhei2.ttf", False) == ["lib:simhei.ttf"]
    assert json.loads((fontdir / ".prefs.json").read_text(encoding="utf-8"))["favs"] == ["lib:simhei.ttf"]
    assert all(f["key"].startswith("lib:simhei") for f in fonts.listing(cfg)["fonts"])  # .prefs.json 不当成字体
    for bad in ("", "lib:../x.ttf/..", "foo:bar", "lib:none.ttf"):
        with pytest.raises(ValueError):
            fonts.set_fav(cfg, bad)
    (fontdir / "simhei.ttf").unlink()  # 字体删了：收藏留着（页面上不显示），能取消
    assert fonts.favs(cfg) == ["lib:simhei.ttf"] and fonts.set_fav(cfg, "lib:simhei.ttf", False) == []


# ---------- 接口 ----------

@need
def test_api(tmp_path, fontdir):
    from asoul_cut.review import server

    cfg = _app_cfg(tmp_path)
    cfg["cover"]["fonts"] = str(fontdir)
    _setup(tmp_path, cfg)
    client = TestClient(server.create_app(cfg))
    rid = next((tmp_path / "work").iterdir()).name
    base = f"/api/recs/{rid}/cands/c01/cover"
    d = client.get(base + "/edit").json()
    assert d["bgv"] == 2 and d["catalog"]["fx"]["focus"]["name"] == "集中线" and "vivid" in d["catalog"]["bg_presets"]
    r = client.get(base + "/bg?pick=1&part=base")
    assert r.headers["content-type"] == "image/jpeg" and Image.open(io.BytesIO(r.content)).size == (W, H)
    r = client.get(base + "/bg?pick=1&part=top&shade=bottom")
    top = Image.open(io.BytesIO(r.content))
    assert r.headers["content-type"] == "image/png" and top.mode == "RGBA" and top.getpixel((5, H - 2))[3] > 150 and top.getpixel((5, 5))[3] == 0
    r = client.get("/api/cover/fx", params={"spec": json.dumps({"kind": "speed", "angle": 30, "seed": 5})})
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (W, H)
    for bad in ("{", json.dumps({"kind": "nope"}), json.dumps([1]), json.dumps({"kind": "focus", "r": 99})):
        assert client.get("/api/cover/fx", params={"spec": bad}).status_code == 400, bad
    layers = [{"type": "fx", "kind": "rays"}] + d["layers"]
    layers[-1] = {**layers[-1], "rot": 20}
    r = client.put(base + "/edit", json={"layers": layers, "bgt": {"k": 1.3, "cx": 1000, "cy": 500}, "bgfx": {"t": 0.5}})
    e = r.json()["cover"]["edit"]
    assert r.status_code == 200 and e["bgt"]["k"] == 1.3 and e["bgfx"] == {"t": 0.5} and e["layers"][0]["kind"] == "rays" and e["layers"][-1]["rot"] == 20
    assert client.put(base + "/edit", json={"layers": layers, "bgt": {"k": 99}}).status_code == 400
    assert client.put(base + "/edit", json={"layers": layers, "bgfx": {"b": 9}}).status_code == 400
    g = client.get(base + "/edit").json()
    assert g["bgt"]["k"] == 1.3 and g["bgfx"] == {"t": 0.5}
    # 收藏字体
    assert client.get("/api/cover/fonts").json()["favs"] == []
    assert client.post("/api/cover/fonts/fav", json={"key": "lib:simhei.ttf"}).json()["favs"] == ["lib:simhei.ttf"]
    assert client.get("/api/cover/fonts").json()["favs"] == ["lib:simhei.ttf"]
    assert client.post("/api/cover/fonts/fav", json={"key": "lib:none.ttf"}).status_code == 400
    assert client.post("/api/cover/fonts/fav", json={"key": "lib:simhei.ttf", "on": False}).json()["favs"] == []
