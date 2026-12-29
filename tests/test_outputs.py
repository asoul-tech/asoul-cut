"""出片记录：每次出片新记一条、旧成片不覆盖；老的 clip*.mp4 算成记录；改了弹幕设置再出两条都在；删记录连文件一起删；
弹幕版可调的几项（弹幕区大小、滚动弹幕开关、时间偏移、滚动速度、不透明度、字号、同屏条数）。"""

import io
import subprocess

import numpy as np
import pytest
from PIL import Image
from test_cut import _cfg, _rec
from test_danmaku_render import _d, _fake_ffmpeg, _sc_el, _setup

from asoul_cut import danmaku_render, follow, media, pipeline, render, store
from asoul_cut.session import load_json, save_json

SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句"}, {"s": 2.2, "e": 3.0, "t": "第二句"}]


def test_old_files_become_records_and_new_renders_keep_them(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved"}])
    calls = _fake_ffmpeg(monkeypatch)
    # 老版本出的：clip.mp4（renders 里有记录）+ clip_nosub.mp4（没有记录，按文件时间算）
    rec.p("clips", "c01", "clip_nosub.mp4").write_bytes(b"old-nosub")
    import os
    os.utime(rec.p("clips", "c01", "clip_nosub.mp4"), (500, 500))
    rec.p("clips", "c01", "clip.mp4").write_bytes(b"old-sub")
    rec.p("clips", "c01", "clip.srt").write_text("1\n", encoding="utf-8")
    store.update(rec, "c01", lambda x: x.update(renders={"sub": {"file": "clips/c01/clip.mp4", "at": 1000.0, "subs": "abc"}}))
    outs = render.outputs(rec, store.get(rec, "c01"))
    assert [(o["id"], o["n"], o["version"], o["legacy"]) for o in outs] == [("nosub", 1, "nosub", True), ("sub", 2, "sub", True)]
    assert render.latest_output(rec, store.get(rec, "c01"))["id"] == "sub"
    rows = {r["id"]: r for r in render.output_rows(rec, store.get(rec, "c01"))}
    assert rows["sub"]["stale"] is True and rows["sub"]["srt"] == "clips/c01/clip.srt"  # 老记录的字幕指纹和现在不一样
    assert "cards_stale" not in rows["nosub"]  # 没记录过的老文件不乱报

    # 没 --force：这一版已经有了（老记录没记设置，算一样）就不重出
    assert render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None).name == "clip.mp4" and not calls
    # 重新出字幕版：新文件 clip_3.mp4，老的两条都在；记录写进候选
    o = render.render_output(rec, store.get(rec, "c01"), version="sub", force=True, log=lambda s: None)
    assert (o["id"], o["n"], o["path"].name) == ("o3", 3, "clip_3.mp4") and calls[-1][-1] == "clip_3.mp4"
    assert rec.p("clips", "c01", "clip.mp4").read_bytes() == b"old-sub" and rec.p("clips", "c01", "clip_3.srt").exists()
    c = store.get(rec, "c01")
    assert [x["id"] for x in c["outputs"]] == ["nosub", "sub", "o3"] and c["out_seq"] == 3
    assert c["renders"]["sub"]["file"] == "clips/c01/clip_3.mp4" and o["params"] == {"sub_style": "嘉然", "sc_card": False}
    vs = {v["key"]: v for v in render.versions(rec, c)}
    assert vs["sub"]["output"] == "o3" and vs["sub"]["count"] == 2 and vs["sub"]["stale"] is False and vs["nosub"]["count"] == 1
    # 换了字幕样式：设置变了，没 --force 也出新的一条
    store.update(rec, "c01", lambda x: x.update(sub_style="乃琳"))
    o4 = render.render_output(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    assert o4["path"].name == "clip_4.mp4" and o4["params"]["sub_style"] == "乃琳"
    assert render.render_output(rec, store.get(rec, "c01"), version="sub", log=lambda s: None).get("reused")

    # 清单指向这次出的那一条；删掉它：文件一起删、清单改指剩下最近的、序号不再用
    m = pipeline.write_manifest(rec, store.get(rec, "c01"), log=lambda s: None, output="o4")
    assert (m["output"], m["version"]) == ("o4", "sub") and m["video"].endswith("clip_4.mp4") and m["subtitle"].endswith("clip_4.srt")
    pipeline.delete_output(rec, "c01", "o4", log=lambda s: None)
    assert not any(f.name.startswith("clip_4") for f in rec.p("clips", "c01", "x").parent.iterdir())
    m = load_json(rec.p("clips", "c01", "info.json"))
    assert m["output"] == "o3" and m["video"].endswith("clip_3.mp4")
    c = store.get(rec, "c01")
    assert [x["id"] for x in c["outputs"]] == ["nosub", "sub", "o3"] and c["renders"]["sub"]["id"] == "o3"
    assert render.render_output(rec, c, version="nosub", force=True, log=lambda s: None)["id"] == "o5"
    # 删老记录（老文件名）：之后第一次出这一版又能用回老名字，但记录号是新的
    pipeline.delete_output(rec, "c01", "nosub", log=lambda s: None)
    pipeline.delete_output(rec, "c01", "o5", log=lambda s: None)
    o6 = render.render_output(rec, store.get(rec, "c01"), version="nosub", log=lambda s: None)
    assert (o6["id"], o6["path"].name) == ("o6", "clip_nosub.mp4")
    with pytest.raises(KeyError):
        render.delete_output(rec, "c01", "o5")


def test_live_mode_keeps_outputs(tmp_path):
    """实时模式重算候选：出片记录、弹幕设置跟着审核结果一起留着。"""
    cfg = _cfg(tmp_path)
    old = {"id": "c01", "start": 10.0, "end": 40.0, "status": "approved", "outputs": [{"id": "o1", "n": 1, "version": "sub",
           "file": "clips/c01/clip.mp4"}], "out_seq": 1, "renders": {"sub": {"id": "o1"}}, "dm_opts": {"area": 0.3}}
    rec = _rec(tmp_path, cfg, cands=[old])
    follow.publish(rec, [{"start": 11.0, "end": 41.0, "title": "新算的", "status": "pending"}], partial=True)
    c = store.get(rec, "c01")
    assert c["outputs"][0]["id"] == "o1" and c["out_seq"] == 1 and c["dm_opts"] == {"area": 0.3} and c["status"] == "approved"


def test_real_ffmpeg_two_danmaku_outputs(tmp_path):
    """真跑 ffmpeg（合成 4 秒视频、CPU 编码）：同一条候选出两次弹幕版（第一次勾了「这段时间发出的」SC；第二次「SC：不贴」、弹幕区改小），
    两个文件都在、画面不一样。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    els = [_d(0.5, "测试弹幕测试弹幕"), _sc_el(1.0, "观众", 1000, "今天的歌好好听")]
    cfg, rec = _setup(tmp_path, els, segs=[{"s": 0.2, "e": 3.8, "t": "底部的字幕"}])
    cfg["render"].update(max_height=360, cq=35)
    cfg["render"]["finish"]["sc"] = True  # 这里测贴 SC 卡片：全局默认不贴，打开
    save_json(rec.p("meta.json"), {**rec.meta, "width": 640, "height": 360, "fps": 25.0, "duration": 4.0})
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=25:d=4",
                    "-f", "lavfi", "-i", "sine=f=440:d=4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(rec.src)], check=True)
    store.save(rec, {"candidates": [{"id": "c01", "start": 0.0, "end": 4.0, "status": "approved", "sc_sent": True,
                                     "dm_opts": {"offset": 0}}]})
    a = render.render_clip(rec, store.get(rec, "c01"), version="danmaku", log=lambda s: None)
    store.update(rec, "c01", lambda x: x.update(dm_opts={"offset": 0, "area": 0.2}))
    b = render.render_clip(rec, store.get(rec, "c01"), version="danmaku", log=lambda s: None, sc_on=False)
    assert a.name == "clip_danmaku.mp4" and b.name == "clip_danmaku_2.mp4" and a.exists() and b.exists()
    assert [o["id"] for o in store.get(rec, "c01")["outputs"]] == ["o1", "o2"]

    def frame(f, t):
        png = subprocess.run([ff, "-v", "error", "-ss", str(t), "-i", str(f), "-frames:v", "1", "-f", "image2pipe",
                              "-vcodec", "png", "-"], capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(png)).convert("RGB")

    cw, x, y0, _ = danmaku_render.panel(640, 360, danmaku_render.settings(cfg))
    card = (x + cw // 2, y0 + 8)  # 默认设置下 SC 卡片（1000 档浅红底）的位置
    fa, fb = frame(a, 2.5), frame(b, 2.5)
    assert fa.getpixel(card)[0] > 200 and sum(fb.getpixel(card)) < 60  # 第二条没贴 SC

    def bright(im, box):
        return int((np.asarray(im.crop(box), dtype=int).sum(axis=2) > 600).sum())

    assert bright(fb, (0, 0, 640, int(360 * 0.2))) > 20  # 弹幕还在（在上面 20% 里）
