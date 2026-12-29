"""字幕描边粗细：[subtitle] outline 是 90 号字时的像素，
默认 6，别的字号等比缩；成片、字幕草稿、设置页都按它。"""

import re

import pytest
from fastapi.testclient import TestClient
from test_cut import _cfg

from asoul_cut import setup as setupmod
from asoul_cut.review.server import create_app
from asoul_cut.subdraft import draft_text
from asoul_cut.transcript import OTHER, other_style, outline_px, sub_outline, write_ass

SEGS = [{"s": 1.0, "e": 2.0, "t": "乃琳说的", "member": "乃琳"}, {"s": 3.0, "e": 4.0, "t": "游戏里的", "member": "待定"}]
COLORS = {"通用": "#292929", "乃琳": "#576690", "贝拉": "#BD7D74"}


def _outlines(text):
    """{样式名: (字号, 描边, 阴影)}"""
    return {m[0]: (int(m[1]), float(m[2]), int(m[3]))
            for m in re.findall(r"^Style: ([^,]+),[^,]+,(\d+),(?:[^,]*,){13}([\d.]+),(\d+),", text, re.M)}


def test_default_unchanged(tmp_path):
    cfg = _cfg(tmp_path)
    assert sub_outline(cfg) == 6
    f = tmp_path / "a.ass"
    # 默认：90 号描边 6、阴影 3；「其他」76 号描边 5；竖屏 54 号描边 4
    write_ass(SEGS, f, 1920, 1080, "微软雅黑", color="#576690", member_colors=COLORS, other=other_style(cfg))
    st = _outlines(f.read_text(encoding="utf-8-sig"))
    assert st["Default"] == (90, 6, 3) and st["乃琳"] == (90, 6, 3) and st[OTHER] == (76, 5, 3)
    write_ass(SEGS, f, 720, 1280, "微软雅黑", color="#576690")
    assert _outlines(f.read_text(encoding="utf-8-sig"))["Default"] == (54, 4, 2)


def test_thicker(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["outline"] = 10
    f = tmp_path / "a.ass"
    write_ass(SEGS, f, 1920, 1080, "微软雅黑", color="#576690", member_colors=COLORS, other=other_style(cfg), outline=sub_outline(cfg))
    st = _outlines(f.read_text(encoding="utf-8-sig"))
    assert st["乃琳"] == (90, 10, 3) and st[OTHER] == (76, 8, 3)  # 小一号的等比缩
    assert outline_px(45, 10) == 5 and outline_px(10, 4) == 2  # 最少 2
    # 字幕草稿和成片一样粗
    st = _outlines(draft_text(SEGS, COLORS, outline=sub_outline(cfg)))
    assert st["乃琳"][1] == 10 and st["待定"][1] == 10 and st[OTHER][1] == 8
    # 填坏的按默认 / 限在 2～16
    for bad, want in (("x", 6), (None, 6), (1, 2), (99, 16)):
        cfg["subtitle"]["outline"] = bad
        assert sub_outline(cfg) == want


def test_setup_page(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conf = tmp_path / "config.toml"
    conf.write_text("", encoding="utf-8")
    monkeypatch.setattr(setupmod, "config_path", lambda c: conf)
    monkeypatch.setattr(setupmod, "reload", lambda c: c["subtitle"].update(outline=float(re.search(r"outline = ([\d.]+)", conf.read_text(encoding="utf-8"))[1])))
    st = setupmod.sub_timing_status(cfg)
    assert st["outline"] == 6 and st["outline_default"] == 6 and st["outlines"] == [4, 6, 8, 10, 12]
    assert "描边 10" in setupmod.save_sub_look(cfg, outline=10)
    assert sub_outline(cfg) == 10 and "outline = 10" in conf.read_text(encoding="utf-8")
    for bad in (1, 17, "粗"):
        with pytest.raises(RuntimeError):
            setupmod.save_sub_look(cfg, outline=bad)
    # 审核页面拿到描边粗细（叠在视频上的字幕照它画）
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    client = TestClient(create_app(cfg))
    r = client.put("/api/setup/sub-look", json={"outline": 8})
    assert r.status_code == 200 and sub_outline(cfg) == 8
