"""使用说明书页面：/manual 打开 docs/manual/index.html，图片只给 images/ 里的。"""

import copy

from fastapi.testclient import TestClient

from asoul_cut.config import DEFAULTS
from asoul_cut.review import server


def _client(tmp_path, monkeypatch):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(server, "MANUAL", tmp_path / "manual")
    return TestClient(server.create_app(cfg))


def test_manual_page_and_images(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    assert c.get("/manual/").status_code == 404
    (tmp_path / "manual" / "images").mkdir(parents=True)
    (tmp_path / "manual" / "index.html").write_text("<h1>使用说明书</h1>", encoding="utf-8")
    (tmp_path / "manual" / "images" / "a.jpg").write_bytes(b"jpg")
    assert "使用说明书" in c.get("/manual").text
    assert c.get("/manual/images/a.jpg").content == b"jpg"
    assert c.get("/manual/images/b.jpg").status_code == 404 and c.get("/manual/images/..%5Cindex.html").status_code == 404
