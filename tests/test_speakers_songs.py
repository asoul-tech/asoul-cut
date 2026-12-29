"""- 没认出成员时给模型的转写里写代号（甲乙丙），提示词带本场成员和称呼对照，团播起标题不默认写直播间主播；
- 每个窗口能挑 4 个；话题时间线标了唱歌、选片没挑中的段落按规则补成「歌舞」候选（唱歌兜底）。LLM 一律用假的。"""

import threading

from test_cut import _cfg, _rec
from test_cut import _finder as _base_finder
from test_title import FakeLLM
from test_title import _cfg as _tcfg
from test_title import _out
from test_title import _rec as _trec

from asoul_cut import highlight, speakers, store, styles, title
from asoul_cut.transcript import GUARD

SEGS = [  # 火山的说话人编号「块起点秒:编号」，没有声纹认出的成员
    {"s": 100.0, "e": 103.0, "t": "哎你好，808客房，林女士，是你点的番茄牛肉滑蛋汤吗", "spk": "90:2"},
    {"s": 104.0, "e": 106.0, "t": "拉拉，我们有五年没见过了吧", "spk": "90:1"},
    {"s": 107.0, "e": 110.0, "t": "我不小心把你外卖摔了", "spk": "90:2"},
    {"s": 111.0, "e": 113.0, "t": "这里是嘉然", "member": "嘉然", "spk": "90:3"},
]


def _finder(tmp_path, llm):
    f = _base_finder(tmp_path, llm)
    f.log_lock = threading.Lock()
    return f


def test_labeler_cast_note():
    who = speakers.Labeler()
    assert [who(s) for s in SEGS] == ["甲：", "乙：", "甲：", "嘉然："]
    assert who({"t": "x", "member": "待定", "spk": "90:9"}) == "丙：" and who({"t": "没有说话人信息"}) == ""
    assert who.coded and not speakers.Labeler().coded
    assert speakers.cast("贝拉", ["嘉然", "贝拉", "乃琳"]) == "本场成员：嘉然、贝拉、乃琳（团播；直播间是贝拉的）"
    assert speakers.cast("贝拉", []).startswith("直播间主播：贝拉")
    n = speakers.note("贝拉", ["嘉然", "贝拉", "乃琳"], True)
    assert "代号" in n and "拉拉、贝贝、拉姐 = 贝拉" in n and "不要默认是直播间主播贝拉说的" in n and "晚晚" not in n
    assert "代号" not in speakers.note("贝拉", [], False)


def test_highlight_prompt_codes_and_lineup(tmp_path):
    f = _finder(tmp_path, None)
    f._header = None  # 用真的 header_for（现读本场成员）
    f.segs = SEGS
    f.style = styles.resolve(f.cfg)
    f.rules = ""
    store.set_lineup(f.rec, ["嘉然", "贝拉", "乃琳"])
    llm = FakeLLM({"highlights": [{"start_line": 0, "end_line": 3, "title": "t", "summary": "s", "reason": "r",
                                   "category": "整活/名场面", "score": 8}] * 5})
    f.llm = llm
    got = f.ask(90, 120, max_n=f.h["per_window"])
    p = llm.prompts[0]
    assert "#0 [00:01:40] 甲：哎你好" in p and "#1 [00:01:44] 乙：拉拉" in p and "#3 [00:01:51] 嘉然：这里是嘉然" in p
    assert "本场成员：嘉然、贝拉、乃琳" in p and "不要默认是直播间主播嘉然说的" in p  # 测试场次是嘉然的直播间
    assert "0 到 4 个" in p and "唱歌、跳舞表演" in p and "片尾 ED" in p
    assert len(got) == 4  # 每个窗口最多 4 个（per_window），模型多给的不要


def test_title_prompt_group_prefix(tmp_path, monkeypatch):
    cfg = _tcfg(tmp_path)
    cfg["title"]["check"] = True
    rec = _trec(tmp_path, cfg, segs=SEGS)
    gen = FakeLLM(_out([{"title": "【贝拉】外卖员竟是故人", "basis": "概括", "lines": [1]},
                        {"title": "【A-SOUL】五年后的重逢", "basis": "概括", "lines": [2]}]))
    chk = FakeLLM({"results": []})
    monkeypatch.setattr(title, "make_llm", lambda cfg, task, name=None: {"title": gen, "check": chk}[task])

    # 没标本场成员：前缀照旧是直播间主播，但提示别默认是主播说的
    title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    p = gen.prompts[0]
    assert "直播间主播：嘉然" in p and "#1 [00:01] 甲：哎你好" in p and "以「【嘉然】」开头" in p
    assert "不要默认是直播间主播嘉然说的" in p and "摘要里谁做了什么可能是猜的" in p
    assert "甲：" in chk.prompts[0] and "不要判成" in chk.prompts[0]  # 歪曲检查也看得到代号和说明

    # 标了本场成员（团播）：前缀写这段的主角，看不出写【A-SOUL】
    store.set_lineup(rec, ["嘉然", "贝拉", "乃琳"])
    res = title.generate(rec, store.get(rec, "c01"), force=True, log=lambda s: None)
    p = gen.prompts[-1]
    assert "本场成员：嘉然、贝拉、乃琳（团播；直播间是嘉然的）" in p and "【A-SOUL】" in p and "不要默认写直播间主播【嘉然】" in p
    assert [t for t in res["titles"]] == ["【贝拉】外卖员竟是故人", "【A-SOUL】五年后的重逢"]  # 模型写的前缀不改成主播

    # 修正的路子：审核页面把这个编号标成贝拉 → 重新生成标题按标好的名字起，并告诉模型摘要是标之前写的
    store.set_speaker(rec, "90:2", "贝拉")
    title.generate(rec, store.get(rec, "c01"), force=True, log=lambda s: None)
    p = gen.prompts[-1]
    assert "贝拉：哎你好" in p and "乙：拉拉" not in p and "甲：拉拉" in p  # 没标的那位接着用代号
    assert "说话人是人工标过的" in p


class _Topics:
    def __init__(self, items):
        self.all = items

    def unfinished(self, t):
        return False


def _topic(s, e, kind, t):
    return {"start": s, "end": e, "kind": kind, "title": t, "summary": f"{t}的摘要"}


def test_song_topic_fallback(tmp_path):
    f = _finder(tmp_path, None)
    f.style = styles.resolve(f.cfg)
    f.segs = [{"s": float(t), "e": t + 4.0, "t": f"第{t}秒"} for t in range(0, 700, 5)]
    f.topics = _Topics([
        _topic(0, 100, "杂谈", "开场聊天"),
        _topic(100, 240, "唱歌", "演唱心跳同频"),      # 没被盖住 → 补一条，起止补到相邻话题（前面紧挨着，后面尾奏 50 秒）
        _topic(290, 400, "杂谈", "演出成功"),
        _topic(400, 430, "唱歌", "随口哼两句"),        # 不到 60 秒，不补
        _topic(500, 650, "唱歌", "只狼后唱歌庆祝"),    # 只被落选的盖住 → 捞回那条
        _topic(650, 700, "唱歌", "收尾唱一段"),        # 不到 60 秒
    ])
    every = [{"start": 0.0, "end": 95.0, "title": "开场", "score": 0.5, "llm_score": 6},
             {"start": 505.0, "end": 640.0, "title": "唱歌庆祝", "score": 0.3, "llm_score": 5, "dropped": True, "reason": "r"}]
    logs = []
    got = f._songs(every, log=logs.append)
    assert len(got) == 1
    c = got[0]
    # 终点补到下一个话题开头为止、再离开 GUARD 秒（别切在下一个话题第一句上）
    assert (c["start"], c["end"]) == (100.0, round(290.0 - GUARD, 2)) and c["title"] == "演唱心跳同频"
    assert c["category"] == "歌舞" and c["cat_src"] == "rule" and c["cat_rule"] == "topic" and c["cat_ai"] == "歌舞"
    assert c["source"] == "topic" and c["status"] == "pending" and "score" in c and c["start_line"] == 20
    assert "dropped" not in every[1] and "唱歌兜底" in every[1]["reason"]
    assert "补了 1 个候选" in logs[0] and "捞回落选的 1 个" in logs[0]
    # 前奏：前一个话题结束得早，最多往前补 15 秒；被没落选的候选盖住的不补
    f.topics = _Topics([_topic(0, 50, "杂谈", "a"), _topic(100, 240, "唱歌", "b")])
    assert f._songs([], log=lambda s: None)[0]["start"] == 85.0
    assert f._songs([{"start": 90.0, "end": 200.0, "score": 1}], log=lambda s: None) == []
    f.h["song_topics"] = False
    assert f._songs([], log=lambda s: None) == []


def test_song_candidates_go_through_finalize(tmp_path):
    """定稿时唱歌兜底的候选和回应SC 一样留着（不进前 K 个、不标落选），重排、合并的模型不问它。"""
    f = _finder(tmp_path, None)
    f._header = ""
    f.style = styles.resolve(f.cfg)
    f.segs = [{"s": float(t), "e": t + 4.0, "t": f"第{t}秒"} for t in range(0, 700, 5)]
    f.topics = _Topics([_topic(0, 100, "杂谈", "开场"), _topic(100, 240, "唱歌", "演唱心跳同频"), _topic(240, 700, "杂谈", "后面")])
    f.llm = FakeLLM({"ranks": [], "pairs": []})
    f.h.update(merge=False, top_k_min=1, top_k=1, top_k_per_hour=1)
    f.cfg["sc"]["enabled"] = False
    f.cfg["dmread"]["enabled"] = False
    out = f.finalize([{"start": 300.0, "end": 360.0, "start_line": None, "end_line": None, "title": "聊天", "summary": "",
                       "reason": "", "category": "搞笑", "llm_score": 7, "source": "llm"}], log=lambda s: None)
    assert [(c["title"], c["source"], bool(c.get("dropped"))) for c in out] == [("演唱心跳同频", "topic", False), ("聊天", "llm", False)]
    assert all("演唱心跳同频" not in p for p in f.llm.prompts)
    assert [c["id"] for c in out] == ["c01", "c02"]


def test_header_reads_lineup_live(tmp_path):
    rec = _rec(tmp_path, _cfg(tmp_path))
    assert highlight.header_for(rec).endswith("直播间主播：嘉然（本场成员没标，3D 场、团播时会有别的成员）")
    store.set_lineup(rec, ["嘉然", "乃琳"])
    assert highlight.header_for(rec).endswith("本场成员：嘉然、乃琳（团播；直播间是嘉然的）")


def test_highlight_context_field(tmp_path):
    """选片时模型说这段单独看能不能看懂：缺的记进候选，完整的不记；合并的照首尾算。"""
    f = _finder(tmp_path, None)
    f._header = None
    f.segs = SEGS
    f.style = styles.resolve(f.cfg)
    f.rules = ""
    base = {"title": "t", "summary": "s", "reason": "r", "category": "搞笑", "score": 7}
    f.llm = FakeLLM({"highlights": [{**base, "start_line": 0, "end_line": 1, "context": "缺前因"},
                                    {**base, "start_line": 2, "end_line": 3, "context": "完整"},
                                    {**base, "start_line": 3, "end_line": 3, "context": "乱写"}]})
    got = f.ask(90, 120, max_n=4)
    assert [c.get("context") for c in got] == ["缺前因", None, None]
    p = f.llm.prompts[0]
    assert "context：没看过这场直播的观众" in p and '"context": "完整|缺前因|缺后续|前后都缺"' in p
    m = highlight.merge_group([{"start": 0, "end": 10, "context": "缺前因"}, {"start": 11, "end": 20, "context": "缺后续"}],
                         [{"keep_middle": True}], 300)
    assert m["context"] == "前后都缺"
