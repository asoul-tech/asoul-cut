"""片尾：出片时在成片最后接一段自己的视频。
全局 [render] outro（设置页「出片默认」，默认不加），每条候选单独选的 outro（"" = 不加，没写 = 跟全局）；
片尾在字幕、弹幕、卡片都压好以后接上；选了的片尾文件没了出片报错。"""

import re
import subprocess

import pytest
from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import media, outro, render, store
from asoul_cut import setup as setupmod
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json

SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句"}]


def _ff():
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
        return ff
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")


def _setup(tmp_path, cands=None):
    cfg = _cfg(tmp_path)
    cfg["render"]["outro_dir"] = str(tmp_path / "outros")
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=cands or [{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved"}])
    return cfg, rec


def _fake_outro(cfg, name="片尾.mp4", audio=True, dur=4.0):
    """片尾文件夹里放一个假文件，ffprobe 的结果换成假的（不跑 ffmpeg 的用例）。"""
    d = outro.ensure_dir(cfg)
    f = d / name
    f.write_bytes(b"x" * 100)
    st = f.stat()
    outro._info_cache[(str(f), st.st_size, st.st_mtime_ns)] = {"duration": dur, "width": 1280, "height": 720, "audio": audio}
    return f


def _fake_run(monkeypatch):
    calls = []

    def run(cmd, cwd=None, quiet=False, low=False):
        calls.append([str(x) for x in cmd])
        (cwd / cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(media, "run", run)
    return calls


def _arg(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else ""


def test_choice_and_params(tmp_path):
    cfg, rec = _setup(tmp_path)
    c = store.get(rec, "c01")
    # 默认不加：出片设置里不记（老记录的设置不变）
    assert outro.global_name(cfg) == "" and outro.choice(cfg, c) == "" and outro.for_render(cfg, c) is None
    assert "outro" not in render.render_params(rec, c, "sub")
    f = _fake_outro(cfg)
    cfg["render"]["outro"] = f.name
    assert outro.choice(cfg, c) == f.name
    p = render.render_params(rec, c, "sub")
    assert p["outro"]["name"] == f.name and p["outro"]["sig"]
    assert "片尾 片尾.mp4" in render.params_text({"params": p})
    assert render.render_params(rec, c, "nosub")["outro"] == p["outro"]  # 四种版本都接
    # 这一条单独选「不加」/ 别的
    assert outro.choice(cfg, {"outro": ""}) == "" and outro.choice(cfg, {"outro": "b.mp4"}) == "b.mp4"
    # 换了同名的片尾文件也算设置变了
    f.write_bytes(b"y" * 200)
    assert render.render_params(rec, c, "sub")["outro"]["sig"] != p["outro"]["sig"]


def test_check_name(tmp_path):
    cfg, _ = _setup(tmp_path)
    _fake_outro(cfg)
    assert outro.check_name(cfg, "") == "" and outro.check_name(cfg, " 片尾.mp4 ") == "片尾.mp4"
    for bad in ("没有.mp4", "../片尾.mp4", "a/片尾.mp4"):
        with pytest.raises(ValueError):
            outro.check_name(cfg, bad)
    assert outro.safe_name("C:\\Users\\x\\我的 片尾.MP4") == "我的 片尾.MP4"
    assert outro.safe_name('a:b?.mp4') == "a_b_.mp4"
    with pytest.raises(ValueError):
        outro.safe_name("封面.jpg")


def test_render_cmd_single_piece(tmp_path, monkeypatch):
    """一段的也走 filter_complex：压好字幕再接片尾，片尾是最后一个输入；没片尾时和原来一样用 -vf。"""
    cfg, rec = _setup(tmp_path)
    calls = _fake_run(monkeypatch)
    render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    assert "-vf" in calls[-1] and "-filter_complex" not in calls[-1]  # 不接片尾：一字不差走原来的路
    f = _fake_outro(cfg)
    cfg["render"]["outro"] = f.name
    logs = []
    o = render.render_output(rec, store.get(rec, "c01"), version="sub", log=logs.append)
    cmd = calls[-1]
    g = _arg(cmd, "-filter_complex")
    assert cmd[cmd.index(str(f)) - 1] == "-i" and cmd.count("-i") == 2
    assert "subtitles=" in g and g.index("subtitles=") < g.index("[ov]")  # 字幕压在正片上，不压片尾
    assert "[1:v:0]setpts=PTS-STARTPTS,fps=60,scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080" in g
    assert "[1:a:0]aresample=48000" in g
    assert g.endswith("[vmain][amain][ov][oa]concat=n=2:v=1:a=1[v][a]")
    assert _arg(cmd, "-map") == "[v]" and any("最后接片尾" in x for x in logs)
    assert o["params"]["outro"]["name"] == f.name
    # 设置一样不重出；单独选「不加」就是新的设置
    assert render.render_output(rec, store.get(rec, "c01"), version="sub", log=lambda s: None).get("reused")
    store.update(rec, "c01", lambda c: c.update(outro=""))
    n = len(calls)
    o2 = render.render_output(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    assert len(calls) == n + 1 and "outro" not in o2["params"] and "-vf" in calls[-1]


def test_render_cmd_multi_with_cards_no_audio(tmp_path, monkeypatch):
    """多段 + SC 卡片：片尾的输入序号排在卡片后面；片尾没有声音补静音。"""
    cfg, rec = _setup(tmp_path, [{"id": "c01", "start": 0.5, "end": 9.0, "status": "approved",
                                  "parts": [{"s": 0.5, "e": 3.5}, {"s": 6.0, "e": 9.0}]}])
    f = _fake_outro(cfg, audio=False, dur=2.5)
    cfg["render"]["outro"] = f.name
    monkeypatch.setattr(render.sc, "card_on", lambda cfg, c: True)
    monkeypatch.setattr(render.sc, "overlays", lambda *a, **k: [{"file": "c_sc1.png", "at": 1, "until": 3, "x": 10, "y": 10}])
    calls = _fake_run(monkeypatch)
    render.render_clip(rec, store.get(rec, "c01"), version="nosub", sc_on=True, log=lambda s: None)
    cmd = calls[-1]
    g = _arg(cmd, "-filter_complex")
    ins = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-i"]
    assert len(ins) == 4 and ins[2] == "c_sc1.png" and ins[3] == str(f)  # 两段录播、卡片，片尾最后
    assert "[3:v:0]setpts" in g and "overlay=" in g
    assert "anullsrc=r=48000:cl=stereo,atrim=duration=2.500" in g
    assert g.endswith("[vmain][amain][ov][oa]concat=n=2:v=1:a=1[v][a]")


def test_missing_outro_errors(tmp_path, monkeypatch):
    """选了的片尾文件没了：出片报错，不悄悄不接。"""
    cfg, rec = _setup(tmp_path)
    cfg["render"]["outro"] = "没了.mp4"
    _fake_run(monkeypatch)
    with pytest.raises(RuntimeError, match="片尾「没了.mp4」找不到了.*出片默认"):
        render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    store.update(rec, "c01", lambda c: c.update(outro="也没了.mp4"))
    with pytest.raises(RuntimeError, match="这一条在审核页面"):
        render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    store.update(rec, "c01", lambda c: c.update(outro=""))  # 这一条选「不加」就能出
    render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)


def test_real_ffmpeg(tmp_path):
    """真跑 ffmpeg：2 秒正片（320x180、5 帧 → 出片 30 帧）接 1 秒竖的、没声音的片尾：3 秒、尺寸跟正片、有声音。"""
    ff = _ff()
    cfg, rec = _setup(tmp_path, [{"id": "c01", "start": 0.5, "end": 2.5, "status": "approved"}])
    cfg["render"].update(max_height=180, cq=35, video_codec="libx264")
    save_json(rec.p("meta.json"), {**load_json(rec.p("meta.json")), "width": 320, "height": 180, "fps": 5.0, "duration": 3.0})
    q = ["-hide_banner", "-loglevel", "error", "-y"]
    subprocess.run([ff, *q, "-f", "lavfi", "-i", "testsrc2=s=320x180:r=5:d=3", "-f", "lavfi", "-i", "sine=f=440:d=3",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(rec.src)], check=True)
    src = tmp_path / "片尾 原.mp4"
    subprocess.run([ff, *q, "-f", "lavfi", "-i", "color=c=red:s=90x160:r=25:d=1", "-c:v", "libx264", "-preset", "ultrafast",
                    str(src)], check=True)
    # 照上传的路子放进片尾文件夹
    tmp = outro.ensure_dir(cfg) / ".up-x.mp4"
    tmp.write_bytes(src.read_bytes())
    got = outro.save(cfg, "片尾 原.mp4", tmp)
    assert got["name"] == "片尾 原.mp4" and not got["audio"] and got["width"] == 90 and not tmp.exists()
    cfg["render"]["outro"] = got["name"]
    out = render.render_clip(rec, store.get(rec, "c01"), version="sub", log=lambda s: None)
    m = media.probe(cfg, out)
    assert m["duration"] == pytest.approx(3.0, abs=0.15)
    assert (m["width"], m["height"]) == (320, 180) and m["acodec"] == "aac"
    assert m["fps"] == pytest.approx(30, abs=0.5)
    # 最后一帧是片尾（红色，两边黑边）：取中间一个像素
    px = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-sseof", "-0.3", "-i", str(out), "-frames:v", "1",
                         "-vf", "crop=2:2:159:89,scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                        capture_output=True, check=True).stdout
    assert px[0] > 150 and px[1] < 80 and px[2] < 80
    # 同名再传一个不覆盖
    tmp.write_bytes(src.read_bytes())
    assert outro.save(cfg, "片尾 原.mp4", tmp)["name"] == "片尾 原 (2).mp4"
    # 不是视频的删掉、报错
    tmp.write_bytes(b"not a video")
    with pytest.raises(ValueError, match="不像是视频"):
        outro.save(cfg, "坏.mp4", tmp)
    assert not tmp.exists() and [x["name"] for x in outro.listing(cfg)] == ["片尾 原 (2).mp4", "片尾 原.mp4"]


def test_api(tmp_path, monkeypatch):
    cfg, rec = _setup(tmp_path, [{"id": "c01", "start": 100, "end": 130, "status": "pending", "title": "t"}])
    f = _fake_outro(cfg)
    client = TestClient(create_app(cfg))
    d = client.get(f"/api/streams/{R2}").json()
    assert d["outro_default"] == "" and d["outros"] == [f.name]
    url = f"/api/recs/{R2}/cands/c01"
    r = client.patch(url, json={"outro": f.name})
    assert r.status_code == 200 and r.json()["outro"] == f.name
    assert client.patch(url, json={"outro": ""}).json()["outro"] == ""  # 这一条不加
    assert client.patch(url, json={"note": "x"}).json()["outro"] == ""  # 改别的不动它
    assert client.patch(url, json={"outro": "没有.mp4"}).status_code == 400
    r = client.patch(url, json={"outro": None})  # 回到跟全局
    assert r.status_code == 200 and "outro" not in r.json() and "outro" not in store.get(rec, "c01")
    # 列表、上传（不是视频的拒掉，临时文件不留）
    assert [x["name"] for x in client.get("/api/outros").json()["files"]] == [f.name]
    monkeypatch.setattr(outro, "info", lambda cfg, p: (_ for _ in ()).throw(ValueError(f"「{p.name}」读不出来，不像是视频文件")))
    r = client.post("/api/outros?name=坏.mp4", content=b"abc")
    assert r.status_code == 400 and "「坏.mp4」" in r.json()["detail"]
    assert client.post("/api/outros?name=图.png", content=b"abc").status_code == 400
    assert [p.name for p in outro.folder(cfg).iterdir()] == [f.name]
    monkeypatch.setattr(outro, "info", lambda cfg, p: {"duration": 3.0, "width": 1920, "height": 1080, "audio": True})
    r = client.post("/api/outros?name=我的片尾.mp4", content=b"video")
    assert r.status_code == 200 and r.json()["file"]["name"] == "我的片尾.mp4"
    assert sorted(x["name"] for x in r.json()["files"]) == sorted([f.name, "我的片尾.mp4"])


def test_setup_save(tmp_path, monkeypatch):
    cfg, _ = _setup(tmp_path)
    f = _fake_outro(cfg)
    conf = tmp_path / "config.toml"
    conf.write_text("", encoding="utf-8")
    monkeypatch.setattr(setupmod, "config_path", lambda c: conf)

    def reload(c):
        m = re.search(r'^outro = "(.*)"', conf.read_text(encoding="utf-8"), re.M)
        if m:
            c["render"]["outro"] = m[1]

    monkeypatch.setattr(setupmod, "reload", reload)
    st = setupmod.finish_status(cfg)
    assert st["outro"] == "" and [x["name"] for x in st["outros"]] == [f.name]
    msg = setupmod.save_finish(cfg, outro=f.name, sc=True)
    assert "最后接上「片尾.mp4」" in msg and outro.global_name(cfg) == f.name
    text = conf.read_text(encoding="utf-8")
    assert text.index("[render]") < text.index("[render.finish]")
    assert "不接片尾" in setupmod.save_finish(cfg, outro="") and outro.global_name(cfg) == ""
    with pytest.raises(RuntimeError, match="没有「没有.mp4」"):
        setupmod.save_finish(cfg, outro="没有.mp4")
