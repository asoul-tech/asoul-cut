"""封面编辑器：封面 = 背景 + 图层，自动排版和编辑器画的是同一套；存下的图层（cover.edit）换画面、改封面字、
出片都留着；换封面样式时自动排的几层重排、人加的留着；审核界面的接口。不调模型、不联网。"""

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from test_styles import _app_cfg
from test_title import _cfg, _rec

from asoul_cut import cover, store

TITLES = {"style": "纯良温和", "cover_text": "AI 写的/封面字", "cover_quote": "第一句原话/第二句原话", "cover_lines": [1, 2],
          "cover_who": "乃琳", "titles": ["【嘉然】标题"], "items": [], "tags": ["A-SOUL"], "description": ""}


def _setup(tmp_path, cfg=None, portrait=False):
    """一条有封面的候选：3 张候选画面（纯色），表情库在临时目录。"""
    cfg = cfg or _cfg(tmp_path)
    cfg["cover"]["use_vlm"] = False
    cfg["cover"]["stickers"] = str(tmp_path / "stickers")
    rec = _rec(tmp_path, cfg)
    frames = []
    for i in range(3):
        f = rec.p("clips", "c01", "frames", f"f0_{i + 1:03d}.jpg")
        f.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (180, 320) if portrait else (320, 180), (20 + 60 * i, 90, 140)).save(f)
        frames.append((f, float(i)))
    cover.sample_frames = lambda rec, c: frames  # noqa: 测试里不抽帧（每个用例重新建）

    def put(c):
        c["titles"] = dict(TITLES)
        cover.make_cover(rec, c, force=True)
    store.update(rec, "c01", put)
    return cfg, rec


@pytest.fixture(autouse=True)
def _restore_sample(monkeypatch):
    monkeypatch.setattr(cover, "sample_frames", cover.sample_frames)


def _sticker(tmp_path, group="emoji", name="红.png", color=(255, 0, 0, 255), size=(100, 100)):
    d = tmp_path / "stickers" / group
    d.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, color).save(d / name)
    return f"lib:{group}/{name}"


@pytest.mark.parametrize("shade", ["none", "auto"])
@pytest.mark.parametrize("portrait", [False, True])
@pytest.mark.parametrize("quote", [False, True])
def test_auto_layers_equal_direct_compose(tmp_path, quote, portrait, shade):
    """自动排版排成图层、再按图层画，和不经过编辑器直接画的一模一样（编辑器第一次打开看到的就是现在的封面）。
    压暗：编辑器存的 "" = 跟全局；全局 auto（原来那套）时，单独选成 default_shade 的也和直接画的一样。"""
    cfg = _cfg(tmp_path)
    cfg["cover"]["shade"] = shade
    cfg["cover"]["stickers"] = str(tmp_path / "stickers")
    rec = _rec(tmp_path, cfg)
    frame = tmp_path / "f.jpg"
    Image.new("RGB", (180, 320) if portrait else (640, 360), (30, 120, 200)).save(frame)
    look = {"mode": "quote", "who": "乃琳", "color": "#576690", "sticker": tmp_path / "stickers" / "s.png"} if quote else None
    if quote:
        (tmp_path / "stickers").mkdir()
        Image.new("RGBA", (200, 300), (255, 0, 0, 255)).save(tmp_path / "stickers" / "s.png")
    text = "那时候应该会走别的流派吧/我肯定会录屏发上来" if quote else "乃琳破防了/真的会谢"
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    cover.compose(rec, frame, text, a, look)
    layers = cover.auto_layers(cfg, text, look, portrait)
    for sh in ["", cover.default_shade("quote" if quote else "", portrait) if shade == "auto" else "none"]:
        cover.compose(rec, frame, text, b, look, {"layers": layers, "shade": sh, "sv": 2})
        assert ImageChops.difference(Image.open(a).convert("RGB"), Image.open(b).convert("RGB")).getbbox() is None


def test_clean_layers_validates(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["cover"]["stickers"] = str(tmp_path / "stickers")
    src = _sticker(tmp_path)
    ok = cover.clean_layers(cfg, [
        {"type": "text", "lines": ["a\nb", "c"], "x": 10, "y": 20, "size": 80, "fills": ["#ffffff"], "stroke": "#000000", "sw": 6,
         "shadow": {"dx": 3, "dy": 3, "color": "#000000", "sw": 0}, "role": "main", "junk": 1},
        {"type": "image", "src": src, "x": 0, "y": 0, "w": 100, "h": 100, "rot": 30, "opacity": 0.5, "flip": True, "hidden": True}])
    assert ok[0]["lines"] == ["a b", "c"] and ok[0]["fills"] == ["#FFFFFF"] and "junk" not in ok[0] and ok[0]["role"] == "main"
    assert ok[1]["hidden"] and ok[1]["flip"] and ok[1]["role"] == ""
    for bad, msg in [([{"type": "text", "lines": ["a"], "x": 0, "y": 0, "size": 80, "fills": ["red"]}], "#RRGGBB"),
                     ([{"type": "image", "src": "lib:../secret.png", "x": 0, "y": 0, "w": 1, "h": 1}], "表情库"),
                     ([{"type": "image", "src": "file:C:/Windows/win.ini", "x": 0, "y": 0, "w": 1, "h": 1}], "表情库"),
                     ([{"type": "video"}], "不认识"),
                     ([{"type": "text", "lines": ["a"], "x": 0, "y": 0, "size": 5}], "字号"),
                     ([{"type": "text", "lines": ["a"], "x": 0, "y": 0, "size": 80}] * 81, "最多")]:
        with pytest.raises(ValueError, match=msg):
            cover.clean_layers(cfg, bad)


def test_save_edit_draws_layers_and_syncs_text(tmp_path):
    """存编辑器的：照图层画（贴的图在它的位置）、「封面字」那层的字成了这条的封面字、记成人挑过的画面。"""
    cfg, rec = _setup(tmp_path)
    src = _sticker(tmp_path)
    c = store.get(rec, "c01")
    st = cover.editor_state(rec, c)
    assert not st["edited"] and st["layers"] == st["auto"] and st["layout"] == "" and len(st["choices"]) == 3
    layers = st["layers"] + [{"type": "image", "src": src, "x": 100, "y": 100, "w": 200, "h": 200}]
    layers[0] = {**layers[0], "lines": ["改过的", "封面字"]}

    def go(c):
        cover.save_edit(rec, c, layers, shade="none", pick=2)
    c = store.update(rec, "c01", go)
    assert c["cover_text"] == "改过的/封面字" and c["cover"]["text"] == "改过的/封面字"
    assert c["cover"]["pick"] == 2 and c["cover"]["manual"] and c["cover"]["edit"]["shade"] == "none"
    im = Image.open(rec.p("clips", "c01", "cover.jpg")).convert("RGB")
    r, g, b = im.getpixel((200, 200))
    assert r > 230 and g < 30 and b < 30  # 贴的红块
    assert cover.editor_state(rec, c)["edited"]


def test_edit_survives_repick_retext_and_make_cover(tmp_path):
    """编辑过的封面：换画面、审核页面改封面字（只换「封面字」那层的字，位置字号不变）、出片重画都照编辑器的图层。"""
    cfg, rec = _setup(tmp_path)
    src = _sticker(tmp_path)
    c = store.get(rec, "c01")
    layers = cover.editor_state(rec, c)["layers"] + [{"type": "image", "src": src, "x": 0, "y": 0, "w": 50, "h": 50}]
    layers[0] = {**layers[0], "x": 500, "size": 120}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers))
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=1, text="新的/两行"))
    main = c["cover"]["edit"]["layers"][0]
    assert main["lines"] == ["新的", "两行"] and main["x"] == 500 and main["size"] == 120
    assert len(c["cover"]["edit"]["layers"]) == 2 and c["cover"]["pick"] == 1
    c = store.update(rec, "c01", lambda c: cover.make_cover(rec, c, text="出片/时的字", force=True, resample=True))
    assert c["cover"]["edit"]["layers"][0]["lines"] == ["出片", "时的字"] and c["cover"]["pick"] == 1  # 人挑过的画面不重抽
    c = store.update(rec, "c01", lambda c: cover.reset_edit(rec, c))
    assert "edit" not in c["cover"]


def test_main_layer_emptied_is_not_cover_text(tmp_path):
    """「封面字」那层的字删光了：不再当封面字（之后改封面字也不往里填），这条原来的封面字不动。"""
    cfg, rec = _setup(tmp_path)
    c = store.get(rec, "c01")
    layers = cover.editor_state(rec, c)["layers"]
    layers[0] = {**layers[0], "lines": ["", " "]}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers))
    assert c["cover"]["edit"]["layers"][0]["role"] == "" and "cover_text" not in c
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, text="新字"))
    assert c["cover"]["edit"]["layers"][0]["lines"] == ["", " "]


def _bg_only(rec, c):
    """封面上一个字都没有（和同一张画面不带字画出来的一样）。"""
    frame = rec.p(c["cover"]["choices"][c["cover"]["pick"]]["file"])
    ref = rec.p("clips", "c01", "ref.jpg")
    cover.compose(rec, frame, "", ref, None)
    a, b = (Image.open(p).convert("RGB") for p in (rec.p("clips", "c01", "cover.jpg"), ref))
    return ImageChops.difference(a, b).getbbox() is None


def test_cleared_text_draws_no_text(tmp_path):
    """封面字删光了（cover_text 是空的）：封面上不带字，换画面、换样式、出片重画、恢复自动排版都不会又冒出默认的字；写回来就有了。"""
    cfg, rec = _setup(tmp_path)
    c = store.get(rec, "c01")
    assert cover.text_of(rec, c) == "AI 写的/封面字" and not _bg_only(rec, c)  # 没这一项 = 默认的
    for blank in ("", "  ", " / "):
        assert cover.text_of(rec, {**c, "cover_text": blank}) == ""
    c = store.update(rec, "c01", lambda c: (cover.repick(rec, c, text=""), c.update(cover_text="")))
    assert c["cover"]["text"] == "" and _bg_only(rec, c)
    c = store.update(rec, "c01", lambda c: cover.repick(rec, c, pick=1))
    assert c["cover"]["text"] == "" and _bg_only(rec, c)
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, "quote"))
    assert c["cover_text"] == "" and c["cover"]["text"] == ""
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, None))
    c = store.update(rec, "c01", lambda c: cover.make_cover(rec, c, force=True))
    assert c["cover_text"] == "" and c["cover"]["text"] == "" and _bg_only(rec, c)
    c = store.update(rec, "c01", lambda c: cover.reset_edit(rec, c))
    assert _bg_only(rec, c)
    c = store.update(rec, "c01", lambda c: (cover.repick(rec, c, text="写回来"), c.update(cover_text="写回来")))
    assert c["cover"]["text"] == "写回来" and not _bg_only(rec, c)


def test_cleared_text_on_edited_cover(tmp_path):
    """编辑过的封面删光封面字：那一层空着、别的层不动，填回来还在原来的位置；空着的时候在编辑器里存过、删掉了那层也填得回来。"""
    cfg, rec = _setup(tmp_path)
    src = _sticker(tmp_path)
    c = store.get(rec, "c01")
    layers = cover.editor_state(rec, c)["layers"] + [{"type": "image", "src": src, "x": 0, "y": 0, "w": 50, "h": 50}]
    layers[0] = {**layers[0], "x": 500, "size": 120}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers))
    clear = lambda c: (cover.repick(rec, c, text=""), c.update(cover_text=""))  # noqa: E731
    fill = lambda c: (cover.repick(rec, c, text="填回来/两行"), c.update(cover_text="填回来/两行"))  # noqa: E731
    c = store.update(rec, "c01", clear)
    ls = c["cover"]["edit"]["layers"]
    assert ls[0]["role"] == "main" and ls[0]["lines"] == [] and ls[1]["src"] == src and c["cover"]["text"] == ""
    # 空着打开编辑器、原样存一次：还是不带字，那一层留着
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, cover.editor_state(rec, c)["layers"]))
    assert c["cover_text"] == "" and c["cover"]["text"] == "" and c["cover"]["edit"]["layers"][0]["role"] == "main"
    c = store.update(rec, "c01", fill)
    main = c["cover"]["edit"]["layers"][0]
    assert main["lines"] == ["填回来", "两行"] and main["x"] == 500 and main["size"] == 120
    # 空着的时候在编辑器里把那层删掉了：填字时按自动排版补一层，人贴的图还在
    c = store.update(rec, "c01", clear)
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, cover.editor_state(rec, c)["layers"][1:]))
    assert [x["type"] for x in c["cover"]["edit"]["layers"]] == ["image"] and c["cover_text"] == ""
    c = store.update(rec, "c01", fill)
    ls = c["cover"]["edit"]["layers"]
    assert [x["type"] for x in ls] == ["image", "text"] and ls[1]["role"] == "main" and ls[1]["lines"] == ["填回来", "两行"]


def test_set_layout_switches_text_and_relayouts(tmp_path):
    """换封面样式：没自己改过的封面字跟着换（大字 → 原话），改过的留着；编辑过的封面自动排的几层重排、人加的留着。"""
    cfg, rec = _setup(tmp_path)
    src = _sticker(tmp_path)
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, "quote"))
    assert c["cover_layout"] == "quote" and cover.text_of(rec, c) == "第一句原话/第二句原话" and c["cover"]["text"] == "第一句原话/第二句原话"
    st = cover.editor_state(rec, c)
    assert st["layout"] == "quote" and st["layers"][-1]["fills"] == ["#FFFFFF"]  # 摞原话：白字
    layers = st["layers"] + [{"type": "image", "src": src, "x": 0, "y": 0, "w": 50, "h": 50}]
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, layers))
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, ""))
    # 编辑器里没改封面字（还是原话 = 摞原话默认的）：换回大字跟着换成 AI 写的
    assert "cover_text" not in c and c["cover"]["text"] == "AI 写的/封面字"
    ls = c["cover"]["edit"]["layers"]
    assert ls[0]["role"] == "main" and ls[0]["lines"] == ["AI 写的", "封面字"] and ls[0]["fills"] == ["#FFE14D", "#FFFFFF"]
    assert ls[-1]["src"] == src
    # 自己改过的封面字换样式也留着
    c = store.update(rec, "c01", lambda c: c.update(cover_text="我自己写的"))
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, "quote"))
    assert c["cover_text"] == "我自己写的" and c["cover"]["edit"]["layers"][-2]["lines"] == ["我自己写的"]
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, ""))
    assert c["cover"]["edit"]["layout"] == "" and c["cover"]["edit"]["shade"] == ""  # 没特意选过压暗：换样式也跟全局
    c = store.update(rec, "c01", lambda c: cover.set_layout(rec, c, None))
    assert "cover_layout" not in c
    with pytest.raises(ValueError, match="封面样式"):
        cover.set_layout(rec, c, "big")


def test_portrait_bg_and_shade(tmp_path):
    """竖屏素材：背景模糊、人放右边，默认跟全局（不压暗）；编辑器背景图能按压暗方式出。"""
    cfg, rec = _setup(tmp_path, portrait=True)
    c = store.get(rec, "c01")
    st = cover.editor_state(rec, c)
    assert st["portrait"] and st["shade"] == "" and st["shade_global"] == "不压暗"
    jpg = cover.bg_jpeg(rec, c, 0, "bottom")
    assert jpg[:2] == b"\xff\xd8"


def test_editor_api(tmp_path):
    from asoul_cut.review import server

    cfg = _app_cfg(tmp_path)
    _setup(tmp_path, cfg)
    src = _sticker(tmp_path)
    client = TestClient(server.create_app(cfg))
    rid = next((tmp_path / "work").iterdir()).name
    base = f"/api/recs/{rid}/cands/c01/cover"
    d = client.get(base + "/edit").json()
    assert d["W"] == 1920 and not d["edited"] and d["choices"][0]["url"].startswith(f"/files/{rid}/") and d["font"]["ascent"] > 0
    assert client.get(base + "/bg?pick=1&shade=top").headers["content-type"] == "image/jpeg"
    assert client.get("/api/cover/font").status_code in (200, 404)
    layers = d["layers"] + [{"type": "image", "src": src, "x": 10, "y": 10, "w": 64, "h": 64}]
    r = client.put(base + "/edit", json={"layers": layers, "shade": "top", "pick": 0})
    assert r.status_code == 200 and r.json()["cover"]["edit"]["shade"] == "top"
    assert client.put(base + "/edit", json={"layers": [{"type": "x"}]}).status_code == 400
    assert client.get(base + "/edit").json()["edited"]
    r = client.put(base + "/layout", json={"layout": "quote"}).json()
    assert r["layout"] == "quote" and r["cand"]["cover_layout"] == "quote"
    assert client.put(base + "/layout", json={"layout": "big"}).status_code == 400
    r = client.delete(base + "/edit").json()
    assert "edit" not in r["cover"]
    s = client.get(f"/api/streams/{rid}").json()
    assert s["cover_layouts"] == cover.LAYOUTS and s["cover_layout_default"] == ""
    assert client.get("/cover-edit").status_code == 200 and "编辑封面" in client.get("/cover-edit").text
