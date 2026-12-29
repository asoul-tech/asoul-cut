"""审核页面左边片段列表的北京时间。"""

import pytest

from asoul_cut.session import save_json


def test_streams_give_abs_start(tmp_path):
    """左边列表的北京时间：/api/streams 每个文件给开始录制的绝对时间（XML 里带时区的 start_time）。"""
    from datetime import datetime, timezone

    from fastapi.testclient import TestClient
    from test_cut import R2, _cfg, _rec

    from asoul_cut.review.server import create_app
    from asoul_cut.session import load_json

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=[{"id": "c01", "start": 10, "end": 20, "title": "t", "status": "pending"}])
    m = load_json(rec.work / "meta.json")
    m["record_info"]["start_time"] = "2026-10-04T20:33:26.1234567+08:00"  # 录播姬写 7 位小数
    save_json(rec.work / "meta.json", m)
    d = TestClient(create_app(cfg)).get(f"/api/streams/{R2}").json()
    want = datetime(2026, 10, 4, 12, 33, 26, 123456, tzinfo=timezone.utc).timestamp()
    assert d["parts"][0]["abs_start"] == pytest.approx(want, abs=1e-3)
