"""长片段：
- 短切片的选片一字不动；每个窗口问完以后再问一次长片段，给更长的转写 + 已经推荐过的切片，只要结尾落在新录的那段里的；
- 长片段单独一类：不参加短切片的去重 / 合并 / 前 K 个；
- 回扣串：话题时间线里被回扣连起来的几个话题拼成一个多段候选。LLM 一律用假的。"""

import threading

from test_cut import _finder as _base_finder
from test_title import FakeLLM

from asoul_cut import config, follow, highlight, styles, topics
from asoul_cut.highlight import LONG

SEGS = [{"s": 20.0 * i, "e": 20.0 * i + 15, "t": f"第{i}句话"} for i in range(80)]  # 0～1600 秒，每 20 秒一句


def _finder(tmp_path, llm, duration=1600.0):
    f = _base_finder(tmp_path, llm)
    f.log_lock = threading.Lock()
    f.segs, f.duration, f.style, f.rules = SEGS, duration, styles.resolve(f.cfg), "（选片标准）"
    f.flag = lambda c: c
    return f


def _topic(i, a, b, title, refs=(), kind="杂谈"):
    return {"id": i, "start_line": a, "end_line": b, "start": SEGS[a]["s"], "end": SEGS[b]["e"], "title": title,
            "summary": f"{title}的摘要", "kind": kind, "refs": list(refs)}


def _hl(a, b, title="t", covers=()):
    return {"start_line": a, "end_line": b, "title": title, "summary": "s", "reason": "r", "category": "真情流露", "score": 8,
            "covers": list(covers)}


def test_defaults_keep_short_clips():
    h = config.DEFAULTS["highlight"]
    assert (h["window_sec"], h["overlap_sec"], h["max_clip_sec"], h["per_window"]) == (480, 120, 300, 4)  # 短切片照旧
    assert h["long"] and h["long_window_sec"] == 1200 and h["long_min_sec"] == 120 and h["long_max_sec"] == 900


def test_short_prompt_unchanged(tmp_path):
    """短切片的提示词里没有长片段的东西（ask 没动）。"""
    llm = FakeLLM({"highlights": []})
    f = _finder(tmp_path, llm)
    f.ask(720.0, 1200.0, max_n=4)
    p = llm.prompts[0]
    assert "长片段" not in p and "已经推荐过的切片" not in p
    assert "下面是直播 00:12:00–00:20:00 的语音转写" in p and "0 到 4 个值得切的片段" in p


def test_long_ask_sees_back_and_existing(tmp_path):
    llm = FakeLLM({"long": [_hl(10, 60, "从前面一直聊到这里", ["K1", "K2"]), _hl(20, 30, "结尾在看过的那段"), _hl(57, 59, "太短")]})
    f = _finder(tmp_path, llm)
    have = [{"id": "c03", "start": 400.0, "end": 460.0, "title": "碎片一", "source": "llm"},
            {"start": 900.0, "end": 950.0, "title": "直播中切的", "source": "manual", "live_cut": {}},
            {"start": 10.0, "end": 30.0, "title": "太早了不列", "source": "llm"},
            {"start": 1000.0, "end": 1010.0, "title": "落选的不列", "source": "llm", "dropped": True}]
    got = f.ask_long(1080.0, 1560.0, have)  # 选片窗口 18:00–26:00
    p = llm.prompts[0]
    assert "下面是直播 00:06:00–00:26:00 的语音转写" in p  # 往前看 20 分钟
    assert "K1 [00:06:40–00:07:40] AI｜碎片一" in p and "K2 [00:15:00–00:15:50] 人切的｜直播中切的" in p
    assert "太早了不列" not in p and "落选的不列" not in p
    assert "这次只给结尾落在 #60–#77（00:20:00 之后）" in p  # 上一个窗口（12:00 开始）到 20:00 结束
    assert "（选片标准）" in p and "时长那条这里不管" in p and "2～15 分钟" in p
    assert [c["title"] for c in got] == ["从前面一直聊到这里"]  # 结尾在看过那段的、太短的都不要
    c = got[0]
    assert c["source"] == LONG and 355 < c["start"] < 360 and c["end"] > 1215  # 起点超出看得见的范围：截到 06:00
    assert c["covers"] == [{"id": "c03", "title": "碎片一", "start": 400.0, "end": 460.0},
                           {"title": "直播中切的", "start": 900.0, "end": 950.0}]
    # 第一个窗口前面没有看过的：不写那段说明
    llm2 = FakeLLM({"long": []})
    _finder(tmp_path, llm2).ask_long(0.0, 480.0, [])
    assert "上一轮已经看过" not in llm2.prompts[0] and "（还没有）" in llm2.prompts[0]
    # 关掉：不问
    f.h["long"] = False
    assert f.ask_long(1080.0, 1560.0, have) == [] and len(llm.prompts) == 1


def test_long_ask_tells_topic_still_going(tmp_path):
    llm = FakeLLM({"long": []})
    f = _finder(tmp_path, llm)
    f.topics = topics.Index({"closed": [_topic(1, 0, 40, "开场"), _topic(2, 41, 79, "谈心")], "open": []})
    f.ask_long(360.0, 840.0, [])  # 谈心从 820 秒聊到 1595 秒，窗口 840 秒结束
    assert "T2「谈心」还没聊完（一直聊到 00:26:35）" in llm.prompts[0] and "这次先别给" in llm.prompts[0]
    f.ask_long(1080.0, 1600.0, [])  # 直播最后一段：不提醒
    assert "还没聊完" not in llm.prompts[1]


def test_finalize_keeps_longs_apart(tmp_path, monkeypatch):
    """定稿：长片段不进短切片的去重 / 合并 / 前 K 个；长片段之间重叠的留结尾晚的；每小时最多放出几个。"""
    f = _finder(tmp_path, FakeLLM({"ranks": []}))
    f.h.update(merge=False, top_k_min=1, top_k=1, top_k_per_hour=1, long_per_hour=1, callbacks=False, song_topics=False)
    monkeypatch.setattr(highlight.sc, "enabled", lambda cfg: False)
    monkeypatch.setattr(highlight.dmread, "enabled", lambda cfg: False)
    short = {"start": 400.0, "end": 430.0, "start_line": 20, "end_line": 21, "title": "短的", "summary": "", "reason": "",
             "category": "搞笑", "llm_score": 8, "source": "llm"}
    long_a = {**short, "start": 300.0, "end": 900.0, "title": "长的早", "source": LONG, "llm_score": 7}
    long_b = {**short, "start": 320.0, "end": 1000.0, "title": "长的晚", "source": LONG, "llm_score": 7}
    long_c = {**short, "start": 1200.0, "end": 1500.0, "title": "另一段长的", "source": LONG, "llm_score": 5}
    out = f.finalize([short, long_a, long_b, long_c], log=lambda s: None)
    titles = {c["title"]: c for c in out}
    assert "短的" in titles and not titles["短的"].get("dropped")  # 被长片段盖住也照样留着
    assert "长的早" not in titles and "长的晚" in titles  # 重叠的留结尾晚的
    assert sum(not c.get("dropped") for c in out if c["source"] == LONG) == 1  # 1600 秒 × 每小时 1 个


def test_follow_matches_long_only_with_long():
    lg = {"source": LONG, "start": 0, "end": 600, "ai_range": [0, 600]}
    ai = {"source": "llm", "status": "approved", "start": 0, "end": 590, "ai_range": [0, 590], "id": "c01"}
    assert follow._sc_key(lg) == "long" and follow._match(lg, [ai]) is None
    assert follow._match(lg, [{**lg, "id": "c09", "status": "approved"}])["id"] == "c09"


def test_callback_chain_candidates(tmp_path):
    f = _finder(tmp_path, None, duration=3600.0)
    tl = [
        _topic(1, 0, 4, "超级嘉贝slogan之争"),                                     # 0～95
        _topic(2, 5, 14, "鼠标线拔河"),
        _topic(3, 15, 22, "PPT环节继续想slogan", [{"topic": 1, "line": 16, "t": 320.0, "note": "接着想 slogan"}]),
        _topic(4, 23, 30, "唱生日歌"),
        _topic(5, 31, 34, "又想slogan", [{"topic": 3, "line": 31, "t": 620.0, "note": "接着 PPT 环节"}]),
        _topic(6, 35, 70, "考古高光时刻", [{"topic": 1, "line": 50, "t": 1000.0, "note": "又提 slogan"}]),  # 700～1415：很长
        _topic(7, 72, 76, "聊舞斗会", [{"topic": 6, "line": 72, "t": 1440.0, "note": "接上高光时刻里的舞斗会"}]),
    ]
    f.topics = topics.Index({"closed": tl, "open": []})
    got = f._callbacks([], log=lambda s: None)
    keys = [c["callback"]["key"] for c in got]
    assert keys[0] == "T1-T3-T5-T6"  # T7 回扣的是 T6 里别的事：T6 只截了回扣那几句，不往下传
    a = got[0]
    assert a["source"] == "callback" and len(a["parts"]) == 4 and a["title"] == "回扣：超级嘉贝slogan之争"
    s = [(p["s"], p["e"]) for p in a["parts"]]
    assert s[0][0] < 1 and 95 <= s[0][1] < 100          # T1 整个
    assert 299 < s[1][0] < 300 and 455 < s[1][1] < 460  # T3 整个；中间的 T2 剪掉
    assert 619 < s[2][0] < 620 and 695 < s[2][1] < 700  # T5 整个（隔着 T4，分开一段）
    assert 999 < s[3][0] < 1000 and s[3][1] < 1000 + 120 + 20  # T6 很长：只要从回扣那行起 120 秒
    assert "T6-T7" in keys  # T6 自己当开头的另一条
    # 已经有一条候选（人拼过的多段）盖住了八成：不出；分成几条各盖一段的不算（拼起来的这条还是新的）
    one = [{"start": a["start"], "end": a["end"], "parts": a["parts"], "llm_score": 6}]
    assert all(c["callback"]["key"] != "T1-T3-T5-T6" for c in f._callbacks(one, log=lambda s: None))
    apart = [{"start": p["s"], "end": p["e"], "llm_score": 6} for p in a["parts"]]
    assert any(c["callback"]["key"] == "T1-T3-T5-T6" for c in f._callbacks(apart, log=lambda s: None))
    # 每小时最多放出几个，其余落选
    f.h["callback_per_hour"] = 1
    f.duration = 1800.0
    out = f._callbacks([], log=lambda s: None)
    assert sum(not c.get("dropped") for c in out) == 1
    # 关掉：什么都不出
    f.h["callbacks"] = False
    assert f._callbacks([], log=lambda s: None) == []


def test_callback_candidates_matched_by_chain():
    """重算候选时回扣串只和拼同样几个话题的认，不会把人审过的 AI 候选套过来。"""
    cb = {"source": "callback", "callback": {"key": "T1-T3"}, "start": 0, "end": 300}
    ai = {"source": "llm", "status": "approved", "start": 0, "end": 290, "ai_range": [0, 290], "id": "c01"}
    assert follow._sc_key(cb) == "cb:T1-T3" and follow._match(cb, [ai]) is None
    assert follow._match(cb, [{**cb, "id": "c02"}])["id"] == "c02"


def test_add_longs_to_finished_stream(tmp_path, monkeypatch):
    """asoul-cut long：给已经定稿的场次补问长片段，已经推荐过的 = 现有候选；只加新的、不动别的，和已有长片段重叠的不重复加。"""
    from test_cut import _cfg, _rec

    from asoul_cut import store
    from asoul_cut.session import save_json

    cfg = _cfg(tmp_path)
    short = {"id": "c01", "start": 400.0, "end": 430.0, "title": "碎片", "source": "llm", "status": "approved", "llm_score": 7}
    rec = _rec(tmp_path, cfg, dur=1600.0, segs=SEGS, cands=[short])
    save_json(rec.p("danmaku.json"), [])
    # 看得到「碎片」、还没有长片段的第一个窗口给一条长片段，之后的窗口（已经推荐过它了）不再给
    llm = FakeLLM(lambda p: {"long": [_hl(15, 40, "长段", ["K1"])] if "AI｜碎片" in p and "长片段｜" not in p else []})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: llm)
    got = highlight.add_longs(rec, log=lambda s: None)
    assert [c["title"] for c in got] == ["长段"] and got[0]["source"] == LONG and got[0]["id"] == "c02"
    assert got[0]["covers"][0]["id"] == "c01"
    assert any("K1 [00:06:40–00:07:10] AI｜碎片" in p for p in llm.prompts)
    doc = store.load(rec)["candidates"]
    assert [c["id"] for c in doc] == ["c02", "c01"] and doc[1]["status"] == "approved"  # 原来的不动
    assert highlight.add_longs(rec, log=lambda s: None) == []  # 再跑一次：重叠的不重复加
    assert len(store.load(rec)["candidates"]) == 2
