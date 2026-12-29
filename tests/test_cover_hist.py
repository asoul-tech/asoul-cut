"""封面历史：封面每变一次记一版、留最近用过的 5 版、换回的图一模一样（重新出片清掉候选画面以后也能换回）；
不调模型、不联网。

我也可以同时编辑好封面，然后渲染好了即使给封面刷新了，我也可以回退到之前的某个版本"。"""

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_cover_edit import TITLES, _setup
from test_styles import _app_cfg

from asoul_cut import cover, pipeline, render, store, title


@pytest.fixture(autouse=True)
def _restore_sample(monkeypatch):
    monkeypatch.setattr(cover, "sample_frames", cover.sample_frames)


def _jpg(rec) -> bytes:
    return rec.p("clips", "c01", "cover.jpg").read_bytes()


def _retext(rec, c, text):
    cover.repick(rec, c, text=text)
    c["cover_text"] = text


def _change(rec, why, fn):
    return store.update(rec, "c01", lambda c: cover.changing(rec, c, why, lambda: fn(c)))


def test_history_records_and_restores(tmp_path):
    cfg, rec = _setup(tmp_path)
    first = _jpg(rec)
    # 换画面：改之前那张（_setup 出的，还没记过）先记成「之前的」，再记新的一版
    c = _change(rec, "换画面", lambda c: cover.repick(rec, c, pick=1))
    hs = cover.history(rec, c)
    assert [h["why"] for h in hs] == ["换画面", "之前的"] and hs[0]["current"] and not hs[1]["current"]
    assert _jpg(rec) != first and hs[0]["file"].startswith("clips/c01/cover_hist/")
    c = _change(rec, "改封面字", lambda c: _retext(rec, c, "新的/封面字"))
    assert [h["why"] for h in cover.history(rec, c)] == ["改封面字", "换画面", "之前的"]

    # 换回第一版：图一模一样，画面、封面字也回去了；不另记一版，只挪到最前面
    v1 = cover.history(rec, c)[2]
    c = _change(rec, "换回之前的", lambda c: cover.restore(rec, c, v1["id"]))
    assert _jpg(rec) == first
    hs = cover.history(rec, c)
    assert [h["id"] for h in hs][0] == v1["id"] and hs[0]["current"] and len(hs) == 3
    assert c["cover"]["pick"] == 0 and "cover_text" not in c and c["cover"]["manual"]
    # 换回以后改封面字照这一版的画面画；没经过 changing 的（命令行出的）下次记上，一样的图不再另记
    c = store.update(rec, "c01", lambda c: _retext(rec, c, "再改"))
    assert c["cover"]["pick"] == 0
    c = store.get(rec, "c01")
    assert cover.remember(rec, c, "重画") and not cover.remember(rec, c, "重画")
    with pytest.raises(ValueError, match="没有这一版"):
        cover.restore(rec, c, "v0")


def test_history_keeps_five(tmp_path):
    cfg, rec = _setup(tmp_path)
    for i in range(7):
        _change(rec, f"改{i}", lambda c, i=i: _retext(rec, c, f"第{i}版"))
    hs = cover.history(rec, store.get(rec, "c01"))
    assert cover.HIST_KEEP == 5 and [h["why"] for h in hs] == ["改6", "改5", "改4", "改3", "改2"]
    left = sorted(p.name for p in rec.p("clips", "c01", "cover_hist").glob("*.jpg"))
    assert len(left) == 10  # 每版一张封面 + 一张底下的原图，挤掉的删了
    # 最久没用的先挤掉：换回最老的那版再改一次，被挤掉的是没换回过的
    oldest = hs[-1]["id"]
    _change(rec, "换回之前的", lambda c: cover.restore(rec, c, oldest))
    _change(rec, "改7", lambda c: _retext(rec, c, "第7版"))
    hs = cover.history(rec, store.get(rec, "c01"))
    assert [h["why"] for h in hs] == ["改7", "改2", "改6", "改5", "改4"]


def test_restore_after_resample(tmp_path):
    """重新出片把候选画面清掉重抽了（没人挑过画面）：换回以前那版，底下那张放回去当一张候选画面，之后改字、出片都照它画。"""
    cfg, rec = _setup(tmp_path)
    f0 = rec.p(store.get(rec, "c01")["cover"]["choices"][0]["file"]).read_bytes()
    c = _change(rec, "改封面字", lambda c: _retext(rec, c, "改过的字"))
    v = cover.history(rec, c)[1]
    first = rec.p(v["file"]).read_bytes()
    frames = []
    for i in range(3):
        f = rec.p("clips", "c01", "frames", f"f1_{i + 1:03d}.jpg")
        Image.new("RGB", (320, 180), (200, 30 + 50 * i, 30)).save(f)
        frames.append((f, float(i)))
    cover.sample_frames = lambda rec, c: frames
    c = _change(rec, "重新出片", lambda c: cover.make_cover(rec, c, force=True, resample=True))
    assert rec.p(c["cover"]["choices"][0]["file"]).read_bytes() != f0  # 候选画面换了一批

    c = _change(rec, "换回之前的", lambda c: cover.restore(rec, c, v["id"]))
    cv = c["cover"]
    assert _jpg(rec) == first and rec.p(cv["choices"][cv["pick"]]["file"]).read_bytes() == f0 and cv["manual"]
    assert len(cv["choices"]) == 4 and cv["range"] == cover.range_key(c)
    c = store.update(rec, "c01", lambda c: _retext(rec, c, "再改一次"))
    assert rec.p(c["cover"]["choices"][c["cover"]["pick"]]["file"]).read_bytes() == f0
    c = store.update(rec, "c01", lambda c: cover.make_cover(rec, c, force=True, resample=True))  # 人挑过：重新出片不重抽
    assert rec.p(c["cover"]["choices"][c["cover"]["pick"]]["file"]).read_bytes() == f0


def test_restore_own_background(tmp_path):
    """用的自己的背景图：那张图被删了也能换回（从这一版存的原图放回去，再记回传过的图里）。"""
    import io

    cfg, rec = _setup(tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (1920, 1080), (250, 200, 0)).save(buf, "JPEG")
    jpg, w, h = cover.normalize_bg(cfg, buf.getvalue())
    up = store.update(rec, "c01", lambda c: cover.add_upload(rec, c, jpg, w, h, "黄.jpg"))["cover"]["uploads"][0]
    c = _change(rec, "换背景图", lambda c: cover.repick(rec, c, bg=up["file"]))
    v = cover.history(rec, c)[0]
    want = _jpg(rec)
    c = _change(rec, "换画面", lambda c: cover.repick(rec, c, pick=1))
    c = store.update(rec, "c01", lambda c: cover.drop_upload(rec, c, up["file"]))
    assert not rec.p(up["file"]).exists()
    c = _change(rec, "换回之前的", lambda c: cover.restore(rec, c, v["id"]))
    assert _jpg(rec) == want and rec.p(up["file"]).exists() and cover.bg_now(rec, c)["file"] == up["file"]


def test_finish_keeps_cover_edited_while_rendering(tmp_path, monkeypatch):
    """出片的时候在编辑器里存了封面：出片最后一步拿最新的画，不冲掉；两版都在封面历史里。"""
    cfg, rec = _setup(tmp_path)
    store.update(rec, "c01", lambda c: c.update(status="approved"))
    monkeypatch.setattr(title, "generate", lambda *a, **kw: dict(TITLES))
    monkeypatch.setattr(pipeline, "draft", lambda rec, c, force=False, log=print: None)

    def render_and_edit(rec, c, force=False, log=print, version=None, sc_on=True):
        x = store.get(rec, "c01")  # 渲染那几十秒里，审核页面那边存了编辑器
        layers = cover.editor_state(rec, x)["layers"]
        layers[0] = {**layers[0], "x": 300, "size": 140}
        with cover.locked(rec, "c01"):
            store.update(rec, "c01", lambda x: cover.changing(rec, x, "编辑器", lambda: cover.save_edit(rec, x, layers)))
        return {"id": "o1", "n": 1, "version": version, "file": "clips/c01/clip_nosub.mp4",
                "path": rec.p("clips", "c01", "clip_nosub.mp4")}

    monkeypatch.setattr(render, "render_output", render_and_edit)
    pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None, version="nosub")
    c = store.get(rec, "c01")
    assert c["cover"]["edit"]["layers"][0]["size"] == 140 and "pre" not in c["cover"]
    assert "编辑器" in [h["why"] for h in cover.history(rec, c)]

