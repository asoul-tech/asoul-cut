"""可选模块：默认都关、配了才用；开了却缺依赖时跳过并提示，不挡转写和出片。不联网、不加载模型。"""

import numpy as np
import pytest

from asoul_cut import asr
from asoul_cut import modules
from asoul_cut import subdraft as sd
from asoul_cut import voiceprint as vp
from asoul_cut.asr import vad
from asoul_cut.asr import volcengine as volc
from asoul_cut.config import load_config


def _defaults(tmp_path):
    return load_config(tmp_path / "没有这个文件.toml")  # 只用代码里的默认值，不读本机 config.toml


def test_local_modules_off_by_default(tmp_path):
    cfg = _defaults(tmp_path)
    assert cfg["asr"]["backend"] == "volcengine" and cfg["asr"]["volcengine"]["fallback"] == ""
    assert cfg["render"]["video_codec"] == "auto"  # 出片编码默认自动挑（没试过显卡之前算关）
    logs = []
    assert vp.load(cfg, logs.append) is None and logs == []  # 没开：不提示
    assert not vad.enabled(cfg, logs.append) and logs == []
    rows = {r["name"]: r["state"] for r in modules.status(cfg)}
    for name in ("声纹认成员", "VAD（补漏段、草稿起点）", "本地转写", "显卡编码", "本地大模型（Ollama）", "AI 校对", "网络访问"):
        assert rows[name] == modules.OFF, name
    assert {"ffmpeg", "云端转写（火山）", "云端大模型（aliyun）"} == {r["name"] for r in modules.status(cfg) if r["group"] == "必需"}


def test_voiceprint_enabled_but_missing(tmp_path, monkeypatch):
    cfg = _defaults(tmp_path)
    cfg["voiceprint"].update(enabled=True, file=str(tmp_path / "voiceprints.json"))
    logs = []
    monkeypatch.setattr(vp, "deps_ready", lambda: False)
    assert vp.load(cfg, logs.append) is None and "onnxruntime" in logs[-1]
    monkeypatch.setattr(vp, "deps_ready", lambda: True)
    assert vp.load(cfg, logs.append) is None and "声纹库是空的" in logs[-1]
    vp.save_bank(cfg, {"嘉然": {"emb": [1.0], "n": 1, "sec": 5.0, "sources": []}})
    monkeypatch.setattr(vp, "MODEL", str(tmp_path / "wespeaker.onnx"))

    def broken(cfg):
        raise OSError("读不了模型文件")

    monkeypatch.setattr(vp, "Embedder", broken)
    assert vp.load(cfg, logs.append) is None and "拷过来" in logs[-1]
    row = next(r for r in modules.status(cfg) if r["name"] == "声纹认成员")
    assert row["state"] == modules.MISSING and "没有声纹模型" in row["note"]
    (tmp_path / "wespeaker.onnx").write_bytes(b"x")
    row = next(r for r in modules.status(cfg) if r["name"] == "声纹认成员")
    assert row["state"] == modules.ON


def test_voiceprint_auto_needs_everything(tmp_path, monkeypatch):
    """默认 auto：模型、声纹库、onnxruntime 都有就用；缺一样当没开，不提示。"""
    cfg = _defaults(tmp_path)
    assert cfg["voiceprint"]["enabled"] == "auto"
    bank_file, model = tmp_path / "声纹库.json", tmp_path / "wespeaker.onnx"
    cfg["voiceprint"]["file"] = str(bank_file)
    monkeypatch.setattr(vp, "MODEL", str(model))
    monkeypatch.setattr(vp, "deps_ready", lambda: True)
    monkeypatch.setattr(vp, "Embedder", lambda cfg: "模型")
    logs = []
    assert vp.load(cfg, logs.append) is None and logs == []  # 什么都没有
    bank_file.write_text('{"嘉然": {"emb": [1.0], "n": 1, "sec": 5.0, "sources": []}}', encoding="utf-8")
    assert vp.load(cfg, logs.append) is None and logs == []  # 还缺模型
    model.write_bytes(b"x")
    bank, emb = vp.load(cfg, logs.append)
    assert list(bank) == ["嘉然"] and emb == "模型" and logs == []
    monkeypatch.setattr(vp, "deps_ready", lambda: False)  # 只打了更新包、没有 onnxruntime
    assert vp.load(cfg, logs.append) is None and logs == []
    monkeypatch.setattr(vp, "deps_ready", lambda: True)
    cfg["voiceprint"]["enabled"] = False
    assert vp.load(cfg, logs.append) is None


def test_own_bank_wins_over_bundled(tmp_path, monkeypatch):
    """没有自己的声纹库时用发布包带的；注册写到自己的那份，不改包里的。"""
    cfg = _defaults(tmp_path)
    own, bundled = tmp_path / "自己的.json", tmp_path / "包里的.json"
    cfg["voiceprint"]["file"] = str(own)
    monkeypatch.setattr(vp, "BUNDLED_BANK", str(bundled))
    bundled.write_text('{"嘉然": {"emb": [1.0, 0.0], "n": 1, "sec": 5.0, "sources": []}}', encoding="utf-8")
    bank = vp.load_bank(cfg)
    assert list(bank) == ["嘉然"]
    vp.add_to_bank(bank, "小明", [np.array([0.0, 1.0])], [5.0], "一场")
    vp.save_bank(cfg, bank)
    assert own.exists() and set(vp.load_bank(cfg)) == {"嘉然", "小明"}  # 加了自己的人，包里带的还在
    assert "小明" not in bundled.read_text(encoding="utf-8")


def test_fbank_same_as_torchaudio():
    """numpy 算的 fbank 要和 pyannote 用的 kaldi.fbank 一样，两边注册的声纹库才能通用。"""
    torch = pytest.importorskip("torch")
    kaldi = pytest.importorskip("torchaudio.compliance.kaldi")
    x = np.random.default_rng(0).normal(0, 0.05, 16000 * 3).astype(np.float32)
    ref = kaldi.fbank(torch.from_numpy(x)[None] * 32768, num_mel_bins=80, frame_length=25, frame_shift=10, dither=0.0,
                      window_type="hamming", use_energy=False).numpy()
    ref -= ref.mean(axis=0, keepdims=True)
    got = vp.fbank(x)
    assert got.shape == ref.shape and np.abs(got - ref).max() < 0.02


class OneShot:
    def recognize(self, ogg, dur, hotwords, prev_text=""):
        return {"result": {"utterances": [{"text": "你好", "start_time": 0, "end_time": 1000,
                                           "words": [{"text": "你", "start_time": 0, "end_time": 500},
                                                     {"text": "好", "start_time": 500, "end_time": 1000}]}]}}


def test_fill_gaps_only_with_vad(tmp_path, monkeypatch):
    cfg = _defaults(tmp_path)
    called = []
    monkeypatch.setattr(volc, "encode_ogg", lambda cfg, audio=None, **k: b"")
    monkeypatch.setattr(volc, "fill_gaps", lambda *a, **k: called.append(1) or a[4])
    audio = np.zeros(volc.SR * 5, dtype=np.float32)
    logs = []
    volc.recognize_audio(OneShot(), cfg, audio, 0.0, [], "0", log=logs.append)
    assert called == [] and logs == []
    cfg["vad"]["enabled"] = True  # 明说要开、却跑不了（没有 onnxruntime + 模型，也没装 silero-vad）：跳过，只提示一次
    monkeypatch.setattr(vad, "_warned", False)
    volc.recognize_audio(OneShot(), cfg, audio, 0.0, [], "0", log=logs.append)
    volc.recognize_audio(OneShot(), cfg, audio, 0.0, [], "0", log=logs.append)
    assert called == [] and len(logs) == 1 and "silero" in logs[0]
    monkeypatch.setattr(vad, "backend", lambda: "onnx")
    volc.recognize_audio(OneShot(), cfg, audio, 0.0, [], "0", log=logs.append)
    assert called == [1]
    # 默认 auto：能跑就用、跑不了不提示
    cfg["vad"]["enabled"] = "auto"
    volc.recognize_audio(OneShot(), cfg, audio, 0.0, [], "0", log=logs.append)
    assert called == [1, 1]
    monkeypatch.setattr(vad, "backend", lambda: "")
    volc.recognize_audio(OneShot(), cfg, audio, 0.0, [], "0", log=logs.append)
    assert called == [1, 1] and len(logs) == 1


def test_local_asr_not_installed(tmp_path, monkeypatch):
    cfg = _defaults(tmp_path)
    cfg["asr"]["backend"] = "qwen3"
    monkeypatch.setattr(asr, "local_ready", lambda b: False)
    with pytest.raises(SystemExit, match=r"\.\[asr\]"):
        asr.check_backend(cfg)
    # 火山失败时的兜底：没装本地模块就照样报原来的错
    cfg["asr"].update(backend="volcengine")
    cfg["asr"]["volcengine"]["fallback"] = "qwen3"
    tr = volc.Transcriber.__new__(volc.Transcriber)
    tr.cfg, tr.log, tr.live = cfg, lambda m: None, False
    err = volc.ApiError("接口一直失败")
    with pytest.raises(volc.ApiError):
        tr.fallback(np.zeros(10, dtype=np.float32), 0.0, err)


def test_broken_danmaku_xml(tmp_path):
    """录播姬被强退时 XML 没闭合、最后一行写了一半：退回按行读，不让整条流水线崩。"""
    from asoul_cut.danmaku import parse_xml

    x = tmp_path / "a.xml"
    x.write_text('<?xml version="1.0" encoding="utf-8"?>\n<i>\n'
                 '  <d p="1.5,1,25,16777215,0,0,1,0" user="a">好耶</d>\n'
                 '  <d p="3.0,1,25,16777215,0,0,2,0" user="b">草</d>\n'
                 '  <d p="4.0,1,25,1677', encoding="utf-8")
    logs = []
    got = parse_xml(x, logs.append)
    assert [e["t"] for e in got] == [1.5, 3.0] and "按行读" in logs[0]


def test_draft_style_without_voiceprint(tmp_path):
    lines = [{"s": 1.0, "e": 2.0, "t": "没认过成员", "member": None, "label": "0:1"},
             {"s": 3.0, "e": 4.0, "t": "认不准", "member": "待定", "label": "0:2"},
             {"s": 5.0, "e": 6.0, "t": "串门的", "member": "嘉然", "label": "0:3"}]
    colors = load_config(tmp_path / "没有这个文件.toml")["subtitle"]["colors"]
    sd.write_draft_ass(lines, tmp_path / "d.ass", colors, default="乃琳")  # 单播：没认过成员的就是主播
    text = (tmp_path / "d.ass").read_text(encoding="utf-8-sig")
    assert ",乃琳,0:1," in text and ",待定,0:2," in text and ",嘉然,0:3," in text
    sd.write_draft_ass(lines, tmp_path / "t.ass", colors)  # 团播：都标「待定」，Name 栏的编号留给人工
    text = (tmp_path / "t.ass").read_text(encoding="utf-8-sig")
    assert ",待定,0:1," in text and ",嘉然,0:3," in text
