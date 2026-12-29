"""持续切（出点跟着直播走）、原片能播时不在后台整场补预览。

- PUT /api/recs/{rid}/cands/{cid}/live_follow：开了马上延到录到的地方，之后页面拉场次信息（/api/streams、/live）时接着延；
  停的时候停在现在录到的地方；下播了 / 断流以后一直没接上 / 一直没变长 / 点了出片自己停，记下为什么；断流重连（同一场又录了新文件）接到新文件里接着跟
- 页面自动保存发来的出点可能是 20 秒前的：持续切中出点归服务器；人自己改了出点（live_follow false）就不跟了
- 后台整场补预览只在用得上时做：人选了「预览」、浏览器播不了这个文件的原片（POST /api/player）、人点了「截全部预览」，不然只补页面在等的那条；
  处理录播（pipeline.prepare）默认不截预览
"""

import time
from pathlib import Path

from fastapi.testclient import TestClient
from test_cut import R1, R2, _cfg, _rec
from test_live_cut import _live, _until

from asoul_cut import follow, media, pipeline, render, store, stream
from asoul_cut.review import server
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json


def _probe(monkeypatch, dur):
    """正在录的文件现在录到 dur 秒（录播姬每写一批都更新文件头里的时长）。"""
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": dur})


def _end(rec, cid="c01"):
    return store.get(rec, cid)["end"]


def test_follow_extends_and_stop_here(tmp_path, monkeypatch):
    cfg, rec = _live(tmp_path, monkeypatch, dur=3600.0, cands=[
        {"id": "c01", "start": 3500.0, "end": 3560.0, "title": "直播中切的 20:31", "status": "pending", "source": "manual"}])
    client = TestClient(create_app(cfg))
    c = client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True}).json()
    # 开了马上延到录到的地方；记下开始跟时的出点、原来的范围（「恢复 AI 的范围」用，和改起止一样）
    assert c["end"] == 3600.0 and c["live_follow"]["from"] == 3560.0 and c["ai_range"] == [3500.0, 3560.0]
    # 又录了 40 秒：页面每 20 秒拉场次信息时顺手延；「往后看」「出点延到最新」现问录到哪时也延
    _probe(monkeypatch, 3640.0)
    d = client.get(f"/api/streams/{R2}").json()
    assert next(x for x in d["candidates"] if x["id"] == "c01")["end"] == 3640.0
    _probe(monkeypatch, 3650.5)
    assert client.get(f"/api/recs/{R2}/live").json()["duration"] == 3650.5 and _end(rec) == 3650.5
    # 探测一时失败拿到开始跟随时的旧时长：出点不往回缩
    _probe(monkeypatch, 3000.0)
    client.get(f"/api/streams/{R2}")
    assert _end(rec) == 3650.5 and store.get(rec, "c01")["live_follow"]
    # 停在这里：停在现在录到的地方，之后不再延；人点的不记「为什么停了」
    _probe(monkeypatch, 3660.0)
    c = client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": False}).json()
    assert c["end"] == 3660.0 and "live_follow" not in c and "live_follow_end" not in c
    _probe(monkeypatch, 3700.0)
    client.get(f"/api/streams/{R2}")
    assert _end(rec) == 3660.0
    # 再停一次（另一个页面先停了）：出点不动
    assert client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": False}).json()["end"] == 3660.0
    # 合集、最后一段在别的文件里的不能持续切；录完了的文件也不能
    store.update(rec, "c01", lambda x: x.update(parts=[{"s": 3500.0, "e": 3600.0}, {"rid": "别的文件", "s": 0.0, "e": 20.0}]))
    r = client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True})
    assert r.status_code == 400 and "不在这场直播" in r.json()["detail"]
    store.update(rec, "c01", lambda x: x.pop("parts"))
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    r = client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True})
    assert r.status_code == 400 and "录完了" in r.json()["detail"]
    assert client.put(f"/api/recs/{R2}/cands/c99/live_follow", json={"on": True}).status_code == 404


def test_follow_stops_by_itself(tmp_path, monkeypatch):
    """录播文件不再变长：先等断流重连（review.merge_gap_sec + FOLLOW_IDLE_SEC，接上了会接到新文件里），接收端记了下播的不等；
    还说在跟却一直没变长（跟直播的任务暂停着收不了尾）算 idle；录完了延到文件结尾再停。"""
    cfg, rec = _live(tmp_path, monkeypatch, dur=3600.0, cands=[
        {"id": "c01", "start": 3500.0, "end": 3560.0, "title": "一", "status": "approved", "source": "manual"},
        {"id": "c02", "start": 3400.0, "end": 3450.0, "title": "二", "status": "pending", "source": "llm"}])
    monkeypatch.setattr(server, "FOLLOW_IDLE_SEC", 0.05)
    client = TestClient(create_app(cfg))
    for cid in ("c01", "c02"):
        client.put(f"/api/recs/{R2}/cands/{cid}/live_follow", json={"on": True})
    _probe(monkeypatch, 3630.0)
    client.get(f"/api/streams/{R2}")
    assert _end(rec, "c01") == _end(rec, "c02") == 3630.0
    # 没再变长，但还在等断流重连（5 分钟内同一场重新开播会接上）：先不停
    time.sleep(0.1)
    d = client.get(f"/api/streams/{R2}").json()
    assert store.get(rec, "c01")["live_follow"] and d["follow_wait"] == cfg["review"]["merge_gap_sec"] + 0.05
    # 接收端记了下播：不等了
    save_json(rec.p(stream.STREAM_END), {"at": time.time(), "title": "测试"})
    client.get(f"/api/streams/{R2}")
    for cid in ("c01", "c02"):
        c = store.get(rec, cid)
        assert "live_follow" not in c and c["live_follow_end"]["why"] == "done" and c["end"] == 3630.0
    # 再开（自己停下的说明去掉）；没记下播、等断流重连也等完了：还说在跟却一直没变长的算 idle
    rec.p(stream.STREAM_END).unlink()
    cfg["review"]["merge_gap_sec"] = 0
    c = client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True}).json()
    assert c["live_follow"] and "live_follow_end" not in c
    time.sleep(0.1)
    client.get(f"/api/streams/{R2}")
    assert store.get(rec, "c01")["live_follow_end"]["why"] == "idle"
    # 录完了（收尾时最终时长写进 meta.json、live.json done）：延到文件结尾，等完了停下
    client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True})
    save_json(rec.p("meta.json"), {**load_json(rec.p("meta.json")), "duration": 3720.0})
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    client.get(f"/api/streams/{R2}")
    assert _end(rec) == 3720.0 and store.get(rec, "c01")["live_follow"]
    time.sleep(0.1)
    client.get(f"/api/streams/{R2}")
    c = store.get(rec, "c01")
    assert c["end"] == 3720.0 and c["live_follow_end"]["why"] == "done"
    # 人改了起止以后不用再说为什么停了
    c = client.patch(f"/api/recs/{R2}/cands/c02", json={"parts": [{"s": 3400.0, "e": 3500.0}]}).json()
    assert "live_follow_end" not in c and c["end"] == 3500.0


def test_follow_stops_at_once_when_opened_late(tmp_path, monkeypatch):
    """没开着页面、隔了很久才打开：录完了的文件从它录完的那一刻算，直接停在文件结尾，不再「等断流重连」好几分钟。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=3720.0, cands=[{"id": "c01", "start": 3500.0, "end": 3560.0, "title": "一", "status": "pending",
                                                "live_follow": {"at": 1.0, "from": 3560.0, "len0": 60.0, "grew": 1.0}}])
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    TestClient(create_app(cfg)).get(f"/api/streams/{R2}")
    c = store.get(rec, "c01")
    assert c["end"] == 3720.0 and "live_follow" not in c and c["live_follow_end"]["why"] == "done"


def test_follow_jumps_to_new_file(tmp_path, monkeypatch):
    """断流重连：同一场里又录了新文件（录播姬一个房间同时只写一个文件），持续切的接到新文件里加一段接着跟；
    新文件刚开还不到半秒的先不接；页面自动保存发来的旧剪辑不会把接上的那段丢掉；停在这里、下播都按新文件算。"""
    cfg = _cfg(tmp_path)
    durs = {R1: 700.0, R2: 0.3}  # R1 20:21:15 开录、录到 700 秒断流；R2 20:33:26 是断流重连后新开的
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": durs[Path(src).stem]})
    monkeypatch.setattr(server, "FOLLOW_IDLE_SEC", 0.05)
    r1 = _rec(tmp_path, cfg, rid=R1, dur=9.6, cands=[
        {"id": "c01", "start": 600.0, "end": 650.0, "title": "直播中切的 20:31", "status": "pending", "source": "manual"}])
    r1.src.write_bytes(b"FLV")
    save_json(r1.p("live.json"), {"src": str(r1.src), "status": "running"})
    client = TestClient(create_app(cfg))
    c = client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": True}).json()
    assert c["end"] == 700.0 and c.get("parts") is None
    # 旧文件跟完了：收尾时把最终时长写进 meta.json（follow._follow），live.json done
    save_json(r1.p("meta.json"), {**load_json(r1.p("meta.json")), "duration": 700.0})
    save_json(r1.p("live.json"), {"src": str(r1.src), "status": "done"})
    r2 = _rec(tmp_path, cfg, rid=R2, dur=0.2, cands=[])  # meta 里是开始跟随时探测的（刚开的文件才零点几秒）
    r2.src.write_bytes(b"FLV")
    save_json(r2.p("live.json"), {"src": str(r2.src), "status": "running"})
    d = client.get(f"/api/streams/{R1}").json()
    assert [p["rid"] for p in d["parts"]] == [R1, R2]  # 同一场的两个文件
    assert store.get(r1, "c01").get("parts") is None  # 新文件才 0.3 秒：先不接
    durs[R2] = 40.0
    client.get(f"/api/streams/{R1}")
    c = store.get(r1, "c01")
    assert c["parts"] == [{"s": 600.0, "e": 700.0}, {"rid": R2, "s": 0.0, "e": 40.0}] and (c["start"], c["end"]) == (600.0, 700.0)
    assert c["live_follow"]
    durs[R2] = 90.0
    client.get(f"/api/streams/{R2}")  # 拉的是这场里哪个文件都一样
    assert store.get(r1, "c01")["parts"][-1] == {"rid": R2, "s": 0.0, "e": 90.0}
    # 页面上那份还是接上之前的（改了入点）：接上的那段留着，出点照旧
    c = client.patch(f"/api/recs/{R1}/cands/c01", json={"parts": [{"s": 590.0, "e": 700.0}]}).json()
    assert c["parts"] == [{"s": 590.0, "e": 700.0}, {"rid": R2, "s": 0.0, "e": 90.0}] and c["live_follow"]
    c = client.patch(f"/api/recs/{R1}/cands/c01", json={"parts": [{"s": 595.0, "e": 700.0}, {"rid": R2, "s": 0.0, "e": 60.0}]}).json()
    assert c["parts"][-1]["e"] == 90.0 and c["start"] == 595.0
    # 停在这里：停在新文件现在录到的地方
    durs[R2] = 120.0
    c = client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": False}).json()
    assert c["parts"][-1] == {"rid": R2, "s": 0.0, "e": 120.0} and "live_follow" not in c
    # 再开（这条自己的文件录完了，跟的是最后一段的新文件）；人自己改了新文件那段的结尾：不跟了
    c = client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": True}).json()
    assert c["live_follow"]
    c = client.patch(f"/api/recs/{R1}/cands/c01", json={"parts": [{"s": 595.0, "e": 700.0}, {"rid": R2, "s": 0.0, "e": 100.0}],
                                                    "live_follow": False}).json()
    assert c["parts"][-1]["e"] == 100.0 and "live_follow" not in c
    # 下播（接收端记在正在录的新文件里）：不等断流重连了
    client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": True})
    save_json(r2.p(stream.STREAM_END), {"at": time.time(), "title": "测试"})
    time.sleep(0.1)
    client.get(f"/api/streams/{R1}")
    c = store.get(r1, "c01")
    assert c["live_follow_end"]["why"] == "done" and c["parts"][-1]["e"] == 120.0


def test_follow_continues_old_clip_into_new_file(tmp_path, monkeypatch):
    """这条自己的文件录完了、同一场的新文件正在录：开持续切直接接到新文件里。"""
    cfg = _cfg(tmp_path)
    durs = {R1: 700.0, R2: 30.0}
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": durs[Path(src).stem]})
    r1 = _rec(tmp_path, cfg, rid=R1, dur=700.0, cands=[{"id": "c01", "start": 650.0, "end": 699.0, "title": "一", "status": "pending"}])
    save_json(r1.p("live.json"), {"src": str(r1.src), "status": "done"})
    r2 = _rec(tmp_path, cfg, rid=R2, dur=9.6, cands=[])
    save_json(r2.p("live.json"), {"src": str(r2.src), "status": "running"})
    client = TestClient(create_app(cfg))
    c = client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": True}).json()
    assert c["parts"] == [{"s": 650.0, "e": 700.0}, {"rid": R2, "s": 0.0, "e": 30.0}] and c["live_follow"]
    # 都录完了：开不了
    save_json(r2.p("live.json"), {"src": str(r2.src), "status": "done"})
    client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": False})
    assert client.put(f"/api/recs/{R1}/cands/c01/live_follow", json={"on": True}).status_code == 400


def test_patch_while_following(tmp_path, monkeypatch):
    """页面自动保存时发来的出点可能是 20 秒前的：持续切中改入点、剪掉一段，出点照旧是延到的；人自己设了出点就不跟了。"""
    cfg, rec = _live(tmp_path, monkeypatch, dur=3600.0, cands=[
        {"id": "c01", "start": 3500.0, "end": 3560.0, "title": "一", "status": "pending", "source": "manual"}])
    client = TestClient(create_app(cfg))
    client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True})
    _probe(monkeypatch, 3640.0)
    client.get(f"/api/streams/{R2}")
    c = client.patch(f"/api/recs/{R2}/cands/c01", json={"parts": [{"s": 3490.0, "e": 3600.0}]}).json()
    assert (c["start"], c["end"]) == (3490.0, 3640.0) and c["live_follow"]
    c = client.patch(f"/api/recs/{R2}/cands/c01", json={"end": 3620.0}).json()  # 只写 end 的请求（命令行、老页面）也一样
    assert c["end"] == 3640.0 and c["live_follow"]
    # 剪掉中间一段（两段）：延最后一段
    c = client.patch(f"/api/recs/{R2}/cands/c01", json={"parts": [{"s": 3490.0, "e": 3520.0}, {"s": 3530.0, "e": 3600.0}]}).json()
    assert c["parts"][-1] == {"s": 3530.0, "e": 3640.0} and c["end"] == 3640.0
    _probe(monkeypatch, 3660.0)
    client.get(f"/api/streams/{R2}")
    c = store.get(rec, "c01")
    assert c["parts"][-1]["e"] == 3660.0 and c["end"] == 3660.0
    # 人自己设了出点（设为当前、拖竖线、转写里点「出」）：不跟了，出点用给的
    c = client.patch(f"/api/recs/{R2}/cands/c01", json={"parts": [{"s": 3490.0, "e": 3610.0}], "live_follow": False}).json()
    assert c["end"] == 3610.0 and "live_follow" not in c and c.get("parts") is None
    _probe(monkeypatch, 3700.0)
    client.get(f"/api/streams/{R2}")
    assert _end(rec) == 3610.0


def test_finish_stops_following(tmp_path, monkeypatch):
    """持续切中点了出片：先停在那时录到的地方再出（排队等着的时候出点不再变），记下是出片时停的。"""
    cfg, rec = _live(tmp_path, monkeypatch, dur=3600.0, cands=[
        {"id": "c01", "start": 3500.0, "end": 3560.0, "title": "一", "status": "approved", "source": "manual"}])
    got = []
    monkeypatch.setattr(pipeline, "finish_clip", lambda r, cid, **kw: got.append(store.get(r, cid)["end"]) or {})
    client = TestClient(create_app(cfg))
    client.put(f"/api/recs/{R2}/cands/c01/live_follow", json={"on": True})
    _probe(monkeypatch, 3650.0)
    job = client.post(f"/api/recs/{R2}/cands/c01/finish", params={"version": "nosub"}).json()
    c = store.get(rec, "c01")
    assert c["end"] == 3650.0 and "live_follow" not in c and c["live_follow_end"]["why"] == "finish"
    assert _until(lambda: any(j["key"] == job["key"] and j["state"] == "done" for j in client.get("/api/jobs").json()))
    _probe(monkeypatch, 3700.0)
    client.get(f"/api/streams/{R2}")
    assert got == [3650.0] and _end(rec) == 3650.0


def test_publish_keeps_following(tmp_path):
    """跟直播重算候选：持续切的记号跟着审核结果一起留下；人正在等话题聊完的那条这次没再出现也留着（不然待定的会被挤掉）。"""
    cfg = _cfg(tmp_path)
    lf = {"at": 1.0, "from": 260.0, "grew": 1.0}
    rec = _rec(tmp_path, cfg, cands=[
        {"id": "c01", "start": 200.0, "end": 300.0, "ai_range": [200.0, 260.0], "title": "AI 的", "status": "pending", "source": "llm", "live_follow": lf},
        {"id": "c02", "start": 500.0, "end": 600.0, "ai_range": [500.0, 560.0], "title": "AI 的二", "status": "pending", "source": "llm", "live_follow": lf},
        {"id": "c03", "start": 700.0, "end": 760.0, "title": "停了的", "status": "pending", "source": "llm",
         "live_follow_end": {"at": 2.0, "why": "idle"}}])
    follow.publish(rec, [{"start": 200.0, "end": 260.0, "title": "AI 的", "source": "llm"},
                         {"start": 700.0, "end": 760.0, "title": "停了的", "source": "llm"}], partial=True)
    got = {c["id"]: c for c in store.load(rec)["candidates"]}
    assert set(got) == {"c01", "c02", "c03"}
    assert got["c01"]["live_follow"] == lf and (got["c01"]["start"], got["c01"]["end"]) == (200.0, 300.0)
    assert got["c02"]["live_follow"] == lf and got["c02"]["end"] == 600.0
    assert got["c03"]["live_follow_end"]["why"] == "idle"


def _preview_app(tmp_path, monkeypatch, cands):
    monkeypatch.setattr(server, "AUTO_PREVIEW", True)
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=600.0, cands=cands)
    rec.src.write_bytes(b"flv")
    made = []

    def fake(r, c, force=False):  # 不跑 ffmpeg：写个空文件当预览
        made.append(c["id"])
        f = r.p("previews", f"{c['id']}.mp4")
        f.write_bytes(b"x")
        return {"file": f"previews/{c['id']}.mp4", "offset": c["start"] - 5, "duration": c["end"] - c["start"] + 10}

    monkeypatch.setattr(render, "render_preview", fake)
    return rec, made, TestClient(create_app(cfg))


def test_previews_only_when_needed(tmp_path, monkeypatch):
    rec, made, client = _preview_app(tmp_path, monkeypatch, [
        {"id": "c01", "start": 10.0, "end": 40.0, "title": "一", "status": "pending"},
        {"id": "c02", "start": 90.0, "end": 120.0, "title": "二", "status": "pending"}])
    # 原片能播（默认）：打开这场不整场补
    client.get(f"/api/streams/{R2}")
    time.sleep(0.3)
    assert made == [] and client.get(f"/api/recs/{R2}/previews").json()["state"] is None
    # 页面在等这一条的预览（选了「预览」、原片播不了时）：只补这一条
    client.get(f"/api/recs/{R2}/previews?cid=c02")
    assert _until(lambda: made == ["c02"])
    # 浏览器播不了这个文件的原片：整场补
    r = client.post("/api/player", json={"rid": R2, "ok": False, "why": "MediaMSEError：HEVC"}).json()
    assert r["previews"] is True and r["bad"] == [R2]
    assert _until(lambda: sorted(made) == ["c01", "c02"])
    # 又播得了：新出的候选不整场补了
    store.update(rec, "c02", lambda c: None)
    doc = store.load(rec)
    doc["candidates"].append({"id": "c03", "start": 200.0, "end": 230.0, "title": "三", "status": "pending"})
    store.save(rec, doc)
    assert client.post("/api/player", json={"rid": R2, "ok": True}).json() == {"prefer": "src", "bad": [], "previews": False}
    client.get(f"/api/streams/{R2}")
    time.sleep(0.3)
    assert "c03" not in made
    # 人选了看预览：整场补
    assert client.post("/api/player", json={"prefer": "preview", "rid": R2}).json()["previews"] is True
    assert _until(lambda: "c03" in made)
    assert client.post("/api/player", json={"prefer": "乱写的"}).json()["prefer"] == "preview"


def test_previews_skip_following(tmp_path, monkeypatch):
    """持续切中的出点一直在变：截了也马上作废，停下来再补。"""
    rec, made, client = _preview_app(tmp_path, monkeypatch, [
        {"id": "c01", "start": 10.0, "end": 40.0, "title": "一", "status": "pending", "live_follow": {"at": 1.0, "from": 40.0, "grew": 1.0}},
        {"id": "c02", "start": 90.0, "end": 120.0, "title": "二", "status": "pending"}])
    client.post("/api/player", json={"prefer": "preview", "rid": R2})
    assert _until(lambda: made == ["c02"])
    assert client.get(f"/api/recs/{R2}/previews?cid=c01").json()["missing"] == []
    time.sleep(0.2)
    assert made == ["c02"]
    store.update(rec, "c01", lambda c: c.pop("live_follow"))
    client.get(f"/api/recs/{R2}/previews?cid=c01")
    assert _until(lambda: made == ["c02", "c01"])


def test_previews_every_button(tmp_path, monkeypatch):
    """「截全部预览」：平时不整场截，人点了才把这场没落选、还没有预览的都截上；截完这一轮就不再整场补（新候选看预览时现截）。"""
    rec, made, client = _preview_app(tmp_path, monkeypatch, [
        {"id": "c01", "start": 10.0, "end": 40.0, "title": "一", "status": "pending"},
        {"id": "c02", "start": 50.0, "end": 80.0, "title": "落选的", "status": "pending", "dropped": True},
        {"id": "c03", "start": 90.0, "end": 120.0, "title": "三", "status": "approved"}])
    client.get(f"/api/streams/{R2}")
    time.sleep(0.3)
    assert made == []
    assert client.post(f"/api/streams/{R2}/previews").json()["queued"] == 2
    assert _until(lambda: sorted(made) == ["c01", "c03"])
    assert _until(lambda: client.get(f"/api/recs/{R2}/previews").json()["state"] == "done")
    assert client.post(f"/api/streams/{R2}/previews").json()["queued"] == 0
    doc = store.load(rec)
    doc["candidates"].append({"id": "c04", "start": 200.0, "end": 230.0, "title": "四", "status": "pending"})
    store.save(rec, doc)
    client.get(f"/api/streams/{R2}")
    time.sleep(0.3)
    assert "c04" not in made
    assert client.post(f"/api/streams/{R2}/previews").json()["queued"] == 1 and _until(lambda: "c04" in made)


def test_prepare_skips_previews(tmp_path, monkeypatch):
    """处理录播默认不截预览（审核页面直接播原片，要看时再截），--previews 才截（原来的做法）。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, dur=600.0, cands=[{"id": "c01", "start": 10.0, "end": 40.0, "title": "一", "status": "pending"},
                                               {"id": "c02", "start": 50.0, "end": 80.0, "title": "落选", "status": "pending", "dropped": True}])
    made = []
    monkeypatch.setattr(pipeline.asr, "run_transcribe", lambda rec, force=False, log=print: None)
    monkeypatch.setattr(pipeline.danmaku, "run_parse", lambda rec, force=False: None)
    monkeypatch.setattr(pipeline.highlight, "run_highlight", lambda rec, force=False: store.load(rec)["candidates"])
    monkeypatch.setattr(pipeline.highlight, "merge_across", lambda rec, log=print: 0)
    monkeypatch.setattr(pipeline.categories, "fill", lambda rec, log=print: None)
    monkeypatch.setattr(pipeline.sc, "enabled", lambda cfg: False)
    monkeypatch.setattr(pipeline.dmread, "enabled", lambda cfg: False)
    monkeypatch.setattr(pipeline.render, "render_preview", lambda rec, c, force=False: made.append(c["id"]))
    logs = []
    pipeline.prepare(rec, log=logs.append)
    assert made == [] and any("预览这里不截" in x for x in logs)
    pipeline.prepare(rec, log=logs.append, previews=True)
    assert made == ["c01"]
