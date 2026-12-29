"""字幕字体和字号：
[subtitle] font（字体编号，和封面同一套）/ size（1080p 横屏时的字号，默认 90）；成片 ASS、字幕草稿、每屏几个字、审核页面、设置页都按它。
字体用这台电脑的 Windows 字体复制一份（没有就跳过），不跑 ffmpeg 出片，只看写出来的 ASS 和拼出来的滤镜。"""

import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_cut import _cfg

from asoul_cut import fonts, render
from asoul_cut import setup as setupmod
from asoul_cut.review.server import create_app
from asoul_cut.subdraft import draft_text
from asoul_cut.transcript import OTHER, other_style, screen_chars, sub_size, write_ass

WIN = Path("C:/Windows/Fonts")
need = pytest.mark.skipif(not ((WIN / "simhei.ttf").is_file() and (WIN / "msyhbd.ttc").is_file()),
                          reason="这台电脑没有黑体 / 微软雅黑（拿它们当测试字体）")
SEGS = [{"s": 1.0, "e": 2.0, "t": "乃琳说的", "member": "乃琳"}, {"s": 3.0, "e": 4.0, "t": "游戏里的", "member": "待定"}]
COLORS = {"通用": "#292929", "乃琳": "#576690", "贝拉": "#BD7D74"}


def _styles(text):
    """{样式名: (字体, 字号, 粗体, 描边, 阴影, 底边距)}"""
    out = {}
    for line in re.findall(r"^Style: (.+)$", text, re.M):
        f = line.split(",")
        out[f[0]] = (f[1], int(f[2]), int(f[7]), float(f[16]), int(f[17]), int(f[21]))
    return out


def _write(tmp_path, *a, **kw):
    f = tmp_path / "a.ass"
    write_ass(SEGS, f, *a, color="#576690", member_colors=COLORS, **kw)
    return _styles(f.read_text(encoding="utf-8-sig"))


def test_default_unchanged(tmp_path):
    cfg = _cfg(tmp_path)
    assert sub_size(cfg) == 90 and cfg["subtitle"]["font"] == ""
    st = _write(tmp_path, 1920, 1080, "Microsoft YaHei", other=other_style(cfg))
    assert st["Default"] == ("Microsoft YaHei", 90, -1, 6, 3, 20) and st[OTHER][1:] == (76, -1, 5, 3, 20)
    assert _write(tmp_path, 1920, 1080, "Microsoft YaHei", font_size=90, bold=True, other=other_style(cfg)) == st
    assert screen_chars(1920, 1080) == screen_chars(1920, 1080, 90) == 18 and screen_chars(720, 1280) == 22
    # 默认的字幕字体：[render] font 加粗
    sf = fonts.sub_font(cfg)
    assert sf["key"] == "" and sf["ass"] == "Microsoft YaHei" and sf["bold"] and sf["dir"] is None and not sf["missing"]
    # 字幕草稿默认的也一字不差（写「微软雅黑」，90 号）
    d = _styles(draft_text(SEGS, COLORS))
    assert d["乃琳"] == ("微软雅黑", 90, -1, 6, 3, 20) and d[OTHER][:2] == ("微软雅黑", 76)


def test_bigger_and_not_bold(tmp_path):
    cfg = _cfg(tmp_path)
    st = _write(tmp_path, 1920, 1080, "SimHei", font_size=120, bold=False, other=other_style(cfg))
    # 字号 120：描边 / 阴影等比变大，底边距不变（字幕底边位置不动）
    assert st["乃琳"] == ("SimHei", 120, 0, 8, 4, 20) and st[OTHER][1] == round(120 * 0.85)
    assert screen_chars(1920, 1080, 120) == 14 and screen_chars(1920, 1080, 70) == 24
    assert screen_chars(720, 1280, 135) == 14  # 竖屏字大了一行 7 个字、一屏两行
    assert _write(tmp_path, 720, 1280, "SimHei", font_size=135)["Default"][1] == 81  # 竖屏按画面宽 7.5% 再乘倍数
    d = _styles(draft_text(SEGS, COLORS, font="SimHei", bold=False, size=120))
    assert d["乃琳"] == ("SimHei", 120, 0, 8, 4, 20) and d["待定"][0] == "SimHei"
    for bad, want in (("x", 90), (None, 90), (10, 40), (999, 160), (101.4, 101)):
        cfg["subtitle"]["size"] = bad
        assert sub_size(cfg) == want


@pytest.fixture
def fontdir(tmp_path, monkeypatch):
    """临时的字体文件夹（黑体、子文件夹里的微软雅黑粗体字体集）+ 临时的「系统字体」文件夹（等线粗体、Noto 可变字体，有就放）。"""
    d, sysd = tmp_path / "fonts", tmp_path / "sysfonts"
    (d / "sub").mkdir(parents=True)
    sysd.mkdir()
    shutil.copyfile(WIN / "simhei.ttf", d / "simhei.ttf")
    shutil.copyfile(WIN / "msyhbd.ttc", d / "sub" / "msyhbd.ttc")
    for n in ("Dengb.ttf", "NotoSansSC-VF.ttf"):
        if (WIN / n).is_file():
            shutil.copyfile(WIN / n, sysd / n)
    monkeypatch.setattr(fonts, "system_dirs", lambda: [sysd])
    return d, sysd


@need
def test_sub_font_resolve(tmp_path, fontdir):
    d, sysd = fontdir
    cfg = _cfg(tmp_path)
    cfg["cover"]["fonts"] = str(d)
    sf = fonts.sub_font(cfg, "lib:simhei.ttf")
    # 写 name 表 1 号的英文族名（libass 按族名找；带粗细的全名找不到），黑体只有常规体：不标粗（画出来就是列表里那个）；
    # 字体文件夹里的没安装：出片时把它所在的文件夹交给 libass
    assert sf["ass"] == "SimHei" and not sf["bold"] and sf["dir"] == d and sf["weight"] == 400 and sf["url"].startswith("/api/cover/fonts/file?")
    sf = fonts.sub_font(cfg, "lib:sub/msyhbd.ttc#0")
    assert sf["ass"] == "Microsoft YaHei" and sf["bold"] and sf["dir"] == d / "sub"
    if (sysd / "Dengb.ttf").is_file():
        sf = fonts.sub_font(cfg, "sys:Dengb.ttf")
        assert sf["ass"] == "DengXian" and sf["bold"] and sf["dir"] is None  # 装在这台电脑上的 libass 自己找得到
    # 没有了 / 可变字体：用默认的，标 missing
    for bad in ("lib:none.ttf", "sys:NotoSansSC-VF.ttf@700", "lib:../x.ttf"):
        sf = fonts.sub_font(cfg, bad)
        assert sf["missing"] and sf["want"] == bad and sf["ass"] == "Microsoft YaHei" and sf["bold"]
    # 列表：没有可变字体；和默认一样的（微软雅黑粗体）不另列；字体集里的「… UI」不列
    lst = fonts.sub_listing(cfg)
    keys = [f["key"] for f in lst["fonts"]]
    assert "lib:simhei.ttf" in keys and not any("@" in k for k in keys) and "lib:sub/msyhbd.ttc#0" not in keys
    assert not any(k.startswith("lib:sub/msyhbd.ttc") for k in keys)
    assert lst["default"]["name"] == "微软雅黑 Bold" and "dir" not in lst["default"]
    assert all({"ass", "bold"} <= set(f) for f in lst["fonts"])


@need
def test_render_passes_font_and_fontsdir(tmp_path, fontdir, monkeypatch):
    """出片：ASS 里写选的字体、字号；字体文件夹里的字体给 subtitles 滤镜带上 fontsdir（相对路径、加引号）。"""
    d, _ = fontdir
    cfg = _cfg(tmp_path)
    cfg["cover"]["fonts"] = str(d)
    cfg["subtitle"].update(font="lib:simhei.ttf", size=110)
    out = tmp_path / "work" / "x" / "clips" / "c01"
    out.mkdir(parents=True)
    fp = render.filter_path(d, out)
    assert fp == "'../../../../fonts'"
    assert render.filter_path(Path("E:/fonts"), Path("D:/w")) == "'E\\:/fonts'"  # 不在一个盘：绝对路径、冒号转义
    assert render.filter_path(tmp_path / "it's", out) is None
    sf = render.sub_font_of(cfg)
    assert sf["ass"] == "SimHei" and sf["dir"] == d
    # 选的字体没有了：用默认的，日志提示一次
    logs = []
    cfg["subtitle"]["font"] = "lib:gone.ttf"
    render._font_warned.clear()
    assert render.sub_font_of(cfg, logs.append)["ass"] == "Microsoft YaHei"
    render.sub_font_of(cfg, logs.append)
    assert len(logs) == 1 and "gone.ttf" in logs[0]


def test_setup_save_and_api(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conf = tmp_path / "config.toml"
    conf.write_text("", encoding="utf-8")
    monkeypatch.setattr(setupmod, "config_path", lambda c: conf)

    def reload(c):
        text = conf.read_text(encoding="utf-8")
        for k, cast in (("size", float), ("outline", float)):
            m = re.search(rf"^{k} = ([\d.]+)", text, re.M)
            if m:
                c["subtitle"][k] = cast(m[1])
        m = re.search(r'^font = "(.*)"', text, re.M)
        if m:
            c["subtitle"]["font"] = m[1]

    monkeypatch.setattr(setupmod, "reload", reload)
    st = setupmod.sub_timing_status(cfg)
    assert st["size"] == 90 and st["size_default"] == 90 and 90 in st["sizes"] and st["font"]["key"] == "" and "dir" not in st["font"]
    msg = setupmod.save_sub_look(cfg, size=110, outline=8)
    assert "字号 110" in msg and "描边 8" in msg and sub_size(cfg) == 110
    with pytest.raises(RuntimeError, match="这台电脑上没有"):
        setupmod.save_sub_look(cfg, font="lib:none.ttf")
    for bad in ({"size": 10}, {"size": "大"}, {"outline": 30}, {}):
        with pytest.raises(RuntimeError):
            setupmod.save_sub_look(cfg, **bad)
    setupmod.save_sub_look(cfg, font="")
    assert 'font = ""' in conf.read_text(encoding="utf-8")
    # 接口：设置页的字体列表、保存；审核页面拿到字号和字体（叠在视频上的字幕照它画）
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    monkeypatch.setattr(fonts, "system_dirs", lambda: [])
    client = TestClient(create_app(cfg))
    r = client.get("/api/setup/sub-fonts")
    assert r.status_code == 200 and r.json()["default"]["key"] == "" and isinstance(r.json()["fonts"], list)
    r = client.put("/api/setup/sub-look", json={"size": 100})
    assert r.status_code == 200 and sub_size(cfg) == 100
    assert client.put("/api/setup/sub-look", json={"size": 1000}).status_code == 400
    assert client.get("/api/setup").json()["sub_timing"]["size"] == 100
