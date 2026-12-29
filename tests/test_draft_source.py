"""字幕草稿从哪来：默认用审核过的字幕（和成片里烧的一样，不送火山），审核页面一条条选要不要火山重新识别
（候选的 draft_source）；重新渲染不再强制重新识别；draft.ass 在 Aegisub 里改过、又要重写时先另存一份。"""

import os
import time

from fastapi.testclient import TestClient
from test_cut import _cfg, _rec
from test_versions import _fake_ffmpeg

from asoul_cut import cover, pipeline, render, store, title
from asoul_cut import setup as setupmod
from asoul_cut import subdraft as sd
from asoul_cut.asr import volcengine as volc
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json
from asoul_cut.transcript import OTHER, hold_args, screen_chars, screen_lines

SEGS = [{"s": 1.0, "e": 2.0, "t": "然然可爱", "spk": "0:1", "member": "嘉然"},
        {"s": 3.0, "e": 4.0, "t": "奶爷好", "spk": "0:2", "member": "待定"},
        {"s": 5.0, "e": 6.0, "t": "这是一句很长很长的话一屏放不下所以出片时要拆成两屏才行的", "spk": "0:1", "member": "嘉然"}]


def _no_volc(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("用审核过的字幕时不该送火山")

    monkeypatch.setattr(volc, "Client", boom)
    monkeypatch.setattr(volc, "recognize_audio", boom)


def _events(path):
    rows = []
    for ln in path.read_text(encoding="utf-8-sig").splitlines():
        if ln.startswith("Dialogue:"):
            p = ln.split(",", 9)
            rows.append((p[1], p[2], p[3], p[9]))
    return rows


def test_review_draft_matches_burned(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "status": "approved"}])
    _no_volc(monkeypatch)
    assert sd.source_of(cfg) == "review"
    store.set_edit(rec, 3.0, "奶爷好", text="乃琳好")  # 审核页面改了字
    store.add_line(rec, 6.5, 7.5, "补的一句", member="嘉然")  # 补了一句
    c = store.get(rec, "c01")
    logs = []
    out = sd.clip_draft(rec, c, log=logs.append)
    ev = _events(out)
    # 和成片里烧的一样：改的字、补的句子都在，长句照样拆屏，待定写「其他」（和成片一样）
    segs, _ = render.clip_segments(rec, c, log=lambda s: None)
    lead, chain = hold_args(cfg)
    burned = screen_lines(segs, screen_chars(1920, 1080), 0.0, 8.0, lead, chain)
    assert [e[3] for e in ev] == [x["text"] for x in burned]
    assert "乃琳好" in [e[3] for e in ev] and "补的一句" in [e[3] for e in ev] and len(ev) == 5
    assert [e[2] for e in ev] == ["嘉然", OTHER, "嘉然", "嘉然", "嘉然"]
    assert "没送火山" in logs[-1]
    cache = load_json(out.with_name("draft.json"))
    assert cache["source"] == "review" and cache["gen"]

    # 没变：不重写（修改时间不变）
    os.utime(out, (1_000_000_000, 1_000_000_000))
    sd.clip_draft(rec, c, log=logs.append)
    assert out.stat().st_mtime == 1_000_000_000 and "没变" in logs[-1]


def test_hand_edit_kept(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "status": "approved"}])
    _no_volc(monkeypatch)
    c = store.get(rec, "c01")
    out = sd.clip_draft(rec, c, log=lambda s: None)
    # 人在 Aegisub 里改了草稿：字幕没变时再出片不动它
    hand = out.read_text(encoding="utf-8-sig").replace("然然可爱", "然然好可爱")
    out.write_text(hand, encoding="utf-8-sig")
    sd.clip_draft(rec, c, log=lambda s: None)
    assert out.read_text(encoding="utf-8-sig") == hand
    assert not list(out.parent.glob("draft.改过-*.ass"))
    # 审核页面又改了字：写新的，改过的那份另存
    store.set_edit(rec, 3.0, "奶爷好", text="乃琳好")
    logs = []
    sd.clip_draft(rec, c, log=logs.append)
    baks = list(out.parent.glob("draft.改过-*.ass"))
    assert len(baks) == 1 and baks[0].read_text(encoding="utf-8-sig") == hand
    assert "乃琳好" in out.read_text(encoding="utf-8-sig") and "然然好可爱" not in out.read_text(encoding="utf-8-sig")
    assert any("另存成" in s for s in logs)
    # 再改一次字：这次 draft.ass 没人动过，不另存
    store.set_edit(rec, 1.0, "然然可爱", text="然然真可爱")
    sd.clip_draft(rec, c, log=lambda s: None)
    assert len(list(out.parent.glob("draft.改过-*.ass"))) == 1


def test_old_cache_without_gen(tmp_path, monkeypatch):
    """draft.json 没记 gen 的：draft.ass 比 draft.json 晚改的算人改过。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "status": "approved"}])
    _no_volc(monkeypatch)
    c = store.get(rec, "c01")
    d = rec.p("clips", "c01")
    d.mkdir(parents=True)
    save_json(d / "draft.json", {"key": [], "raw": [], "lines": []})
    (d / "draft.ass").write_text("老的识别草稿", encoding="utf-8-sig")
    os.utime(d / "draft.json", (1_000_000_000, 1_000_000_000))
    os.utime(d / "draft.ass", (1_000_000_000, 1_000_000_000))  # 一起写的：不算改过
    sd.clip_draft(rec, c, log=lambda s: None)
    assert not list(d.glob("draft.改过-*.ass")) and "然然可爱" in (d / "draft.ass").read_text(encoding="utf-8-sig")

    save_json(d / "draft.json", {"key": [], "raw": []})
    (d / "draft.ass").write_text("人改过的", encoding="utf-8-sig")
    os.utime(d / "draft.json", (1_000_000_000, 1_000_000_000))
    sd.clip_draft(rec, c, log=lambda s: None)
    baks = list(d.glob("draft.改过-*.ass"))
    assert len(baks) == 1 and baks[0].read_text(encoding="utf-8-sig") == "人改过的"


def _fake_asr(monkeypatch, calls):
    from asoul_cut import asr, voiceprint
    from asoul_cut.asr import vad

    class Client:
        sent_sec = 180.0

        def __init__(self, *a, **kw):
            calls.append("client")

    def recognize(client, cfg, audio, a0, words, tag, log=print):
        calls.append("send")
        return [{"s": a0 + 1.0, "e": a0 + 2.0, "t": "重新识别的", "spk": f"{a0:.0f}:1",
                 "w": [[a0 + 1.0, a0 + 2.0, "重新识别的"]]}]

    monkeypatch.setattr(volc, "Client", Client)
    monkeypatch.setattr(volc, "recognize_audio", recognize)
    monkeypatch.setattr(asr, "ensure_audio", lambda rec, log=print: None)
    monkeypatch.setattr(sd, "read_range", lambda wav, t0, t1: None)
    monkeypatch.setattr(voiceprint, "load", lambda cfg, log=print: None)
    monkeypatch.setattr(vad, "enabled", lambda cfg, log=print: False)


def test_asr_source_and_switch(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["draft_source"] = "asr"
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "status": "approved"}])
    calls = []
    _fake_asr(monkeypatch, calls)
    c = store.get(rec, "c01")
    out = sd.clip_draft(rec, c, log=lambda s: None)
    assert calls == ["client", "send"] and "重新识别的" in out.read_text(encoding="utf-8-sig")
    sd.clip_draft(rec, c, log=lambda s: None)  # 范围没变：不再送
    assert calls == ["client", "send"]
    # 换成审核过的字幕：不送火山，识别结果留在 draft.json 里
    out = sd.clip_draft(rec, c, log=lambda s: None, source="review")
    assert calls == ["client", "send"] and "然然可爱" in out.read_text(encoding="utf-8-sig")
    assert "raw" in load_json(out.with_name("draft.json"))
    # 再换回重新识别：用缓存的识别结果重写，不再送
    out = sd.clip_draft(rec, c, log=lambda s: None)
    assert calls == ["client", "send"] and "重新识别的" in out.read_text(encoding="utf-8-sig")
    sd.clip_draft(rec, c, force=True, log=lambda s: None)  # 命令行 --force 才重新送
    assert calls.count("send") == 2


def test_rerender_does_not_force_draft(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "status": "approved",
                                                 "chosen_title": "【嘉然】标题"}])
    _fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(title, "generate", lambda *a, **kw: {"titles": ["【嘉然】标题"], "tags": ["嘉然"], "cover_text": "封面字",
                                                           "description": "简介"})
    monkeypatch.setattr(cover, "make_cover", lambda rec, c, text=None, force=False, resample=False:
                        c.update(cover={"file": f"clips/{c['id']}/cover.jpg", "text": text}))
    got = []
    real = sd.clip_draft
    monkeypatch.setattr(sd, "clip_draft", lambda rec, c, force=False, log=print: got.append(force) or real(rec, c, force, log))
    from asoul_cut import config

    monkeypatch.setattr(config, "load_secrets", lambda cfg=None: {})  # 没有火山的 key：用审核过的字幕照样出草稿
    _no_volc(monkeypatch)
    pipeline.finish_clip(rec, "c01", log=lambda s: None)
    pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None)  # 同一版重新渲染
    assert got == [False, False]
    assert rec.p("clips", "c01", "draft.ass").exists()

    # 重新识别时没有 key 照旧跳过（finish_clip 的 bind_rec 把 rec.cfg 换成了副本）
    rec.cfg["subtitle"]["draft_source"] = "asr"
    logs = []
    assert pipeline.draft(rec, store.get(rec, "c01"), log=logs.append) is None and "没有火山引擎的密钥" in logs[0]


def test_setup_draft_toggle_only(tmp_path):
    """设置页只管出片时顺手出不出；要不要火山重新识别在审核页面一条条选（config 里的 draft_source 还认）。"""
    cfg = _cfg(tmp_path)
    p = tmp_path / "config.toml"
    p.write_text("[subtitle]\nlyrics = true  # 认歌\n", encoding="utf-8")
    cfg["_config_path"] = str(p)
    assert not hasattr(setupmod, "save_draft_source")
    assert "不送火山" in setupmod.save_draft(cfg, True)
    assert "单独出" in setupmod.save_draft(cfg, False)
    client = TestClient(create_app(cfg))
    assert client.get("/api/setup").json()["draft"] == {"on": False, "source": "review"}
    assert client.put("/api/setup/draft-source", json={"source": "asr"}).status_code in (404, 405)
    cfg["subtitle"]["draft_source"] = "asr"
    assert sd.source_of(cfg) == "asr"
    cfg["subtitle"]["draft_source"] = "乱写的"
    assert sd.source_of(cfg) == "review"


def _until(fn, sec=10.0):
    end = time.time() + sec
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_per_clip_draft_api(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["draft"] = False  # 关了出片时顺手出：审核页面照样能单独出
    rec = _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 8.5, "status": "approved"}])
    calls = []
    _fake_asr(monkeypatch, calls)
    from asoul_cut import config
    from asoul_cut.review import server

    monkeypatch.setattr(config, "load_secrets", lambda cfg=None: {"volcengine": {"api_key": "假的"}})
    opened = []
    monkeypatch.setattr(server, "reveal_file", opened.append)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{rec.id}/cands/c01/draft"

    st = client.get(base).json()
    assert st["exists"] is False and st["want"] == "review" and st["pinned"] is None and st["auto"] is False
    assert client.post(base + "/open").status_code == 200 and opened[-1].name == "c01"  # 还没有草稿：打开这条的文件夹

    # 用审核过的字幕马上出，不送火山
    r = client.post(base, json={"source": "review"}).json()
    assert r["exists"] and r["source"] == "review" and r["lines"] == 4 and r["edited"] is False and calls == []
    assert "draft_source" not in store.get(rec, "c01")  # 和设置一样，不单独记
    assert client.post(base + "/open").status_code == 200 and opened[-1].name == "draft.ass"

    # 用火山重新识别：排进出片队列，记住这条用重新识别
    r = client.post(base, json={"source": "asr"}).json()
    assert r["job"]["state"] in ("queued", "running", "done") and store.get(rec, "c01")["draft_source"] == "asr"
    assert _until(lambda: client.get(base).json()["job"]["state"] == "done")
    st = client.get(base).json()
    assert st["source"] == "asr" and st["want"] == "asr" and st["pinned"] == "asr" and calls == ["client", "send"]
    assert any(j["key"] == f"{rec.id}/c01/draft" for j in client.get("/api/jobs").json())
    # 之后出片顺手出草稿也按这条选的：不会被审核过的字幕盖掉，也不再送
    rec.cfg["subtitle"]["draft"] = True
    pipeline.draft(rec, store.get(rec, "c01"), log=lambda s: None)
    assert "重新识别的" in rec.p("clips", "c01", "draft.ass").read_text(encoding="utf-8-sig") and calls == ["client", "send"]
    # 再识别一次（force）才重新送
    client.post(base, json={"source": "asr", "force": True})
    assert _until(lambda: client.get(base).json()["job"]["state"] == "done") and calls.count("send") == 2
    # 改回审核过的字幕：去掉单独的选择，草稿换回来
    r = client.post(base, json={"source": "review"}).json()
    assert r["source"] == "review" and r["pinned"] is None and "draft_source" not in store.get(rec, "c01")

    # 出片中不让单独出；没有火山 key 不让重新识别；乱写的来源 400；别的网站发的 403
    app_jobs = client.app.state.queues["出片"]
    app_jobs.jobs[f"{rec.id}/c01"] = {"key": f"{rec.id}/c01", "state": "running", "log": []}
    assert client.post(base, json={"source": "review"}).status_code == 409
    app_jobs.jobs.pop(f"{rec.id}/c01")
    monkeypatch.setattr(config, "load_secrets", lambda cfg=None: {})
    assert client.post(base, json={"source": "asr"}).status_code == 400
    assert client.post(base, json={"source": "whisper"}).status_code == 400
    assert client.post(base, json={"source": "review"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(base + "/open", headers={"Origin": "http://evil.example"}).status_code == 403


def test_pin_survives_live_rebuild():
    from asoul_cut import follow

    assert "draft_source" in follow.REVIEW_KEYS
    cfg = {"subtitle": {"draft_source": "review"}}
    assert sd.source_for(cfg, {"draft_source": "asr"}) == "asr"
    assert sd.source_for(cfg, {"draft_source": "乱写"}) == "review"
    assert sd.source_for({"subtitle": {"draft_source": "asr"}}, {}) == "asr"
