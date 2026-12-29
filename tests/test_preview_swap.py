"""重新截预览写到另一个文件名、截好了再换过去，不把正在放的截坏。"""

from test_cut import _cfg, _rec

from asoul_cut import media, render, store


def _fake_ffmpeg(monkeypatch):
    def run(cmd, cwd=None, quiet=False, low=False):
        open(cmd[-1], "wb").write(b"mp4")

    monkeypatch.setattr(media, "run", run)


def test_preview_alternates_file(tmp_path, monkeypatch):
    """重新截预览写到另一个名字（<cid>.mp4 / <cid>.b.mp4 轮着用），截好删旧的；旧的删不掉（浏览器正读着）不报错。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=[{"id": "c01", "start": 100.0, "end": 160.0, "status": "pending"}])
    _fake_ffmpeg(monkeypatch)
    c = store.get(rec, "c01")
    p1 = render.render_preview(rec, c, force=True)
    assert p1["file"] == "previews/c01.mp4" and rec.p("previews", "c01.mp4").exists()
    c.update(start=80.0)  # 改了起止（往前拉过了留的 15 秒）：旧的没盖住，要重截
    assert not render.preview_ok(rec, c)
    p2 = render.render_preview(rec, c)
    assert p2["file"] == "previews/c01.b.mp4" and p2["offset"] == 65.0
    assert rec.p("previews", "c01.b.mp4").exists() and not rec.p("previews", "c01.mp4").exists()
    assert render.preview_ok(rec, c) and render.render_preview(rec, c) is p2  # 盖住了：不重截
    p3 = render.render_preview(rec, c, force=True)  # 再截轮回第一个名字
    assert p3["file"] == "previews/c01.mp4" and not rec.p("previews", "c01.b.mp4").exists()

    real_unlink = type(rec.work).unlink

    def busy(self, missing_ok=False):
        if self.name == "c01.mp4":
            raise PermissionError("正被另一个进程使用")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(type(rec.work), "unlink", busy)
    p4 = render.render_preview(rec, c, force=True)
    assert p4["file"] == "previews/c01.b.mp4" and rec.p("previews", "c01.mp4").exists()
