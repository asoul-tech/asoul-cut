"""原片帧率太低（电台场 5 帧）时成片提到 30 帧。"""

import subprocess

import pytest
from test_cut import _cfg, _rec

from asoul_cut import media, render, store
from asoul_cut.session import load_json, save_json

SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句"}, {"s": 2.2, "e": 3.0, "t": "第二句"}]


def _fake_ffmpeg(monkeypatch):
    calls = []

    def run(cmd, cwd=None, quiet=False, low=False):
        calls.append([str(x) for x in cmd])
        if cwd is not None:
            (cwd / cmd[-1]).write_bytes(b"mp4")
        else:
            open(cmd[-1], "wb").write(b"mp4")

    monkeypatch.setattr(media, "run", run)
    return calls


def _meta(rec, **kw):
    """rec.meta 每次现读 meta.json：改要写回文件。"""
    save_json(rec.p("meta.json"), {**load_json(rec.p("meta.json")), **kw})


def _arg(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else ""


def test_out_fps():
    class R:
        def __init__(self, fps):
            self.meta = {"fps": fps}

    assert render.out_fps(R(5.0)) == 30 and render.out_fps(R(0)) == 30
    assert render.out_fps(R(25.0)) == 25 and render.out_fps(R(60.0)) == 60  # 正常帧率不动
    assert render.out_fps(R(60.0), 30) == 30 and render.out_fps(R(5.0), 24) == 24


@pytest.mark.parametrize("fps, want", [(5.0, "fps=30"), (60.0, None), (25.0, None)])
def test_single_piece_fps_filter(tmp_path, monkeypatch, fps, want):
    """一段（-vf）：5 帧的原片加 fps=30，在压字幕前面（弹幕 / 字幕按 30 帧画）；正常帧率不加。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved"}])
    _meta(rec, fps=fps)
    calls = _fake_ffmpeg(monkeypatch)
    render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    vf = _arg(calls[-1], "-vf")
    if want:
        assert vf.startswith(want + ",") and vf.index(want) < vf.index("subtitles=")
    else:
        assert "fps=" not in vf


def test_multi_piece_fps(tmp_path, monkeypatch):
    """多段（filter_complex）：每段的 fps= 用 30。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 9.0, "status": "approved",
                                                 "parts": [{"s": 0.5, "e": 3.5}, {"s": 6.0, "e": 9.0}]}])
    _meta(rec, fps=5.0)
    calls = _fake_ffmpeg(monkeypatch)
    render.render_clip(rec, store.get(rec, "c01"), version="nosub", log=lambda s: None)
    graph = _arg(calls[-1], "-filter_complex")
    assert "fps=30," in graph and "fps=5," not in graph


def test_real_ffmpeg_5fps_to_30(tmp_path):
    """真跑 ffmpeg：5 帧的小视频出片后是 30 帧。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    cfg = _cfg(tmp_path)
    cfg["render"].update(max_height=180, cq=35, video_codec="libx264")
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 2.5, "status": "approved"}])
    _meta(rec, width=320, height=180, fps=5.0, duration=3.0)
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=5:d=3",
                    "-f", "lavfi", "-i", "sine=f=440:d=3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(rec.src)], check=True)
    out = render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    rate = subprocess.run([media.ffprobe({"paths": {}}), "-v", "error", "-select_streams", "v:0", "-show_entries",
                           "stream=avg_frame_rate", "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout.strip()
    n, d = rate.split("/")
    assert float(n) / float(d) == pytest.approx(30, abs=0.5)
