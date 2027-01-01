"""不用大模型的两条路：导入剪好的片段（prepare --clip）、整场录播不用 AI 挑（prepare --no-ai）。只转写、认说话人，不自动起标题。"""

import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from test_cut import _cfg

from asoul_cut import asr, cli, cover, highlight, llm, modules, pipeline, store, stream, title, topics
from asoul_cut import follow  # noqa: F401 — 先导入：它开头 from highlight import Finder，在用例里第一次导入会把换上的假 Finder 一直留着
from asoul_cut.review.server import create_app
from asoul_cut.session import Recording, rec_id_for, save_json

REAL_LLM_READY = modules.llm_ready  # conftest 里换成「都填了 key」，要测没填的用例换回来
SEGS = [{"id": 0, "s": 0.3, "e": 1.2, "t": "大家晚上好", "spk": "0:1", "member": "嘉然"},
        {"id": 1, "s": 1.4, "e": 2.6, "t": "今天我们来玩游戏", "spk": "0:2", "member": "贝拉"}]


def _video(path, sec=3):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x180:r=25:d={sec}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={sec}", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True)
    return path


@pytest.fixture
def no_llm(monkeypatch):
    """转写是假的；话题、选片、起标题一调就算错（封面挑图调不了模型时按清晰度挑，本来就有）。"""
    def boom(*a, **k):
        raise AssertionError("剪好的片段不该调大模型")

    def tx(rec, force=False, log=print):
        if force or not rec.has("transcript.json"):
            save_json(rec.p("transcript.json"), {"segments": SEGS})

    def no_key(*a, **k):
        raise llm.LLMError("没有 key")

    monkeypatch.setattr(asr, "run_transcribe", tx)
    monkeypatch.setattr(topics, "for_highlight", boom)
    monkeypatch.setattr(highlight, "Finder", boom)
    monkeypatch.setattr(title, "generate", boom)
    monkeypatch.setattr(cover, "make_llm", no_key)


def _finder():
    """假的选片：只出一条「AI 挑的」。"""
    class Finder:
        def __init__(self, r):
            self.llm, self.style = type("L", (), {"label": "假的"})(), {"key": "纯良温和"}

        def run(self):
            return [{"id": "c01", "start": 1.0, "end": 2.5, "title": "AI 挑的", "summary": "", "category": "", "status": "pending",
                     "score": 0.5, "llm_score": 5, "signals": {}}]

    return Finder


def _clip(cfg, f):
    rec = Recording.open(cfg, f, clip=True)
    pipeline.prepare(rec, clip=True, log=lambda *a: None)
    return rec


def test_whole_clip_and_finish(tmp_path, no_llm):
    """整段一条、直接算通过；出片有字幕和封面，不起标题，封面上不带文件名；再导入一次不重复加。"""
    cfg = _cfg(tmp_path)
    rec = _clip(cfg, _video(tmp_path / "粗剪-1.mp4"))
    (c,) = store.load(rec)["candidates"]
    assert (c["id"], c["start"], c["status"], c["source"], c["title"]) == ("c01", 0.0, "approved", "manual", "粗剪-1")
    assert c["end"] == pytest.approx(rec.meta["duration"], abs=0.01) and cover.text_of(rec, c) == ""
    store.update(rec, "c01", lambda x: x.update(chosen_title="【嘉然】晚上好", cover_text="晚上好"))
    _clip(cfg, tmp_path / "粗剪-1.mp4")
    (c,) = store.load(rec)["candidates"]
    assert c["chosen_title"] == "【嘉然】晚上好" and c["cover_text"] == "晚上好"

    m = pipeline.finish_clip(rec, "c01", log=lambda *a: None)
    assert m["title"] == "【嘉然】晚上好" and "直播：" not in m["desc"]  # 不知道是哪场直播，不写空的那行
    assert rec.p("clips", "c01", "clip.mp4").is_file() and rec.p("clips", "c01", "cover.jpg").is_file()
    assert "大家晚上好" in rec.p("clips", "c01", "clip.srt").read_text(encoding="utf-8")
    assert not store.get(rec, "c01").get("titles")


def test_each_file_is_its_own_stream(tmp_path, no_llm):
    """只差编号的两个文件各算各的一场（原来按「-」前面当成同一个房间，并成一场、时间重叠），后导入的在前面。"""
    cfg = _cfg(tmp_path)
    a = _clip(cfg, _video(tmp_path / "粗剪-1.mp4", 2))
    save_json(a.p("meta.json"), {**a.meta, "added": a.meta["added"] - 60})
    b = _clip(cfg, _video(tmp_path / "粗剪-2.mp4", 2))
    assert [[r.id for r, _ in g] for g in stream.groups(cfg)] == [[b.id], [a.id]]
    client = TestClient(create_app(cfg))
    rows = client.get("/api/recs").json()
    assert [(r["title"], r["clip"], r["files"], r["approved"]) for r in rows] == [("粗剪-2", True, 1, 1), ("粗剪-1", True, 1, 1)]
    d = client.get(f"/api/streams/{a.id}").json()
    assert [c["key"] for c in d["candidates"]] == [f"{a.id}/c01"] and d["parts"][0]["offset"] == 0 and d["parts"][0]["abs_start"] is None
    # 没当片段导入、只是文件名不是录播姬格式的，也各算各的
    for n in ("随便-1", "随便-2"):
        w = tmp_path / "work" / f"{n}-abcdef"
        w.mkdir()
        save_json(w / "meta.json", {"duration": 10.0, "source": str(tmp_path / f"{n}.mp4")})
        save_json(w / "candidates.json", {"candidates": []})
    assert all(len(g) == 1 for g in stream.groups(cfg)) and len(stream.groups(cfg)) == 4


def test_recorder_named_clip_keeps_apart(tmp_path, no_llm):
    """从录播剪出来没改名的片段：不和原来那场录播用同一个工作目录。命令行按路径还找得到它。"""
    cfg = _cfg(tmp_path)
    (tmp_path / "out").mkdir()
    f = _video(tmp_path / "out" / "录制-22637261-20261004-202115-123-晚上好.mp4", 2)
    rec = _clip(cfg, f)
    assert rec.id != rec_id_for(f) == "22637261-20261004-202115" and rec.room == rec.id
    assert cli._by_hand(cfg, f) and cli._rec(cfg, f).id == rec.id
    full = Recording.open(cfg, f)  # 按整场打开的是另一个目录
    assert full.id == "22637261-20261004-202115" and not full.clip and not cli._by_hand(cfg, f)


def test_full_prepare_after_clip(tmp_path, no_llm, monkeypatch):
    """先当片段导入、后来又按整场录播处理：人那条留着，AI 的候选加进来，之后照常自动起标题。"""
    cfg = _cfg(tmp_path)
    cfg["topics"]["enabled"] = False
    rec = _clip(cfg, _video(tmp_path / "杂谈.mp4"))
    monkeypatch.setattr(highlight, "Finder", _finder())
    pipeline.prepare(Recording.open(cfg, rec.src), log=lambda *a: None)
    got = {c["title"]: c for c in store.load(rec)["candidates"]}
    assert set(got) == {"杂谈", "AI 挑的"} and got["杂谈"]["whole"] and len({c["id"] for c in got.values()}) == 2
    assert not rec.clip


def test_api_only_needs_asr_key(tmp_path, no_llm, monkeypatch):
    """网页上导入：只查转写的 key；选了片段就收 .mp4；做完补做的记录里带着 clip。"""
    cfg = _cfg(tmp_path)
    f = _video(tmp_path / "粗剪1.mp4", 2)
    asked = []
    monkeypatch.setattr(modules, "missing", lambda c, cmd: asked.append(cmd) or ([] if cmd == "no_ai" else ["要百炼的 key"]))
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    assert client.post("/api/raw/prepare", json={"path": str(f)}).status_code == 400
    r = client.post("/api/raw/prepare", json={"path": str(f), "clip": True})
    assert r.status_code == 200 and asked[-1] == "no_ai", r.text
    for _ in range(100):
        j = next(x for x in client.get("/api/jobs").json() if x["key"] == r.json()["key"])
        if j["state"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert j["state"] == "done", j
    d = client.get(f"/api/streams/{r.json()['rid']}").json()
    assert [(c["whole"], c["status"]) for c in d["candidates"]] == [(True, "approved")]
    assert client.post("/api/raw/prepare", json={"path": str(tmp_path / "没有.mp4"), "clip": True}).status_code == 400


def test_needs():
    """开工前检查：片段只要转写的 key（开了 AI 修正的另算），出片不要模型。"""
    assert modules.NEEDS["no_ai"] == ("asr", "correct") and modules.NEEDS["no_ai_finish"] == ()


def test_no_key_fails_at_once(monkeypatch):
    """没填 key 时调模型马上报错，不当成连不上重试一分钟（封面那步原来白等）。"""
    from asoul_cut.config import DEFAULTS

    monkeypatch.setattr(llm.time, "sleep", lambda s: pytest.fail("不该重试"))
    monkeypatch.setattr(llm, "secret_section", lambda cfg, name: ({}, ""))
    with pytest.raises(llm.LLMError, match="API key"):
        llm.make_llm(DEFAULTS, "cover").chat_json("", "", {"type": "object"})


def test_redo_keeps_clip(tmp_path, no_llm, monkeypatch):
    """火山欠费停下、充值以后补做：还按剪好的片段处理，不变成整场选片。"""
    from asoul_cut import outage

    cfg = _cfg(tmp_path)
    f = _video(tmp_path / "粗剪1.mp4", 2)
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    monkeypatch.setattr(outage, "probe", lambda c, p: True)
    monkeypatch.setattr(outage, "clear", lambda c, p: {"affected": [
        {"key": "x", "type": "prepare", "what": "剪好的片段", "redo": {"type": "prepare", "src": str(f), "style": None, "clip": True}}]})
    assert client.post("/api/outages/resume", json={"provider": "volcengine"}).status_code == 200
    rec = Recording.open(cfg, f, clip=True)
    for _ in range(100):
        if rec.has("candidates.json"):
            break
        time.sleep(0.05)
    assert rec.clip and store.load(rec)["candidates"][0]["whole"]


def _raw(tmp_path, cfg):
    """录播姬格式的整场录播（假的 3 秒），有弹幕 .xml。"""
    f = _video(tmp_path / "录制-22637261-20261004-202115-123-晚上好.flv")
    f.with_suffix(".xml").write_text('<?xml version="1.0"?><i><BililiveRecorderRecordInfo roomid="22637261" name="嘉然今天吃什么" '
                                     'title="晚上好" start_time="2026-10-04T20:21:15+08:00"/></i>', encoding="utf-8")
    return f


def test_full_recording_without_ai(tmp_path, no_llm):
    """整场录播不用 AI 挑：只转写，场次里有它、一条候选都没有；自己切一条就能出片，不起标题。还是原来那场的编号和房间。"""
    cfg = _cfg(tmp_path)
    rec = Recording.open(cfg, _raw(tmp_path, cfg))
    assert pipeline.prepare(rec, ai=False, log=lambda *a: None) == []
    assert rec.id == "22637261-20261004-202115" and rec.room == "22637261" and rec.no_ai and not rec.clip
    client = TestClient(create_app(cfg))
    assert client.get(f"/api/streams/{rec.id}").json()["no_ai"] is True
    c = client.post(f"/api/streams/{rec.id}/cands", json={"start": 0.2, "end": 2.8, "title": "自己切的"}).json()
    m = pipeline.finish_clip(rec, c["id"], log=lambda *a: None)
    assert m["title"] == "" and "晚上好" in m["desc"] and rec.p("clips", c["id"], "clip.mp4").is_file()
    pipeline.prepare(rec, ai=False, log=lambda *a: None)  # 再处理一次：自己切的还在
    assert [x["title"] for x in store.load(rec)["candidates"]] == ["自己切的"]


def test_ai_after_by_hand(tmp_path, no_llm, monkeypatch):
    """先自己切、后来要 AI 挑：重新处理就选片，自己切的留着。反过来，AI 挑过的不会被「不用 AI」清掉。"""
    cfg = _cfg(tmp_path)
    cfg["topics"]["enabled"] = False
    rec = Recording.open(cfg, _raw(tmp_path, cfg))
    pipeline.prepare(rec, ai=False, log=lambda *a: None)
    store.add_manual(rec, 0.1, 0.9, "自己切的")
    monkeypatch.setattr(highlight, "Finder", _finder())
    pipeline.prepare(rec, log=lambda *a: None)
    assert {c["title"] for c in store.load(rec)["candidates"]} == {"自己切的", "AI 挑的"} and not rec.no_ai
    pipeline.prepare(rec, ai=False, log=lambda *a: None)
    assert len(store.load(rec)["candidates"]) == 2 and not rec.no_ai


def test_only_asr_key(tmp_path, no_llm, monkeypatch):
    """只填火山的 key：设置算好了、列表接口说没有 AI、命令行跟直播和出片的检查都过；出片不自动起标题。"""
    from asoul_cut import setup

    monkeypatch.setattr(modules, "llm_ready", REAL_LLM_READY)
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(modules, "secret_section", lambda c, n: ({"api_key": "x"}, "local") if n == "volcengine" else ({}, ""))
    monkeypatch.setattr(setup, "secret_section", modules.secret_section)
    assert not modules.llm_ready(cfg, "highlight")
    row = next(r for r in modules.status(cfg) if r["name"] == "云端大模型（aliyun）")
    assert (row["group"], row["state"]) == ("可选", modules.OFF) and setup.status(cfg)["ready"]
    client = TestClient(create_app(cfg))
    assert client.get("/api/raw").json()["ai"] is False
    w = _raw(tmp_path, cfg)
    rec = Recording.open(cfg, w)
    asr.run_transcribe(rec)
    c = store.add_manual(rec, 0.2, 2.8, "自己切的")
    assert pipeline.finish_clip(rec, c["id"], log=lambda *a: None)["title"] == ""


def test_follow_without_llm_key(tmp_path, monkeypatch):
    """没填大模型的 key 跟直播：照常转写到完，一次模型都不问；直播中自己切的留着，记下没用 AI 挑（以后填了 key 再处理就会选片）。"""
    from test_outage import _follow_env, _Hl, _Tr

    monkeypatch.setattr(modules, "llm_ready", lambda cfg, task: False)
    hl, tr, said = _Hl(), _Tr(), []
    cfg, rec = _follow_env(tmp_path, monkeypatch, tr, hl)
    monkeypatch.setattr(topics, "Timeline", lambda *a, **k: pytest.fail("不该分话题"))
    real = follow.rush.clear

    def cut_once(r, upto):  # 转完第一块的时候人切了一条
        if not r.has("candidates.json"):
            store.add_manual(r, 5.0, 45.0, "自己切的")
        return real(r, upto)

    monkeypatch.setattr(follow.rush, "clear", cut_once)
    out = follow._follow(rec, idle_sec=1, force=False, log=said.append)
    assert [c["title"] for c in out] == ["自己切的"] and hl.asked == 0 and len(tr.calls) == 4
    assert rec.no_ai and not store.load(rec)["partial"] and any("没填大模型的 key" in s for s in said)
    assert rec.has("candidates.json") and rec.has("transcript.json")
