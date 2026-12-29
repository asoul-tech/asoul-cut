"""补漏也没补回来的段记下来、只重转这一段。"""

import copy

import numpy as np
from fastapi.testclient import TestClient

from asoul_cut import asr
from asoul_cut.asr import vad
from asoul_cut.asr import volcengine as volc
from asoul_cut.config import DEFAULTS, load_config
from asoul_cut.session import Recording, load_json, save_json


class Silent:
    """重送也没字（笑声、音乐被 VAD 当成说话）。"""

    def recognize(self, ogg, dur, hotwords, prev_text=""):
        return {"result": {"utterances": []}}


def test_fill_gaps_left(monkeypatch):
    cfg = load_config()
    audio = np.zeros(volc.SR * 60, dtype=np.float32)
    prob = np.zeros(len(audio) // 512)
    prob[int(5 / vad.FRAME): int(45 / vad.FRAME)] = 0.9
    monkeypatch.setattr(vad, "speech_prob", lambda a: prob)
    monkeypatch.setattr(volc, "encode_ogg", lambda cfg, audio=None, **k: b"")
    segs = [{"s": 1005.0, "e": 1030.0, "t": "前面", "w": [[1005.0 + i * 0.5, 1005.4 + i * 0.5, "字"] for i in range(50)]}]
    left = []
    out = volc.fill_gaps(Silent(), cfg, audio, 1000.0, segs, [], "0", log=lambda m: None, left=left)
    assert out == segs and len(left) == 1 and 1029 < left[0][0] < 1032 and 1044 < left[0][1] < 1046


def _rec(tmp_path, origin=None) -> Recording:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    src = tmp_path / "录制-22625027-20261115-173151-001-测试.flv"
    src.write_bytes(b"")
    work = tmp_path / "work" / "22625027-20261115-173151"
    work.mkdir(parents=True)
    rec = Recording(src=src, work=work, cfg=cfg)
    save_json(rec.p("meta.json"), {"duration": 300.0, "source": str(src), "record_info": {"roomid": "22625027"}})
    segs = [{"s": float(t), "e": t + 4.0, "t": f"第{t}秒", "spk": "0:1"} for t in range(0, 300, 10)]
    t = {"backend": "volcengine", "segments": segs, "unheard": [[95.0, 120.0], [200.0, 210.0]]}
    if origin:
        t["origin"] = origin
    save_json(rec.p("transcript.json"), t)
    (rec.work / "audio.wav").write_bytes(b"")
    return rec


def test_transcribe_checkpoint(tmp_path, monkeypatch):
    """整场转写每块转完就存（transcript_parts.json）：中途一块失败（没钱、断网），再转时转好的块直接用、不再花钱。"""
    import pytest

    class FakeTr:
        def __init__(self, cfg, log=print, **k):
            self.client, self.unheard = type("C", (), {"sent_sec": 0.0})(), []

        def fallback(self, block, t0, e):
            raise e

        def close(self):
            pass

    sent, fail = [], {"at": 600.0}

    def rec_audio(client, cfg, block, t0, words, tag, log=print, left=None):
        if t0 == fail["at"]:
            raise volc.ApiError("火山识别失败（余额不足）", kind="money")
        sent.append(t0)
        return [{"s": t0 + 1, "e": t0 + 2, "t": f"块{t0:.0f}"}]

    cfg = load_config()
    cfg["asr"]["volcengine"]["offline_chunk_sec"] = 300
    cfg["asr"]["volcengine"]["workers"] = 1
    monkeypatch.setattr(volc, "Transcriber", FakeTr)
    monkeypatch.setattr(volc, "recognize_audio", rec_audio)
    monkeypatch.setattr(volc, "split_points", lambda audio, chunk, search_sec=10.0: [0, 300 * 16000, 600 * 16000, 900 * 16000])
    audio = np.zeros(900 * 16000, dtype=np.float32)
    ck = tmp_path / "transcript_parts.json"
    with pytest.raises(volc.ApiError):
        volc.transcribe(None, cfg, lambda s: None, audio=audio, ckpt=ck)
    assert sent == [0.0, 300.0] and ck.exists()
    fail["at"] = -1
    sent.clear()
    out = volc.transcribe(None, cfg, lambda s: None, audio=audio, ckpt=ck)
    assert sent == [600.0] and [s["t"] for s in out] == ["块0", "块300", "块600"]
