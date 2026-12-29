"""封面字的字体、字号、配色：字体列表（系统的 + 字体文件夹里放的，只列能写中文的）、字体编号不出文件夹、
字体集拆给浏览器；配色 yw / wm 和原来的大字 / 摞原话一模一样；自动排的按字体 / 字号倍数 / 配色排，编辑器改过的只改「封面字」那层；
封面历史连着记、换回；接口。不调模型、不联网。字体用这台电脑的 Windows 字体复制一份（没有就跳过）。"""

import io
import shutil
import struct
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops, ImageDraw, ImageFont
from test_cover_edit import _setup
from test_styles import _app_cfg

from asoul_cut import cover, follow, fonts, store

WIN = Path("C:/Windows/Fonts")
need = pytest.mark.skipif(not ((WIN / "simhei.ttf").is_file() and (WIN / "msyhbd.ttc").is_file()),
                          reason="这台电脑没有黑体 / 微软雅黑（拿它们当测试字体）")


@pytest.fixture(autouse=True)
def _restore_sample(monkeypatch):
    monkeypatch.setattr(cover, "sample_frames", cover.sample_frames)


@pytest.fixture
def fontdir(tmp_path, monkeypatch):
    """临时的字体文件夹：黑体、子文件夹里的微软雅黑粗体（字体集，两个字体）、一个只有英文的字体；系统字体一个都不看（结果和电脑无关）。"""
    d = tmp_path / "fonts"
    (d / "sub").mkdir(parents=True)
    shutil.copyfile(WIN / "simhei.ttf", d / "simhei.ttf")
    shutil.copyfile(WIN / "msyhbd.ttc", d / "sub" / "msyhbd.ttc")
    if (WIN / "arial.ttf").is_file():
        shutil.copyfile(WIN / "arial.ttf", d / "arial.ttf")
    monkeypatch.setattr(fonts, "system_dirs", lambda: [])
    return d


def _with_fonts(cfg, d):
    cfg["cover"]["fonts"] = str(d)
    return cfg


@need
def test_listing_and_keys(tmp_path, fontdir):
    cfg = _with_fonts(_setup(tmp_path)[0], fontdir)
    d = fonts.listing(cfg)
    keys = {f["key"]: f for f in d["fonts"]}
    assert d["default"]["key"] == "" and d["dir"] == str(fontdir) and d["dir_exists"]
    assert keys["lib:simhei.ttf"]["name"] == "黑体" and keys["lib:simhei.ttf"]["src"] == "lib"
    assert keys["lib:sub/msyhbd.ttc#0"]["name"] == "微软雅黑 Bold" and "lib:sub/msyhbd.ttc#1" not in keys  # 字体集里给界面用的「… UI」不另列
    assert not any("arial" in k for k in keys)  # 写不了中文的不列
    e = keys["lib:simhei.ttf"]
    assert 0.5 < e["ascent"] < 1.5 and e["url"].startswith("/api/cover/fonts/file?key=lib%3Asimhei.ttf")
    # 同一个字体放两份（名字一样）只列一次
    shutil.copyfile(fontdir / "simhei.ttf", fontdir / "simhei2.ttf")
    assert [f["name"] for f in fonts.listing(cfg)["fonts"]].count("黑体") == 1
    # 编号只认字体文件夹 / 系统字体里的，不出文件夹；字体集要写对第几个；不是可变字体的不能带字重
    for bad in ("lib:../x.ttf", "lib:/abs.ttf", "lib:sub/../../x.ttf", "lib:C:/Windows/Fonts/simhei.ttf", "sys:../simhei.ttf",
                "lib:simhei.ttf#0", "lib:sub/msyhbd.ttc#5", "lib:simhei.ttf@700", "lib:none.ttf", "foo:simhei.ttf", "lib:simhei.txt", ""):
        assert fonts.resolve(cfg, bad) is None, bad
    assert fonts.resolve(cfg, "lib:sub/msyhbd.ttc#1").index == 1
    assert fonts.name_of(cfg, "lib:simhei.ttf") == "黑体" and fonts.name_of(cfg, "lib:none.ttf") == ""


@need
def test_face_bytes_from_collection(tmp_path, fontdir):
    """字体集拆出来的那一个：是单独的字体文件（整份校验和对），Pillow 读它画出来和直接读字体集里那一个一样。"""
    cfg = _with_fonts(_setup(tmp_path)[0], fontdir)
    fc = fonts.resolve(cfg, "lib:sub/msyhbd.ttc#1")
    data = fonts.face_bytes(fc)
    assert data[:4] == b"\x00\x01\x00\x00" and not fonts.is_cff(data)
    assert sum(struct.unpack(f">{len(data) // 4}I", data)) & 0xFFFFFFFF == 0xB1B0AFBA
    a = ImageFont.truetype(io.BytesIO(data), 64).getmask("嘉然乃琳")
    b = ImageFont.truetype(str(fc.path), 64, index=1).getmask("嘉然乃琳")
    assert bytes(a) == bytes(b) and a.size == b.size
    assert fonts.face_bytes(fonts.resolve(cfg, "lib:simhei.ttf")) == (fontdir / "simhei.ttf").read_bytes()  # 普通字体原样给
    png = fonts.preview_png(cfg, "lib:simhei.ttf", "封面字/第二行", "#112233")
    im = Image.open(io.BytesIO(png))
    assert im.mode == "RGBA" and im.height > 20 and im.getbbox()
    with pytest.raises(ValueError):
        fonts.preview_png(cfg, "lib:none.ttf")


def test_default_palettes_match_old_formulas():
    """yw / wm 就是原来大字 / 摞原话的颜色、描边、投影（字号不同时粗细也一样）。"""
    for size in range(20, 320, 7):
        st = max(4, size // 12)
        assert cover.palette_style("yw", size) == {"fills": ["#FFE14D", "#FFFFFF"], "stroke": "#000000", "sw": st,
                                                   "shadow": {"dx": st, "dy": st, "color": "#000000", "sw": 0}}
        for color in ("#E799B0", "#576690", "#292929"):
            st = max(4, size // 9)
            edge = cover.deepen(color)
            off = max(3, size // 18)
            assert cover.palette_style("wm", size, color) == {
                "fills": ["#FFFFFF"], "stroke": cover._hex(edge), "sw": st,
                "shadow": {"dx": off, "dy": off, "color": cover._hex(tuple(int(v * 0.35) for v in edge)), "sw": st + 2}}
    s = cover.palette_style("zy", 120)  # 综艺：细黑边 + 外面一圈白（投影不错开、比描边粗）
    assert s["sw"] == 8 and s["shadow"] == {"dx": 0, "dy": 0, "color": "#FFFFFF", "sw": 18}
    assert cover.palette_style("mw", 100, "#e799b0")["fills"] == ["#E799B0"]
    assert set(cover.LAYOUT_PALETTE.values()) <= set(cover.PALETTES)


@need
@pytest.mark.parametrize("quote", [False, True])
def test_auto_layers_with_typo(tmp_path, fontdir, quote):
    cfg = _with_fonts(_setup(tmp_path)[0], fontdir)
    look = {"mode": "quote", "who": "乃琳", "color": "#576690", "sticker": None} if quote else None
    text = "第一句/第二句"
    base = cover.auto_layers(cfg, text, look, False)
    # 默认的设置（没选字体、1 倍、没选配色）和不给一样
    assert cover.auto_layers(cfg, text, look, False, {"font": "", "scale": 1.0, "palette": "", "member": "#123456"}) == base
    L = cover.auto_layers(cfg, text, look, False, {"font": "lib:simhei.ttf", "scale": 1.0, "palette": "", "member": None})[-1]
    assert L["font"] == "lib:simhei.ttf" and L["lines"] == base[-1]["lines"]
    big = cover.auto_layers(cfg, text, look, False, {"font": "", "scale": 1.3, "palette": "", "member": None})[-1]
    small = cover.auto_layers(cfg, text, look, False, {"font": "", "scale": 0.7, "palette": "", "member": None})[-1]
    assert small["size"] < base[-1]["size"] < big["size"]
    red = cover.auto_layers(cfg, text, look, False, {"font": "", "scale": 1.0, "palette": "rw", "member": None})[-1]
    assert red["fills"] == ["#FF3B3B"] and red["stroke"] == "#FFFFFF"
    # 画出来确实换了字体
    a = Image.new("RGB", (cfg["cover"]["width"], cfg["cover"]["height"]))
    b = a.copy()
    cover.draw_layers(cfg, a, base)
    cover.draw_layers(cfg, b, [dict(base[-1], font="lib:simhei.ttf")])
    assert ImageChops.difference(a, b).getbbox()


@need
def test_set_typo_on_auto_cover(tmp_path, fontdir):
    cfg, rec = _setup(tmp_path)
    _with_fonts(cfg, fontdir)
    first = rec.p("clips", "c01", "cover.jpg").read_bytes()
    c = store.update(rec, "c01", lambda c: cover.changing(rec, c, "换字体", lambda: cover.set_typo(rec, c, {"font": "lib:simhei.ttf"})))
    assert c["cover_typo"] == {"font": "lib:simhei.ttf"} and rec.p("clips", "c01", "cover.jpg").read_bytes() != first
    c = store.update(rec, "c01", lambda c: cover.set_typo(rec, c, {"scale": 1.2, "palette": "pw"}))
    assert c["cover_typo"] == {"font": "lib:simhei.ttf", "scale": 1.2, "palette": "pw"}
    v = cover.typo_view(rec, c)
    assert v["font_name"] == "黑体" and v["font_ok"] and v["palette"] == "pw" and v["layout_palette"] == "yw" and v["scales"][0] < 1 < v["scales"][-1]
    # 恢复默认：cover_typo 去掉，封面和原来一模一样
    c = store.update(rec, "c01", lambda c: cover.set_typo(rec, c, {"font": None, "scale": None, "palette": None}))
    assert "cover_typo" not in c and rec.p("clips", "c01", "cover.jpg").read_bytes() == first
    for bad in ({"font": "lib:none.ttf"}, {"scale": 9}, {"scale": "大"}, {"palette": "rainbow"}):
        with pytest.raises(ValueError):
            cover.set_typo(rec, store.get(rec, "c01"), bad)
    # 字多的：放大到放得下的最大就不再变，给提示
    c = store.update(rec, "c01", lambda c: (c.update(cover_text="这是一段特别特别长的封面字写满一行/第二行也写得满满当当非常长/第三行还是很长很长很长很长"),
                                            cover.repick(rec, c, text=c["cover_text"])))
    info = {}
    store.update(rec, "c01", lambda c: info.update(cover.set_typo(rec, c, {"scale": 1.5})))
    assert "最大字号" in info["note"]


@need
def test_set_typo_on_edited_cover_only_main(tmp_path, fontdir):
    cfg, rec = _setup(tmp_path)
    _with_fonts(cfg, fontdir)
    st = cover.editor_state(rec, store.get(rec, "c01"))
    main = next(L for L in st["layers"] if L["role"] == "main")
    mine = {"type": "text", "lines": ["自己加的"], "x": 100, "y": 100, "size": 60, "lh": 1.2, "align": "left",
            "fills": ["#00FF00"], "stroke": "#000000", "sw": 3, "shadow": None}
    store.update(rec, "c01", lambda c: cover.save_edit(rec, c, st["layers"] + [mine]))
    c = store.update(rec, "c01", lambda c: cover.set_typo(rec, c, {"palette": "bw", "font": "lib:sub/msyhbd.ttc#0"}))
    layers = c["cover"]["edit"]["layers"]
    m2 = next(L for L in layers if L.get("role") == "main")
    assert m2["fills"] == ["#3D8BFF"] and m2["font"] == "lib:sub/msyhbd.ttc#0" and m2["size"] == main["size"]
    assert next(L for L in layers if L.get("lines") == ["自己加的"]) == cover.clean_layers(cfg, [mine])[0]  # 人加的不动
    # 放大：大字在下面，底边不动
    bottom = m2["y"] + int(m2["size"] * m2["lh"]) * len(m2["lines"])
    c = store.update(rec, "c01", lambda c: cover.set_typo(rec, c, {"scale": 1.2}))
    m3 = next(L for L in c["cover"]["edit"]["layers"] if L.get("role") == "main")
    assert m3["size"] == round(m2["size"] * 1.2) and m3["sw"] == round(m2["sw"] * 1.2)
    assert abs(m3["y"] + int(m3["size"] * m3["lh"]) * len(m3["lines"]) - bottom) <= 1
    # 编辑器里用到的字体给页面（浏览器按同一个字体画）
    st = cover.editor_state(rec, c)
    assert st["fonts_used"]["lib:sub/msyhbd.ttc#0"]["name"] == "微软雅黑 Bold" and st["typo"]["font"] == "lib:sub/msyhbd.ttc#0"
    # 恢复自动排版：字体、字号、配色这几样还是这条选的
    c = store.update(rec, "c01", lambda c: cover.reset_edit(rec, c))
    auto = cover.editor_state(rec, c)["layers"][-1]
    assert auto["font"] == "lib:sub/msyhbd.ttc#0" and auto["fills"] == ["#3D8BFF"]


@need
def test_editor_save_syncs_typo(tmp_path, fontdir):
    """编辑器里给「封面字」那层换了字体 / 套了配色：同步成这条的 cover_typo（审核页面那排显示对，恢复自动排版也照它）；
    自己调过颜色的那排不标哪种配色，cover_typo 的配色不动；放大缩小过照样认得出配色。"""
    cfg, rec = _setup(tmp_path)
    _with_fonts(cfg, fontdir)
    st = cover.editor_state(rec, store.get(rec, "c01"))
    main = next(L for L in st["layers"] if L["role"] == "main")
    red = {**main, "font": "lib:simhei.ttf", **cover.palette_style("rw", main["size"])}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, [red]))
    assert c["cover_typo"] == {"font": "lib:simhei.ttf", "palette": "rw"}
    v = cover.typo_view(rec, c)
    assert v["shown_font"] == "lib:simhei.ttf" and v["font_name"] == "黑体" and v["palette_on"] == "rw" and v["edited"]
    bigger = {**red, "size": red["size"] + 30, "sw": red["sw"] + 1}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, [bigger]))
    assert cover.typo_view(rec, c)["palette_on"] == "rw"
    mine = {**red, "fills": ["#123456"]}
    c = store.update(rec, "c01", lambda c: cover.save_edit(rec, c, [mine]))
    assert cover.typo_view(rec, c)["palette_on"] == "" and c["cover_typo"]["palette"] == "rw"
    # 那排点默认配色（和现在的 cover_typo 一样也要套上，把自己调的颜色换回去）
    c = store.update(rec, "c01", lambda c: cover.set_typo(rec, c, {"palette": "rw"}))
    assert cover.typo_view(rec, c)["palette_on"] == "rw"
    c = store.update(rec, "c01", lambda c: cover.set_typo(rec, c, {"palette": None}))
    assert cover.typo_view(rec, c)["palette_on"] == "yw" and "palette" not in c["cover_typo"]


@need
def test_clean_layers_font(tmp_path, fontdir):
    cfg = _with_fonts(_setup(tmp_path)[0], fontdir)
    L = {"type": "text", "lines": ["字"], "x": 1, "y": 1, "size": 40, "fills": ["#FFFFFF"], "font": "lib:simhei.ttf"}
    assert cover.clean_layers(cfg, [L])[0]["font"] == "lib:simhei.ttf"
    assert "font" not in cover.clean_layers(cfg, [{**L, "font": ""}])[0]
    for bad in ("lib:none.ttf", "lib:../x.ttf", 12):
        with pytest.raises(ValueError, match="字体"):
            cover.clean_layers(cfg, [{**L, "font": bad}])
    # 画的时候字体不在了（字体文件夹里删了）：用默认的画，不报错
    (fontdir / "simhei.ttf").unlink()
    im = Image.new("RGB", (400, 200))
    cover.draw_layers(cfg, im, [L])
    assert im.getbbox()


@need
def test_typo_in_history_and_review_keys(tmp_path, fontdir):
    cfg, rec = _setup(tmp_path)
    _with_fonts(cfg, fontdir)
    c = store.update(rec, "c01", lambda c: cover.changing(rec, c, "换配色", lambda: cover.set_typo(rec, c, {"palette": "kw"})))
    hs = cover.history(rec, c)
    assert [h["why"] for h in hs] == ["换配色", "之前的"]
    c = store.update(rec, "c01", lambda c: cover.changing(rec, c, "换回之前的", lambda: cover.restore(rec, c, hs[1]["id"])))
    assert "cover_typo" not in c
    c = store.update(rec, "c01", lambda c: cover.restore(rec, c, hs[0]["id"]))
    assert c["cover_typo"] == {"palette": "kw"}
    assert "cover_typo" in follow.REVIEW_KEYS


@pytest.mark.skipif(not (WIN / "NotoSansSC-VF.ttf").is_file(), reason="这台电脑没有可变字体 Noto Sans SC")
def test_variable_font_weights(tmp_path, monkeypatch):
    """可变字体：自带的几档各算一个（系统字体里太细的不列），@字重 画出来确实粗细不同。"""
    d = tmp_path / "fonts"
    d.mkdir()
    shutil.copyfile(WIN / "NotoSansSC-VF.ttf", d / "noto.ttf")
    monkeypatch.setattr(fonts, "system_dirs", lambda: [d])  # 当成系统字体：Thin、Light 这些不列
    cfg = _with_fonts(_setup(tmp_path)[0], tmp_path / "none")
    keys = [f["key"] for f in fonts.listing(cfg)["fonts"]]
    assert "sys:noto.ttf@900" in keys and "sys:noto.ttf@400" in keys and "sys:noto.ttf@100" not in keys
    e = fonts.entry(cfg, "sys:noto.ttf@900")
    assert e["name"] == "Noto Sans SC Black" and e["wght"] == 900 and e["range"] == [100, 900]
    ink = []
    for w in (400, 900):
        im = Image.new("L", (300, 100))
        ImageDraw.Draw(im).text((5, 5), "嘉然", font=fonts.load(cfg, f"sys:noto.ttf@{w}", 80), fill=255)
        ink.append(sum(im.tobytes()))
    assert ink[1] > ink[0] * 1.3

