"""剪点落在句间停顿里、剪点外只露一点的句子不上字幕、成片两头淡入淡出、统一音量。"""

import copy
import shutil
import subprocess

import pytest

from asoul_cut import cut, media, render
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, save_json
from asoul_cut.transcript import GUARD, heard, lead_in, tail_out

SEGS = [
    {"s": 0.0, "e": 2.0, "t": "第一句"},
    {"s": 2.3, "e": 5.0, "t": "第二句"},     # 前面停 0.3 秒
    {"s": 5.05, "e": 8.0, "t": "第三句"},    # 前面停 0.05 秒
    {"s": 7.5, "e": 10.0, "t": "抢话"},      # 和第三句重叠
    {"s": 14.0, "e": 15.0, "t": "隔得远"},
]


def test_lead_in_stays_in_gap():
    assert lead_in(SEGS, 0, 0.8) == 0.0                                   # 前面没有句子：补满（不小于 0）
    assert lead_in(SEGS, 1, 0.8) == pytest.approx(2.0 + GUARD)            # 停顿 0.3 秒：离上一句 GUARD
    assert lead_in(SEGS, 2, 0.8) == pytest.approx(5.025)                  # 停顿太短：正中间
    assert lead_in(SEGS, 3, 0.8) == pytest.approx(7.5)                    # 重叠：就从这句开头
    assert lead_in(SEGS, 4, 0.8) == pytest.approx(13.2)                   # 停顿够长：照常补 0.8


def test_tail_out_stays_in_gap():
    assert tail_out(SEGS, 0, 1.2) == pytest.approx(2.3 - GUARD)
    assert tail_out(SEGS, 1, 1.2) == pytest.approx(5.025)
    assert tail_out(SEGS, 2, 1.2) == pytest.approx(8.0)                   # 后面那句已经开始了（重叠）：就在这句结尾
    assert tail_out(SEGS, 3, 1.2) == pytest.approx(11.2)
    assert tail_out(SEGS, 4, 1.2, duration=15.5) == pytest.approx(15.5)   # 不超过录播长度


def test_heard():
    s = {"s": 10.0, "e": 13.0}
    assert not heard(s, 12.8, 20)          # 只露出 0.2 秒（剪点切进去的半个字）
    assert heard(s, 12.5, 20)              # 0.5 秒
    assert heard({"s": 10.0, "e": 10.3}, 0, 20)   # 短句整句都在里面
    assert not heard(s, 13.0, 20)


def _rec(tmp_path, segs, acodec="aac") -> Recording:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["subtitle"]["lyrics"] = False
    w = tmp_path / "work" / "1-20261105-200000"
    w.mkdir(parents=True)
    save_json(w / "meta.json", {"duration": 60.0, "width": 320, "height": 180, "fps": 30.0, "acodec": acodec,
                                "source": str(tmp_path / "a.flv"), "record_info": {"roomid": "1", "name": "测试"}})
    save_json(w / "transcript.json", {"segments": segs})
    return Recording(src=tmp_path / "a.flv", work=w, cfg=cfg)


def test_segments_drop_barely_heard(tmp_path):
    """人拉的出点切进了下一句开头 0.2 秒：那句不上字幕（原来会在结尾闪一下）。"""
    rec = _rec(tmp_path, [{"s": 1.0, "e": 4.0, "t": "要的"}, {"s": 4.3, "e": 7.0, "t": "下一句"}])
    pieces, _, _ = cut.layout(rec, {"start": 0.5, "end": 4.5})
    assert [s["t"] for s in cut.segments(pieces, "")] == ["要的"]
    pieces, _, _ = cut.layout(rec, {"start": 0.5, "end": 5.5})
    assert [s["t"] for s in cut.segments(pieces, "")] == ["要的", "下一句"]


def test_audio_fades_in_graph(tmp_path):
    rec = _rec(tmp_path, [])
    c = {"start": 10, "end": 30, "parts": [{"s": 10, "e": 20}, {"s": 25, "e": 30}], "transition": {"type": "none"}}
    pieces, kind, T = cut.layout(rec, c)
    _, graph = cut.filter_graph(pieces, kind, T, (320, 180), 30, None, audio_post="volume=+3.0dB")
    # 硬切：每段两头都淡；音画同一个 concat；统一音量接在拼好以后
    assert graph.count("afade=t=in") == 2 and graph.count("afade=t=out") == 2
    assert "concat=n=2:v=1:a=1[vc][am]" in graph and "[am]volume=+3.0dB[a]" in graph
    c["transition"] = {"type": "fade", "sec": 0.5}
    _, graph = cut.filter_graph(*cut.layout(rec, c), (320, 180), 30, None)
    # 转场：只淡成片两头，段之间由 acrossfade 接
    assert graph.count("afade=t=in") == 1 and graph.count("afade=t=out") == 1 and "acrossfade=n=2:d=0.500[a]" in graph


def test_loudness_gain():
    r = {"loudness": -16, "true_peak": -1.5, "max_boost": 12}
    m = {"i": -23.0, "tp": -10.0, "lra": 5}
    assert render.loudness_gain(r, m) == 7.0 and render.limiter_for(r, m, 7.0) == ""   # 调到 -16，峰值放得下：不限幅
    m = {"i": -19.9, "tp": -1.1, "lra": 5}                                              # 真实录播：峰值已经快顶到头
    assert render.loudness_gain(r, m) == 3.9 and render.limiter_for(r, m, 3.9).startswith("alimiter=limit=0.7943:")
    m = {"i": -30.0, "tp": -1.0, "lra": 5}
    assert render.loudness_gain(r, m) == 5.5          # 要调 14 dB，可尖峰最多压 6 dB：少调一点
    assert render.loudness_gain(r, {"i": -40.0, "tp": -30.0, "lra": 5}) == 12.0    # 最多调大 12 dB
    assert render.loudness_gain(r, {"i": -10.0, "tp": -0.5, "lra": 5}) == -6.0     # 太响：调小


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="没有 ffmpeg")
def test_measure_and_render_loudness(tmp_path):
    """真跑 ffmpeg：合成一段 -26 LUFS 左右的正弦波视频，量出响度、出片时调到 -16 附近。"""
    src = tmp_path / "a.flv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30:d=12",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=12", "-af", "volume=-4dB",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(src)], check=True)
    rec = _rec(tmp_path, [{"s": 1.0, "e": 9.0, "t": "测试"}])
    rec.cfg["render"]["video_codec"] = "libx264"
    pieces, kind, T = cut.layout(rec, {"start": 1.0, "end": 9.0})
    m = render.measure_loudness(rec.cfg, pieces, kind, T)
    assert m and -30 < m["i"] < -22
    post, info = render.audio_post(rec.cfg, pieces, kind, T, log=lambda *_: None)
    assert post.startswith("volume=+") and info["to"] == pytest.approx(-16, abs=0.6)
    extra: dict = {}
    out = render._render(rec, {"id": "c01", "start": 1.0, "end": 9.0}, tmp_path, "clip", 180, False, "96k",
                         subs=False, log=lambda *_: None, extra=extra)
    assert out.exists() and extra["loudness"]["gain"] > 5
    got = render.measure_loudness(rec.cfg, cut.layout(_rec_out(tmp_path, out), {"start": 0, "end": 8})[0], "none", 0)
    assert got and got["i"] == pytest.approx(-16, abs=1.0)


def _rec_out(tmp_path, path) -> Recording:
    cfg = copy.deepcopy(DEFAULTS)
    w = tmp_path / "out_work"
    w.mkdir(exist_ok=True)
    save_json(w / "meta.json", {**media.probe(cfg, path), "source": str(path)})
    return Recording(src=path, work=w, cfg=cfg)
