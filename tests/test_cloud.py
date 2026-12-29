"""云端转写相关的纯逻辑：弹幕热词、火山结果解析、补漏段、声纹认人、字幕草稿。不联网、不加载模型。"""

import numpy as np

from asoul_cut import hotwords as hw
from asoul_cut import subdraft as sd
from asoul_cut import voiceprint as vp
from asoul_cut.asr import vad
from asoul_cut.asr import volcengine as volc
from asoul_cut.config import load_config


def _dm(t, x, u):
    return {"t": t, "k": "dm", "x": x, "u": u}


def test_danmaku_hotwords():
    ev = [_dm(10 + i, "运镜驼伟大", f"u{i}") for i in range(5)]
    ev += [_dm(12 + i, "哈哈哈哈", f"v{i}") for i in range(9)]
    ev += [_dm(13 + i, "[嘉然2.0_嘿嘿嘿嘿]", f"w{i}") for i in range(9)]
    ev += [_dm(14, "翻跳", "x1"), _dm(15, "翻跳", "x1"), _dm(16, "翻跳", "x1")]  # 同一个人刷三次只算一次
    ev += [_dm(15 + i, "可爱捏", f"y{i}") for i in range(6)]
    got = hw.from_danmaku(ev, 0, 30, delay=6, min_count=3)
    assert "运镜驼" in got  # 「运镜驼伟大」去掉反应词后的部分；碎片「镜驼」「运镜」被更长的吸收
    assert "镜驼" not in got
    assert not any("哈" in g or "嘿" in g or "爱捏" in g or "翻跳" in g for g in got)
    # 时间窗外的不算
    assert hw.from_danmaku(ev, 100, 130, delay=6) == []


def test_hotwords_cap():
    cfg = load_config()
    cfg["asr"]["hotword_max"] = len(cfg["asr"]["hotwords"]) + 2
    ev = [_dm(5 + i % 20, w, f"u{i}") for i, w in enumerate(["达美乐", "鸳鸯侣", "甜心格格", "撕嘴皮"] * 5)]
    words = hw.for_window(cfg, ev, 0, 30)
    assert words[: len(cfg["asr"]["hotwords"])] == cfg["asr"]["hotwords"]
    assert len(words) == cfg["asr"]["hotword_max"]


RAW = {"result": {"utterances": [
    {"text": "对，纯手搓。", "start_time": 1000, "end_time": 2500, "additions": {"speaker": "2"},
     "words": [{"text": "对", "start_time": 1000, "end_time": 1200}, {"text": " ", "start_time": -1, "end_time": -1},
               {"text": "纯", "start_time": 1500, "end_time": 1700}, {"text": "手", "start_time": 1700, "end_time": 1900},
               {"text": "搓", "start_time": 1900, "end_time": 2500}]},
    {"text": "", "start_time": 3000, "end_time": 3100, "words": []},
]}}


def test_volc_parse():
    segs = volc.parse(RAW, 100.0, "60")
    assert len(segs) == 1
    s = segs[0]
    assert s["spk"] == "60:2" and s["s"] == 101.0 and s["e"] == 102.5
    assert [w[2] for w in s["w"]] == ["对，", "纯", "手", "搓。"]  # 标点挂到前一个字后面，占位的空格丢掉
    assert s["w"][1][0] == 101.5


def test_volc_split_long():
    text = "我们本来本来其实不是这个编舞，但是我们找到那个原本看上的那个编舞呢，后面发现那个老师说暂时不开放翻跳。"
    words = [{"text": c, "start_time": i * 200, "end_time": i * 200 + 180}
             for i, c in enumerate(c for c in text if c not in "，。")]
    raw = {"result": {"utterances": [{"text": text, "start_time": 0, "end_time": len(words) * 200,
                                      "additions": {"speaker": "1"}, "words": words}]}}
    segs = volc.parse(raw, 0.0, "0")
    assert len(segs) >= 2 and all(len(s["t"]) <= volc.MAX_SENT for s in segs)
    assert "".join(s["t"] for s in segs) == text
    assert segs[0]["t"].endswith("，")  # 在标点处切


def test_volc_split_gap():
    # ASMR 场：隔着几十秒道具声的两截话被并成一句，按字间长空档切开；英文单词之间留空格
    def w(c, t):
        return {"text": c, "start_time": int(t * 1000), "end_time": int(t * 1000) + 200}

    words = [w("是", 0), w("麻", 0.3), w("将", 0.6), w("我", 59.0), w("怎", 59.3), w("么", 59.6),
             w("Oh", 62.0), w("my", 62.3), w("god", 62.6)]
    raw = {"result": {"utterances": [{"text": "是麻将，我怎么 Oh my god。", "start_time": 0, "end_time": 62800,
                                      "additions": {"speaker": "1"}, "words": words}]}}
    segs = volc.parse(raw, 100.0, "0")
    assert [s["t"] for s in segs] == ["是麻将，", "我怎么", "Oh my god。"]
    assert segs[1]["s"] == 159.0 and segs[1]["e"] == 159.8 and segs[2]["spk"] == "0:1"
    # 正常的停顿（不到 2 秒）不切
    raw["result"]["utterances"][0]["words"] = [w(c, i * 0.3) for i, c in enumerate("是麻将我怎么")]
    raw["result"]["utterances"][0]["text"] = "是麻将，我怎么。"
    assert [s["t"] for s in volc.parse(raw, 0.0, "0")] == ["是麻将，我怎么。"]


def _db(x):
    return 20 * np.log10(np.sqrt(np.mean(x.astype(np.float64) ** 2)))


def test_lift_quiet():
    sr = volc.SR
    rng = np.random.default_rng(0)
    loud = rng.normal(0, 0.06, sr * 40).astype(np.float32)  # 约 −24 dB：正常说话
    quiet = rng.normal(0, 0.003, sr * 40).astype(np.float32)  # 约 −50 dB：耳语
    assert np.array_equal(volc.lift_quiet(loud), loud)  # 够响的一个样本都不动
    audio = np.concatenate([loud, quiet])
    y = volc.lift_quiet(audio)
    assert len(y) == len(audio) and np.abs(y).max() <= 1.0
    assert np.array_equal(y[: sr * 30], audio[: sr * 30])  # 离轻声段 5 秒以外的响段不受影响
    assert abs(_db(y[sr * 50 :]) - volc.LIFT_TARGET_DB) < 1.0  # 轻声段拉到目标音量
    # 静音（只有底噪）最多拉高 LIFT_MAX_DB
    hiss = rng.normal(0, 0.0001, sr * 20).astype(np.float32)
    assert abs(_db(volc.lift_quiet(hiss)) - _db(hiss) - volc.LIFT_MAX_DB) < 0.5


def test_encode_ogg_normalize(monkeypatch):
    lifted = []
    monkeypatch.setattr(volc, "lift_quiet", lambda a: lifted.append(len(a)) or a)

    class R:
        stdout = np.zeros(800, dtype="<i2").tobytes()

    monkeypatch.setattr(volc.subprocess, "run", lambda cmd, **k: R())
    cfg = load_config()
    volc.encode_ogg(cfg, audio=np.zeros(1600, dtype=np.float32))
    volc.encode_ogg(cfg, wav="x.wav", t0=3.0, dur=5.0)
    assert lifted == [1600, 800]  # 默认两种输入都先拉高轻声
    cfg["asr"]["volcengine"]["normalize"] = False
    volc.encode_ogg(cfg, audio=np.zeros(1600, dtype=np.float32))
    assert len(lifted) == 2


def test_split_points_quiet():
    sr = volc.SR
    audio = np.random.default_rng(0).normal(0, 0.1, sr * 250).astype(np.float32)
    audio[sr * 103 : sr * 104] = 0  # 100 秒附近有一段安静
    pts = volc.split_points(audio, 100)
    assert pts[0] == 0 and pts[-1] == len(audio)
    assert 103 * sr <= pts[1] <= 104 * sr


def test_vad_runs():
    mask = np.zeros(100, dtype=bool)
    mask[10:40] = True
    mask[42:50] = True  # 两帧的空隙（64 ms）连起来
    mask[80:83] = True  # 太短
    got = vad.runs(mask, min_len=0.5)
    assert len(got) == 1 and abs(got[0][0] - 10 * vad.FRAME) < 1e-9 and abs(got[0][1] - 50 * vad.FRAME) < 1e-9


class FakeClient:
    """第一次「漏掉」中间一段；重送的请求返回漏段里的句子。"""

    def __init__(self):
        self.calls = []

    def recognize(self, ogg, dur, hotwords, prev_text=""):
        self.calls.append(dur)
        return {"result": {"utterances": [{"text": "补回来了", "start_time": 20000, "end_time": 22000,
                                           "additions": {"speaker": "1"},
                                           "words": [{"text": c, "start_time": 20000 + i * 500,
                                                      "end_time": 20400 + i * 500} for i, c in enumerate("补回来了")]}]}}


def test_fill_gaps(monkeypatch):
    cfg = load_config()
    sr = volc.SR
    audio = np.zeros(sr * 60, dtype=np.float32)
    prob = np.zeros(len(audio) // 512)
    prob[int(5 / vad.FRAME) : int(45 / vad.FRAME)] = 0.9  # 5~45 秒都在说话
    monkeypatch.setattr(vad, "speech_prob", lambda a: prob)
    monkeypatch.setattr(volc, "encode_ogg", lambda cfg, audio=None, **k: b"")
    segs = [{"s": 1005.0, "e": 1030.0, "t": "前面", "spk": "0:1",
             "w": [[1005.0 + i * 0.5, 1005.4 + i * 0.5, "字"] for i in range(50)]}]
    cl = FakeClient()
    out = volc.fill_gaps(cl, cfg, audio, 1000.0, segs, [], "0", log=lambda m: None)
    # 漏段约 30~45 秒：往前多带 15 秒、往后 10 秒重送（约 15~55 秒），回来的句子在请求里 20~22 秒 → 整场约 1035 秒，落在漏段里
    assert len(cl.calls) == 1 and 39.0 < cl.calls[0] < 42.0
    assert [s["t"] for s in out] == ["前面", "补回来了"]
    assert out[1]["spk"] == "0r0:1" and 1034.5 < out[1]["s"] < 1036.0


def _bank(**vecs):
    bank = {}
    for m, v in vecs.items():
        vp.add_to_bank(bank, m, [vp.unit(np.asarray(v, dtype=float))], [5.0], "测试")
    return bank


def test_voiceprint_match():
    bank = _bank(嘉然=[1, 0, 0], 贝拉=[0, 1, 0], 乃琳=[0, 0, 1])
    who, best, scores = vp.match(vp.unit(np.array([0.9, 0.1, 0.0])), bank, 0.75, 0.05)
    assert who == "嘉然" and best > 0.9 and scores[0][0] == "嘉然"
    who, _, _ = vp.match(vp.unit(np.array([1.0, 1.0, 0.0])), bank, 0.75, 0.05)  # 夹在两人中间：不硬猜
    assert who == vp.UNKNOWN
    # 加权平均：再加一段同一成员的声纹，库里的向量往新的方向挪、仍是单位向量
    vp.add_to_bank(bank, "嘉然", [vp.unit(np.array([0.0, 0.0, 1.0]))], [5.0], "另一场")
    e = np.asarray(bank["嘉然"]["emb"])
    assert abs(np.linalg.norm(e) - 1) < 1e-6 and bank["嘉然"]["sources"] == ["测试", "另一场"]


def test_clean_segments():
    segs = [{"s": 0.0, "e": 3.0, "spk": "a"}, {"s": 2.5, "e": 4.0, "spk": "b"}, {"s": 5.0, "e": 7.0, "spk": "a"},
            {"s": 8.0, "e": 8.5, "spk": "b"}]
    got = vp.clean_segments(segs, "spk", 1.0)
    assert [(s["s"], s["spk"]) for s in got] == [(5.0, "a")]  # 前两句互相重叠，最后一句太短


def test_resegment_and_timing():
    segs = [
        {"s": 0.0, "e": 2.0, "t": "", "spk": "0:1", "member": "乃琳",
         "w": [[0.0 + i * 0.1, 0.1 + i * 0.1, c] for i, c in enumerate("我们本来跳的不是这一支，")]},
        {"s": 3.0, "e": 3.6, "t": "", "spk": "0:2", "member": "贝拉", "w": [[3.0, 3.3, "啊"], [3.3, 3.6, "对。"]]},
    ]
    lines = sd.make_lines(segs, timing=False)
    assert [(x["t"], x["member"], x["label"]) for x in lines] == [("我们本来跳的不是这一支，", "乃琳", "0:1"),
                                                                ("啊对。", "贝拉", "0:2")]
    # 起点吸到 0.15 秒内的开口处；没人说话的行标「待查」；每行至少 0.6 秒
    prob = np.zeros(200)
    prob[int(2.9 / sd.FRAME) : int(4.0 / sd.FRAME)] = 0.9
    out = sd.adjust_timing(lines, prob)
    assert out[0].get("flag") == "待查"
    assert abs(out[1]["s"] - int(2.9 / sd.FRAME) * sd.FRAME) < 1e-6
    assert out[1]["e"] - out[1]["s"] >= 0.6


def test_draft_ass(tmp_path):
    lines = [{"s": 1.0, "e": 2.0, "t": "你好，世界", "member": "嘉然", "label": "0:1"},
             {"s": 1.5, "e": 2.5, "t": "对", "member": None, "label": "0:2", "flag": "待查"}]
    sd.write_draft_ass(lines, tmp_path / "d.ass", load_config()["subtitle"]["colors"], video="clip.mp4")
    text = (tmp_path / "d.ass").read_text(encoding="utf-8-sig")
    assert "Style: 嘉然," in text and "Style: 待定," in text and "Style: 其他," in text
    assert "Dialogue: 0,0:00:01.00,0:00:02.00,嘉然,0:1,0,0,0,,你好 世界" in text
    assert "Dialogue: 0,0:00:01.50,0:00:02.50,待定,0:2,0,0,0,待查,对" in text  # 允许重叠
    assert "Video File: clip.mp4" in text
    # 评测用的读法读得回来
    back = sd.parse_ass(tmp_path / "d.ass")
    assert [(x["spk"], x["t"]) for x in back] == [("嘉然", "你好 世界"), (None, "对")]


def test_burn_member_colors(tmp_path):
    from asoul_cut.transcript import write_ass

    segs = [{"s": 0.0, "e": 1.0, "t": "嗨", "member": "贝拉"}, {"s": 1.0, "e": 2.0, "t": "嗯", "member": "待定"}]
    write_ass(segs, tmp_path / "a.ass", 1920, 1080, "Microsoft YaHei",
              member_colors={"通用": "#292929", "贝拉": "#BD7D74"})
    text = (tmp_path / "a.ass").read_text(encoding="utf-8-sig")
    assert "Style: 贝拉," in text and "Style: 通用," not in text
    assert ",贝拉,,0,0,0,,嗨" in text and ",Default,,0,0,0,,嗯" in text
