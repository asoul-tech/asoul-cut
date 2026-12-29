"""跟直播时第一批候选出来之前，审核页面的场次下拉框里就有这一场。"""

from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut.review.server import create_app
from asoul_cut.session import save_json


def test_live_stream_listed_before_candidates(tmp_path):
    """跟直播时第一批候选出来之前，场次下拉框里就有这一场（写直播中）；跟完了却没候选的（出错停了）照旧不列。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=None)
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "running"})
    client = TestClient(create_app(cfg))
    recs = client.get("/api/recs").json()
    assert [(x["id"], x["total"], x["live"], x["partial"]) for x in recs] == [(R2, 0, True, True)]
    d = client.get(f"/api/streams/{R2}").json()
    assert d["candidates"] == [] and d["partial"] is True and d["parts"][0]["rid"] == R2
    # 刚开始跟、第一块还没转写完（还没有 transcript.json）：转写给空的，不报 500
    rec.p("transcript.json").unlink()
    r = client.get(f"/api/recs/{R2}/transcript?t0=0&t1=60")
    assert r.status_code == 200 and r.json() == []
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    assert client.get("/api/recs").json() == []


def test_live_part_duration_grows(tmp_path, monkeypatch):
    """正在录的文件：/api/streams 给页面的时长按文件现在录到哪里（meta.json 里是开始跟随时探测的几秒），
    不然页面新建片段说「超出了录播文件的结尾」。"""
    from asoul_cut import media

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=9.668, cands=[])
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "running"})
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": 3600.3})
    client = TestClient(create_app(cfg))
    assert client.get(f"/api/streams/{R2}").json()["parts"][0]["duration"] == 3600.3
    c = client.post(f"/api/recs/{R2}/cands", json={"start": 2465.0, "end": 2557.0}).json()
    assert (c["start"], c["end"]) == (2465.0, 2557.0)
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})  # 跟完了：用 meta 里的，不再探测
    assert client.get(f"/api/streams/{R2}").json()["parts"][0]["duration"] == 9.668
