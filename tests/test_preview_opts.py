"""审核页面低清预览：30 帧、限线程数、低优先级、可选显卡解码（失败改回 CPU 解码）。不跑 ffmpeg，只看拼出来的命令。"""

import copy
import os
import subprocess

import pytest

from asoul_cut import media, render
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, save_json


def _rec(tmp_path, fps=60.0, **render_cfg):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["render"].update(render_cfg)
    w = tmp_path / "work" / "22625027-20261105-222001"
    w.mkdir(parents=True)
    src = tmp_path / "rec.flv"
    src.write_bytes(b"x")
    save_json(w / "meta.json", {"duration": 9000, "width": 1920, "height": 1080, "fps": fps, "source": str(src)})
    return Recording.from_work(cfg, w)


class Runs(list):
    fake = None


@pytest.fixture
def runs(monkeypatch):
    got = Runs()

    def fake(cmd, cwd=None, quiet=False, low=False):
        got.append({"cmd": [str(x) for x in cmd], "low": low})
        if getattr(fake, "fail_hw", False) and "-hwaccel" in cmd:
            raise RuntimeError("命令失败 (1): ffmpeg ...\nNo device available for decoder: device type cuda needed for codec h264.")

    monkeypatch.setattr(media, "run", fake)
    got.fake = fake
    return got


def test_defaults_and_bad_values(tmp_path):
    assert render.preview_opts(_rec(tmp_path).cfg) == {"fps": 30, "threads": 4, "low": True, "hwaccel": ""}
    r = _rec(tmp_path / "b", preview_fps="abc", preview_threads=999, preview_hwaccel="vulkan9", preview_low_priority=False)
    assert render.preview_opts(r.cfg) == {"fps": 30, "threads": 4, "low": False, "hwaccel": ""}


def test_preview_command(tmp_path, runs):
    r = _rec(tmp_path)
    c = {"id": "c01", "start": 100.0, "end": 160.0}
    render.render_preview(r, c, force=True)
    cmd = runs[0]["cmd"]
    assert runs[0]["low"] is True
    i = cmd.index("-i")
    assert cmd[i - 2:i] == ["-threads", "4"] and cmd[i + 1] == str(r.src)  # 解码线程在 -i 前面
    assert cmd[cmd.index("-vf") + 1] == "fps=30,scale=852:480"
    assert cmd.count("-threads") == 2  # 编码 / 缩放也限
    assert "-hwaccel" not in cmd
    assert c["preview"]["file"] == "previews/c01.mp4"


def test_preview_30fps_source_and_unlimited(tmp_path, runs):
    r = _rec(tmp_path, fps=30.0, preview_threads=0, preview_low_priority=False)
    render.render_preview(r, {"id": "c01", "start": 100.0, "end": 160.0}, force=True)
    cmd = runs[0]["cmd"]
    assert cmd[cmd.index("-vf") + 1] == "scale=852:480" and "-threads" not in cmd and runs[0]["low"] is False


def test_hwaccel_and_fallback(tmp_path, runs):
    r = _rec(tmp_path, preview_hwaccel="cuda")
    render.render_preview(r, {"id": "c01", "start": 100.0, "end": 160.0}, force=True)
    cmd = runs[0]["cmd"]
    i = cmd.index("-i")
    assert cmd[i - 4:i] == ["-threads", "4", "-hwaccel", "cuda"]
    runs.clear()
    runs.fake.fail_hw = True
    logs = []
    render._encode(r.cfg, lambda video: ["ffmpeg", "-ss", "1", "-i", str(r.src), "-i", "card.png", *video, "out.mp4"],
                   preview=True, srcs=[r.src], log=logs.append)
    assert len(runs) == 2 and "-hwaccel" in runs[0]["cmd"] and "-hwaccel" not in runs[1]["cmd"]
    assert runs[1]["cmd"].index("card.png") - runs[1]["cmd"].index(str(r.src)) == 2  # 卡片图前面不加解码参数
    assert any("显卡解码（cuda）失败" in x and "改用 CPU 解码" in x for x in logs)


def test_final_render_untouched(tmp_path, runs):
    """正式出片不限线程、不降优先级、不用显卡解码。"""
    r = _rec(tmp_path, preview_hwaccel="cuda")
    render._encode(r.cfg, lambda video: ["ffmpeg", "-i", str(r.src), *video, "out.mp4"], preview=False, srcs=[r.src])
    cmd = runs[0]["cmd"]
    assert "-hwaccel" not in cmd and "-threads" not in cmd and runs[0]["low"] is False


def test_low_priority():
    cmd, extra = media.low_priority(["ffmpeg", "-version"])
    if os.name == "nt":
        assert cmd == ["ffmpeg", "-version"] and extra == {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS}
    else:
        assert cmd[-2:] == ["ffmpeg", "-version"] and extra == {}


def test_setup_save_preview(tmp_path):
    from asoul_cut import setup
    from asoul_cut.config import load_config

    f = tmp_path / "config.toml"
    f.write_text("[render]\ncq = 21  # 画质\n", encoding="utf-8")
    cfg = load_config(str(f))
    msg = setup.save_preview(cfg, 30, 2, True, "auto")
    assert "2 个线程" in msg and "显卡解码 auto" in msg
    assert render.preview_opts(cfg) == {"fps": 30, "threads": 2, "low": True, "hwaccel": "auto"}
    text = f.read_text(encoding="utf-8")
    assert "# 画质" in text and 'preview_hwaccel = "auto"' in text
    with pytest.raises(RuntimeError):
        setup.save_preview(cfg, 30, 2, True, "vulkan9")
    st = setup.preview_status(cfg)
    assert st["threads"] == 2 and [h["value"] for h in st["hwaccels"]][:2] == ["", "auto"]
