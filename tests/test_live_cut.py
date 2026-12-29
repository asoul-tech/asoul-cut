"""直播中边看边切、动态调整片段范围：

- 「切刚才的」：在正在录的文件上从录到的最新处往前切 N 秒（/api/streams/{rid}/live_cut）
- 审核页面直接播原片（/api/recs/{rid}/media 按扩展名给类型、带 Range）、现问录到哪 / 转写到哪（/api/recs/{rid}/live），
  场次信息里每个文件带 following / covered / src
- 转写还没跟上就出片：任务日志里提醒那段没字幕
"""

import time

from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import follow, media, pipeline, store
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json


def _live(tmp_path, monkeypatch, dur=3600.3, covered=3300.0, cands=None):
    """正在跟直播的录播：meta 里是开始跟随时探测的几秒，文件现在录到 dur 秒，转写跟到 covered 秒。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=9.6, cands=cands if cands is not None else [])
    rec.src.write_bytes(b"FLV" + bytes(997))
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "running"})
    save_json(rec.p("transcript.json"), {"partial": True, "covered": covered, "segments": [
        {"s": covered - 5, "e": covered - 1, "t": "最后一句"}]})
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": dur})
    return cfg, rec


def _until(fn, sec=5.0):
    end = time.time() + sec
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_live_cut_from_edge(tmp_path, monkeypatch):
    cfg, rec = _live(tmp_path, monkeypatch, cands=[{"id": "c03", "start": 100.0, "end": 130.0, "title": "AI 的", "status": "pending"}])
    client = TestClient(create_app(cfg))
    c = client.post(f"/api/streams/{R2}/live_cut", json={"back": 120}).json()
    # 接着最大编号往后编；从录到的最新处往前 120 秒切到最新处；人工添加、记下是直播中切的
    assert c["id"] == "c04" and c["key"] == f"{R2}/c04" and c["rid"] == R2
    assert (c["start"], c["end"]) == (3480.3, 3600.3) and c["short"] == 0
    assert c["source"] == "manual" and c["status"] == "pending" and c["title"].startswith("直播中切的 ")
    assert c["live_cut"]["edge"] == 3600.3 and c["live_cut"]["back"] == 120
    assert store.get(rec, "c04")["live_cut"]["edge"] == 3600.3
    # 文件才录了 40 秒（断流重连新开的）：从文件开头切，告诉页面少切了多少
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": 40.0})
    c = client.post(f"/api/streams/{R2}/live_cut", json={"back": 60, "title": "  打电话  "}).json()
    assert (c["start"], c["end"], c["short"], c["title"]) == (0.0, 40.0, 20.0, "打电话")
    # 刚开始录、还不到 3 秒：不切（meta 里是开始跟随时探测的）
    save_json(rec.p("meta.json"), {**load_json(rec.p("meta.json")), "duration": 1.2})
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": 2.0})
    r = client.post(f"/api/streams/{R2}/live_cut", json={"back": 60})
    assert r.status_code == 400 and "才录了" in r.json()["detail"]
    # 下播了（跟完了）：没有正在录的文件
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    r = client.post(f"/api/streams/{R2}/live_cut", json={"back": 60})
    assert r.status_code == 400 and "新建片段" in r.json()["detail"]


def test_live_state_and_stream_parts(tmp_path, monkeypatch):
    cfg, rec = _live(tmp_path, monkeypatch)
    client = TestClient(create_app(cfg))
    assert client.get(f"/api/recs/{R2}/live").json() == {"following": True, "duration": 3600.3, "covered": 3300.0, "rush": None}
    d = client.get(f"/api/streams/{R2}").json()
    p = d["parts"][0]
    assert p["following"] is True and p["covered"] == 3300.0 and p["duration"] == 3600.3 and p["src"] == "flv"
    assert d["live_chunk"] == cfg["asr"]["volcengine"]["live_chunk_sec"]
    # 转写又跟上一块：按修改时间重新读
    time.sleep(0.02)
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 3600.0, "segments": []})
    assert client.get(f"/api/recs/{R2}/live").json()["covered"] == 3600.0
    # 跟完了：不再说转写到哪（整个文件都转写过），录播文件不在了页面只放预览
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    assert client.get(f"/api/recs/{R2}/live").json() == {"following": False, "duration": 9.6, "covered": None, "rush": None}
    rec.src.unlink()
    p = client.get(f"/api/streams/{R2}").json()["parts"][0]
    assert p["following"] is False and p["covered"] is None and p["src"] == ""


def test_media_type_and_range(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=[])
    rec.src.write_bytes(bytes(range(256)) * 4)
    client = TestClient(create_app(cfg))
    r = client.get(f"/api/recs/{R2}/media", headers={"Range": "bytes=0-"})
    # 第一次请求也带 Range（mpegts.js 的 rangeLoadZeroStart）：按打开时的长度发，文件后来变长也不会多发
    assert r.status_code == 206 and r.headers["content-type"] == "video/x-flv" and len(r.content) == 1024
    assert r.headers["content-range"] == "bytes 0-1023/1024" and r.headers["cache-control"] == "no-store"
    r = client.get(f"/api/recs/{R2}/media", headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.content == (bytes(range(256)) * 4)[1000:]
    # 别人发来的 mp4：浏览器自己播
    mp4 = tmp_path / "别人发来的.mp4"
    mp4.write_bytes(b"x" * 10)
    meta = load_json(rec.p("meta.json"))
    save_json(rec.p("meta.json"), {**meta, "source": str(mp4)})
    assert client.get(f"/api/recs/{R2}/media").headers["content-type"] == "video/mp4"
    assert client.get(f"/api/streams/{R2}").json()["parts"][0]["src"] == "native"


def test_finish_warns_untranscribed(tmp_path, monkeypatch):
    """直播中切的、结尾还没转写就出片：任务日志里提醒那段没字幕、起标题看不到；跟上了就不提醒。"""
    cfg, rec = _live(tmp_path, monkeypatch, cands=[{"id": "c01", "start": 3250.0, "end": 3400.0, "title": "切的",
                                                   "status": "approved", "source": "manual"}])
    monkeypatch.setattr(pipeline, "finish_clip", lambda r, cid, **kw: {})
    client = TestClient(create_app(cfg))

    def run():
        job = client.post(f"/api/recs/{R2}/cands/c01/finish", params={"version": "nosub"}).json()
        assert _until(lambda: any(j["key"] == job["key"] and j["state"] == "done" for j in client.get("/api/jobs").json()))
        return " ".join(next(x for x in client.get("/api/jobs").json() if x["key"] == job["key"])["log"])

    assert "100 秒转写还没跟上" in run()
    time.sleep(0.02)
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 3500.0, "segments": []})
    assert "还没跟上" not in run()


def test_publish_keeps_live_cut_and_manual(tmp_path):
    """跟直播重算候选：直播中手动切的留着（没审过的也留）；AI 也挑中了同一段的另算一条，不顶掉手动切的
    。"""
    cfg = _cfg(tmp_path)
    mark = {"at": 1.0, "edge": 260.0, "back": 60}
    rec = _rec(tmp_path, cfg, cands=[
        {"id": "c01", "start": 200.0, "end": 260.0, "title": "直播中切的 20:31", "status": "approved", "source": "manual", "live_cut": mark},
        {"id": "c02", "start": 500.0, "end": 560.0, "title": "直播中切的 20:36", "status": "pending", "source": "manual", "live_cut": mark}])
    follow.publish(rec, [{"start": 205.0, "end": 250.0, "title": "AI 也挑中了", "source": "llm"}], partial=True)
    got = {c["id"]: c for c in store.load(rec)["candidates"]}
    assert set(got) == {"c01", "c02", "c03"}
    assert got["c01"]["live_cut"] == mark and got["c01"]["status"] == "approved" and (got["c01"]["start"], got["c01"]["end"]) == (200.0, 260.0)
    assert got["c01"]["source"] == "manual" and got["c01"]["title"] == "直播中切的 20:31"
    assert got["c02"]["source"] == "manual" and got["c02"]["live_cut"] == mark
    assert got["c03"]["title"] == "AI 也挑中了" and got["c03"]["status"] == "pending" and "live_cut" not in got["c03"]
