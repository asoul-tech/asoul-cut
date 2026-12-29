"""跟直播、接收端不再静默卡住 / 丢东西。"""

from test_hook_adopt import FakeRunner, _cfg, _flv

from asoul_cut import follow
from asoul_cut.hook import Hook, Runner
from asoul_cut.session import load_json, save_json, work_dir_for


def test_grown_after_idle(tmp_path):
    """上次等不到新数据收的尾（ended = idle）、文件后来又写长了：返回又长了几秒；录播姬说写完了收的尾不算。"""
    cfg = _cfg(tmp_path)
    w = tmp_path / "w"
    w.mkdir()
    save_json(w / "live.json", {"status": "done", "ended": "idle", "covered": 100.0})
    assert follow.grown_after_idle(cfg, w, tmp_path / "x.flv", 400.0) == 300.0
    assert follow.grown_after_idle(cfg, w, tmp_path / "x.flv", 400_000_000.0 / 1000) == 400_000.0 - 100.0
    assert follow.grown_after_idle(cfg, w, tmp_path / "x.flv", 120.0) == 0.0  # 不到 30 秒不算
    save_json(w / "live.json", {"status": "done", "ended": "closed", "covered": 100.0})
    assert follow.grown_after_idle(cfg, w, tmp_path / "x.flv", 400.0) == 0.0
    save_json(w / "live.json", {"status": "running"})
    assert follow.grown_after_idle(cfg, w, tmp_path / "x.flv", 400.0) == 0.0


def test_file_closed_resumes_after_idle(tmp_path):
    """录播姬「文件写完」时，跟直播早先当成录完了、文件后来又录了一大段：接着跟。"""
    cfg = _cfg(tmp_path)
    src = _flv(tmp_path, 0, 30)
    r = FakeRunner(cfg)
    h = Hook(cfg, r, log=lambda s: None)
    work = work_dir_for(cfg, src)
    work.mkdir(parents=True, exist_ok=True)
    save_json(work / "live.json", {"status": "done", "ended": "idle", "covered": 600.0})
    ev = {"EventType": "FileClosed", "EventId": "e1",
          "EventData": {"RoomId": 22625027, "RelativePath": str(src.relative_to(tmp_path / "rec")), "Duration": 1800.0, "FileSize": 1}}
    assert "接着跟" in h.handle(ev)
    assert r.submitted == [(src.name, "录制卡住后又写了一段")]
    assert load_json(work / "closed.json")["duration"] == 1800.0


def test_event_retried_after_error(tmp_path, monkeypatch):
    """处理事件出错（写不进工作目录）：这个事件不算收过，录播姬重试过来照样处理。"""
    cfg = _cfg(tmp_path)
    src = _flv(tmp_path, 0, 30)
    h = Hook(cfg, FakeRunner(cfg), log=lambda s: None)
    ev = {"EventType": "FileClosed", "EventId": "e2", "EventData": {"RoomId": 22625027, "RelativePath": str(src.relative_to(tmp_path / "rec"))}}
    calls = []

    def boom(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("磁盘满了")
        return "已记录"

    monkeypatch.setattr(h, "_dispatch", boom)
    try:
        h.handle(ev)
    except OSError:
        pass
    assert h.handle(ev) != "重复事件，已忽略" and len(calls) == 2
    assert h.handle(ev) == "重复事件，已忽略"


def test_resume_rebuilds_broken_live(tmp_path):
    """断电时 live.json 没写完：转写还在就重写一份「没跑完」的、排上续跑；原来直接跳过、又被当成处理过。"""
    cfg = _cfg(tmp_path)
    src = _flv(tmp_path, 0, 30)
    work = work_dir_for(cfg, src)
    work.mkdir(parents=True, exist_ok=True)
    save_json(work / "meta.json", {"source": str(src), "duration": 100.0})
    save_json(work / "transcript.json", {"segments": [], "covered": 50.0})
    (work / "live.json").write_text('{"status": "runn', encoding="utf-8")
    logs = []
    r = Runner(cfg, None, logs.append)
    subs = []
    r.submit = lambda s, why: subs.append((s.name, why)) or {}
    r.resume_unfinished()
    assert subs == [(src.name, "续跑")] and load_json(work / "live.json")["rebuilt"]
    assert any("live.json" in s and "接着跟" in s for s in logs)
    # 转写也坏了：说一声怎么办，不排
    (work / "live.json").write_text("{", encoding="utf-8")
    (work / "transcript.json").write_text("{", encoding="utf-8")
    subs.clear()
    r.resume_unfinished()
    assert subs == [] and any("重新转写" in s for s in logs)


def test_ffmpeg_tail(tmp_path):
    (tmp_path / follow.FFMPEG_LOG).write_text("a\n\nOutput file #0 does not contain any stream\n", encoding="utf-8")
    assert follow.ffmpeg_tail(tmp_path) == "a；Output file #0 does not contain any stream"
    assert follow.ffmpeg_tail(tmp_path / "没有") == ""


def test_load_wav_reads_past_stale_header(tmp_path):
    """跟直播被杀掉时 audio.wav 头里的长度没回填：按文件实际大小读到结尾。"""
    import wave

    import numpy as np

    from asoul_cut.asr.qwen3 import load_wav

    p = tmp_path / "a.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(np.ones(16000, np.int16).tobytes())
    with open(p, "ab") as f:
        f.write(np.ones(8000, np.int16).tobytes())
    assert len(load_wav(p)) == 24000


def test_broken_voiceprint_bank(tmp_path):
    """声纹库写坏了：当成空的（不认人），不让跟直播一启动就崩；save_bank 先写临时文件再换上。"""
    import copy

    from asoul_cut import voiceprint as vp
    from asoul_cut.config import DEFAULTS

    cfg = copy.deepcopy(DEFAULTS)
    cfg["voiceprint"]["file"] = str(tmp_path / "vp.json")
    (tmp_path / "vp.json").write_text('{"嘉然": {"emb": [0.1, ', encoding="utf-8")
    assert vp.load_bank(cfg) == {}
    vp.save_bank(cfg, {"嘉然": {"emb": [0.1], "n": 1, "sec": 2.0}})
    assert vp.load_bank(cfg)["嘉然"]["n"] == 1 and not list(tmp_path.glob("*.tmp"))
