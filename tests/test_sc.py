"""SC 联动：规则匹配念 SC 的地方、回应SC 候选（不去重、模型挑的并进来）、提示词、SC 卡片（配色 / 头像 / 出片）、审核接口。"""

import io
import json
import subprocess
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_title import RID, FakeLLM, _cfg, _llms, _out, _rec

from asoul_cut import highlight, media, render, sc, store, title
from asoul_cut.danmaku import event_from
from asoul_cut.follow import publish
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json
from asoul_cut.transcript import GUARD

# 一场 400 秒的直播：主播在 40 秒念了 A，在 120 秒同一句里连着念了 C 和 D，200 秒念了 E 的名字（没念内容）
SEGS = [
    {"s": 5.0, "e": 8.0, "t": "大家晚上好"},
    {"s": 40.0, "e": 43.0, "t": "有宝宝说今天的歌好好听"},
    {"s": 43.5, "e": 47.0, "t": "谢谢谢谢我也觉得今天状态不错"},
    {"s": 48.0, "e": 52.0, "t": "那我们再唱一首吧"},
    {"s": 70.0, "e": 73.0, "t": "五周年快乐大家"},
    {"s": 120.0, "e": 128.0, "t": "糖糖今天感冒了头晕晕的还有说期待十周年"},
    {"s": 128.5, "e": 131.0, "t": "好的好的注意身体"},
    {"s": 200.0, "e": 203.0, "t": "谢谢超级无敌小饼干的SC"},
    {"s": 300.0, "e": 302.0, "t": "晚安"},
]


def _sc(t, user, uid, price, text):
    return {"t": t, "k": "sc", "x": text, "u": user, "v": price, "uid": uid, "dur": 60}


EVENTS = [
    _sc(10.0, "观众甲", "1001", 30, "今天的歌好好听！"),
    _sc(60.0, "观众乙", "1002", 100, "五周年快乐"),
    _sc(61.0, "观众丙", "1003", 30, "五周年快乐"),       # 和乙一样的话：只算一条
    _sc(90.0, "观众丁", "1004", 50, "糖糖今天感冒了，头晕晕的"),
    _sc(95.0, "观众戊", "1005", 1000, "期待10周年"),      # 数字按念法比
    _sc(150.0, "超级无敌小饼干", "1006", 30, "这条内容主播没念"),
    _sc(290.0, "观众己", "1007", 30, "晚安"),             # 太短、到处都有：不算
    _sc(5.0, "观众庚", "1008", 30, "大家晚上好呀今天的歌好好听"),  # 发得早，A 那句已经算给甲了（说的差不多）
]


def _setup(tmp_path, cands=None):
    cfg = _cfg(tmp_path)
    cfg["sc"]["avatar"] = False
    rec = _rec(tmp_path, cfg, segs=SEGS)
    save_json(rec.p("danmaku.json"), EVENTS)
    if cands is not None:
        store.save(rec, {"candidates": cands})
    return cfg, rec


def test_event_from_keeps_sc_details():
    raw = json.dumps({"background_color": "#EDF5FF", "background_bottom_color": "#2A60B2", "background_price_color": "bad",
                      "user_info": {"face": "https://i0.hdslb.com/bfs/face/x.jpg"}})
    el = ET.fromstring(f'<sc ts="12.5" user="甲" uid="42" price="30" time="60" raw="{raw.replace(chr(34), "&quot;")}">内容</sc>')
    e = event_from(el)
    assert e["uid"] == "42" and e["dur"] == 60 and e["v"] == 30 and e["x"] == "内容"
    assert e["c"] == {"bg": "#EDF5FF", "bottom": "#2A60B2"} and e["face"].endswith("x.jpg")  # 不合格的颜色不要
    assert "c" not in event_from(ET.fromstring('<sc ts="1" user="乙" uid="7" price="50" time="60">无 raw</sc>'))
    # 配色：自带的优先，缺的按金额档位补（2000 以上深红、1000 红、500 橙、100 黄、50 青、其余蓝）
    assert sc.colors({"price": 30, "colors": {"bg": "#000000"}}) == {"bg": "#000000", "bottom": "#2A60B2", "price": "#7497CD"}
    assert [sc.colors({"price": p})["bottom"] for p in (30, 52, 100, 520, 1000, 2000)] == [
        "#2A60B2", "#427D9E", "#E2B52B", "#E09443", "#E54D4D", "#AB1A32"]


def test_match_rules(tmp_path):
    cfg, rec = _setup(tmp_path)
    scs = sc.load(rec)
    ms = sc.match(scs, SEGS, cfg)
    by_user = {s["user"]: ms.get(s["key"]) for s in scs}
    a = by_user["观众甲"]
    assert a and a["how"] == "原文" and a["i"] == 1 and 40 <= a["s"] < 41 and a["conf"] >= 0.8
    assert a["k"] == 3 and a["end"] == 52.0  # 念完接着说，到停顿超过 8 秒为止
    assert by_user["观众庚"] is None  # 和甲说的差不多、抢同一句：算给分高的
    assert (by_user["观众乙"] is None) != (by_user["观众丙"] is None)  # 一样的话只算一条
    d, e = by_user["观众丁"], by_user["观众戊"]
    assert d and e and d["i"] == e["i"] == 5 and e["s"] > d["s"] + 2  # 同一句里连着念的两条，按字的位置分出先后
    # 一条一条 SC：丁的回应到戊开始念为止（同一句里也分开），戊记着丁念完的时间（候选从那里切）
    assert d["end"] <= e["s"] and d["next"] == e["s"] and e["prev_end"] == d["read_end"] and d["read_end"] <= e["s"]
    assert e["k"] == 6 and e["end"] == 131.0  # 戊念完接着回应「好的好的注意身体」，不补到 70 秒以后的小饼干那句
    assert by_user["超级无敌小饼干"]["how"] == "名字"
    assert by_user["观众己"] is None
    cfg["sc"]["window_sec"] = 20  # 发出后 20 秒内没念：甲、丁对不上
    ms2 = sc.match(scs, SEGS, cfg)
    assert not {s["key"] for s in scs if s["user"] in ("观众甲", "观众丁")} & set(ms2)


def test_prompt_and_candidates(tmp_path, monkeypatch):
    """定位：提示词里有这段的 SC（编号、念到的行号、回应SC 的要求，风格的选片原则照样在）；定稿时规则候选各出一个、
    和别的候选重叠不去重，模型挑的回应SC 并进对应的规则候选。"""
    cfg, rec = _setup(tmp_path)
    cfg["highlight"].update(merge=False, top_k_min=1)
    fake = FakeLLM({"highlights": [
        {"start_line": 1, "end_line": 3, "title": "唱歌好听", "summary": "s", "reason": "r", "category": "唱歌", "score": 8},
        {"start_line": 1, "end_line": 3, "title": "被夸唱歌好听", "summary": "回应夸奖", "reason": "回应得可爱",
         "category": "回应SC", "score": 9, "sc": ["S2"]}]})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: fake)
    f = highlight.Finder(rec)
    out = f.run()
    p = fake.prompts[0]
    # 编号按整场发出的顺序（S1 是 5 秒发的庚）
    assert "S2 [00:00:10] ¥30 观众甲：今天的歌好好听！  → 念到 #1" in p and "category 填「回应SC」" in p
    assert f.rules in p and "回应SC" in highlight.CATEGORIES
    # 转写里念 SC 原文的行直接标出来；
    # 同一句连着念两条写两个编号；只念了名字的「谢谢 xx 的 SC」是主播自己的话，不标
    assert "#1 [00:00:40] 〔念S2〕有宝宝说今天的歌好好听" in p and "#2 [00:00:44] 谢谢谢谢" in p
    assert "#5 [00:02:00] 〔念S5、S6〕糖糖今天感冒了" in p and "#7 [00:03:20] 谢谢超级无敌小饼干" in p
    assert "不是主播自己的" in p and "句子里的「我」是发 SC 的观众" in p
    by_src = {}
    for c in out:
        by_src.setdefault(c["source"], []).append(c)
    sc_c = by_src["sc"]
    a = next(c for c in sc_c if c["sc"][0]["user"] == "观众甲")
    assert a["category"] == "回应SC" and a["ai"] and a["title"] == "被夸唱歌好听" and a["llm_score"] == 9
    assert {"user", "uid", "price", "text", "t", "read", "colors"} <= set(a["sc"][0]) and a["sc"][0]["uid"] == "1001"
    assert a["start"] == pytest.approx(40.0 - cfg["highlight"]["pad_before"])
    # 唱歌那条（模型挑的普通候选）和回应SC 重叠也留着；模型的回应SC 那条并进去了，不单独出
    assert any(c["title"] == "唱歌好听" for c in by_src["llm"]) and not any(c["category"] == "回应SC" for c in by_src["llm"])
    assert len({c["id"] for c in out}) == len(out) and load_json(rec.p("sc.json"))["matches"]
    # 对上的都留着（不限每小时几个、不标落选），按开始的时间排
    assert len(sc_c) == 5 and not any(c.get("dropped") for c in sc_c)
    users = [c["sc"][0]["user"] for c in sc_c]
    assert users[0] == "观众甲" and {"观众丁", "观众戊", "超级无敌小饼干"} <= set(users) and sc_c == sorted(sc_c, key=lambda c: c["start"])

    # 关掉 SC 联动：和原来一样只列这段的 SC，不出回应SC 候选，转写也不标
    cfg["sc"]["enabled"] = False
    f2 = highlight.Finder(rec)
    assert "本段 SC：\n¥30 今天的歌好好听！" in f2._sc_block(0, 400, 0, 8)[0]
    fake.prompts.clear()
    f2.llm = fake
    f2.ask(0, 400, 2)
    assert "〔念" not in fake.prompts[0]
    f2.raw_log.close()


def test_live_writes_sc_json_before_finalize(tmp_path, monkeypatch):
    """实时模式还没下播定稿（没走 finalize）：定位一个窗口就写 sc.json，模型挑的回应SC 候选（只有 sc_refs、没有 sc）
    起标题时也知道这段在念观众的 SC，转写行标「〔念SC〕」。"""
    cfg, rec = _setup(tmp_path)
    fake = FakeLLM({"highlights": [{"start_line": 1, "end_line": 3, "title": "t", "summary": "s", "reason": "r",
                                    "category": "回应SC", "score": 8, "sc": ["S2"]}]})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: fake)
    f = highlight.Finder(rec)
    got = f.ask(0, 400, 2)
    f.raw_log.close()
    assert rec.has("sc.json") and got[0]["sc_refs"] and "sc" not in got[0]
    c = {**got[0], "id": "c01", "status": "approved", "signals": {"top": []}}
    store.save(rec, {"candidates": [c]})
    assert [x["user"] for x in sc.of_cand(rec, c)] == ["观众甲"]
    gen = FakeLLM(_out([{"title": "【嘉然】唱得好听", "basis": "概括", "lines": [1]}, {"title": "【嘉然】谢谢", "basis": "概括", "lines": []}]))
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    p = gen.prompts[0]
    assert "¥30 的 SC：今天的歌好好听！" in p and "〔念SC〕有宝宝说今天的歌好好听" in p and "〔念SC〕谢谢" not in p


def test_add_candidates_and_live_publish(tmp_path):
    """已经定稿的场次补回应SC 候选：新编号、不动审核过的、再跑一次不重复加、都不标落选（以前标了落选、还没审的放回来）；
    实时模式重算候选时回应SC 只认同一条 SC。"""
    cfg, rec = _setup(tmp_path, cands=[{"id": "c01", "start": 39.0, "end": 53.0, "status": "approved", "title": "审过的",
                                        "category": "唱歌", "source": "llm", "llm_score": 7}])
    assert sc.add_candidates(rec, log=lambda s: None) == 5  # 甲、乙丙里的一个、丁、戊、只念了名字的
    doc = store.load(rec)
    ids = [c["id"] for c in doc["candidates"]]
    assert len(ids) == len(set(ids)) == 6 and doc["candidates"][0]["status"] == "approved"
    assert not any(c.get("dropped") for c in doc["candidates"])
    # 老版本每小时只留 4 个、其余标了落选：再跑一次，没审过的放回来，审过的不动
    sc_ids = [c["id"] for c in doc["candidates"] if c.get("source") == "sc"]
    store.update(rec, sc_ids[0], lambda c: c.update(dropped=True))
    store.update(rec, sc_ids[1], lambda c: c.update(dropped=True, status="rejected"))
    logs = []
    assert sc.add_candidates(rec, log=logs.append) == 0 and "1 个原来标了落选的放回来了" in logs[0]
    assert "dropped" not in store.get(rec, sc_ids[0]) and store.get(rec, sc_ids[1])["dropped"] is True
    store.update(rec, sc_ids[1], lambda c: (c.pop("dropped"), c.update(status="pending")))
    # 实时模式又发一次（审过的普通候选 + 同一条 SC 的回应SC 候选）：回应SC 不会被认成审过的那条
    olds = store.load(rec)["candidates"]
    a = next(c for c in olds if c.get("source") == "sc" and c["sc"][0]["user"] == "观众甲")
    store.update(rec, a["id"], lambda c: c.update(sc_card=False))
    new = [{"start": 39.0, "end": 53.0, "title": "审过的", "category": "唱歌", "source": "llm", "llm_score": 7},
           {**{k: v for k, v in a.items() if k not in ("id", "sc_card")}, "start": a["start"] + 0.3}]
    publish(rec, new, partial=True)
    got = store.load(rec)["candidates"]
    assert next(c for c in got if c["title"] == "审过的")["id"] == "c01"
    b = next(c for c in got if c.get("source") == "sc" and c["sc"][0]["user"] == "观众甲")
    assert b["id"] == a["id"] and b["sc_card"] is False  # 审核页面的开关跟着留下


# 接连念了三条：问晚饭（回应一句）、考试（回应很短）、夸唱歌（回应很长）；后两条都是句子说到一半才开始念
SEGS2 = [
    {"s": 10.0, "e": 13.0, "t": "有人问今天晚上吃什么呀"},
    {"s": 13.2, "e": 15.0, "t": "吃火锅吧"},
    {"s": 15.5, "e": 18.0, "t": "还有说明天要考试了好紧张"},
    {"s": 18.2, "e": 19.0, "t": "加油"},
    {"s": 19.2, "e": 22.0, "t": "下一条说主播唱歌真好听"},
    {"s": 22.5, "e": 30.0, "t": "谢谢谢谢我最近每天都在练习唱歌呢"},
    {"s": 31.0, "e": 35.0, "t": "练完以后嗓子都哑了"},
    {"s": 60.0, "e": 62.0, "t": "我们继续玩游戏吧"},
]
EVENTS2 = [_sc(1.0, "观众子", "2001", 30, "今天晚上吃什么"), _sc(2.0, "观众丑", "2002", 50, "明天要考试了好紧张"),
           _sc(3.0, "观众寅", "2003", 100, "主播唱歌真好听")]


def _setup2(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["sc"]["avatar"] = False
    rec = _rec(tmp_path, cfg, segs=SEGS2)
    save_json(rec.p("danmaku.json"), EVENTS2)
    scs = sc.load(rec)
    ms = sc.match(scs, SEGS2, cfg)
    cands, _ = sc.candidates(cfg, scs, ms, SEGS2, 600)
    sc.save(rec, scs, ms)
    return cfg, rec, cands


def test_consecutive_reads_one_clip_each(tmp_path):
    """接连念几条 SC：每条单独一个候选，首尾相接、不互相包住；
    回应很短的也单独成条（最短 shortest_sec，可以压到下一条开头一点）；卡片默认一张都不贴，人勾了自己那条才贴，拉长出入点后勾了才贴别的。"""
    cfg, rec, cands = _setup2(tmp_path)
    assert [c["sc"][0]["user"] for c in cands] == ["观众子", "观众丑", "观众寅"] and all(len(c["sc"]) == 1 for c in cands)
    a, b, c = cands
    pad = cfg["highlight"]["pad_before"]
    # 首尾相接；余量只留在句间停顿里（transcript.lead_in）：丑那句前面只停了 0.5 秒，从上一句结尾后 GUARD 秒切
    assert a["start"] == pytest.approx(10.0 - pad) and a["end"] == b["start"] == pytest.approx(15.0 + GUARD)
    assert b["end"] - b["start"] == pytest.approx(cfg["sc"]["shortest_sec"]) and b["end"] > c["start"]  # 回应只有一句「加油」
    # 寅那句前面只停了 0.2 秒（比 2×GUARD 短）：落在停顿正中间
    assert c["start"] == pytest.approx(19.1) and c["end"] == pytest.approx(35.0 + cfg["highlight"]["pad_after"])
    assert a["end_line"] == 1 and b["start_line"] == 2 and c["end_line"] == 6
    # 开始念的时间按字的位置：丑、寅都是句子说到一半才念的
    assert 15.5 < b["sc"][0]["read"] < 16.5 and 19.5 < c["sc"][0]["read"] < 20.5
    # 模型说子的回应一直到 30 秒：标题用模型的，结尾照样不越过丑的开头
    scs = sc.load(rec)
    ai = [{"start": 9.0, "end": 30.0, "end_line": 5, "category": "回应SC", "sc_refs": [scs[0]["key"]], "title": "晚饭吃火锅",
           "summary": "s", "reason": "r", "llm_score": 8}]
    merged, absorbed = sc.candidates(cfg, scs, sc.match(scs, SEGS2, cfg), SEGS2, 600, ai=ai)
    assert absorbed and merged[0]["title"] == "晚饭吃火锅" and merged[0]["end"] == a["end"] and merged[0]["end_line"] == 1

    store.save(rec, {"candidates": [{**x, "id": f"c0{n + 1}", "status": "approved"} for n, x in enumerate(cands)]})
    ka, kb = a["sc"][0]["key"], b["sc"][0]["key"]
    for n, user in enumerate(["观众子", "观众丑", "观众寅"]):
        cid = f"c0{n + 1}"
        assert sc.cards(rec, store.get(rec, cid)) == [] and not sc.card_on(cfg, store.get(rec, cid))  # 默认一张都不贴
        assert render.render_params(rec, store.get(rec, cid), "sub")["sc_card"] is False
        store.update(rec, cid, lambda x: x.update(sc_pick={x["sc"][0]["key"]: True}))  # 人勾了自己那条
        assert [x["user"] for x in sc.cards(rec, store.get(rec, cid))] == [user]
    # 人把子的结尾拉到 25 秒：丑、寅也在范围里了，不贴；再勾上丑才贴（下一张出来上一张先撤）
    store.update(rec, "c01", lambda x: x.update(end=25.0, ai_range=[x["start"], x["end"]]))
    c1 = store.get(rec, "c01")
    assert [x["user"] for x in sc.of_cand(rec, c1)] == ["观众子", "观众丑", "观众寅"]
    assert [x["user"] for x in sc.cards(rec, c1)] == ["观众子"]
    store.update(rec, "c01", lambda x: x["sc_pick"].update({kb: True}))
    c1 = store.get(rec, "c01")
    got = sc.cards(rec, c1)
    assert [x["user"] for x in got] == ["观众子", "观众丑"] and got[0]["until"] <= got[1]["at"]
    # 单独勾过的记进出片设置（没 --force 时设置变了才重出）
    assert render.render_params(rec, c1, "sub") == {"sub_style": render.sub_style(rec, c1), "sc_card": True,
                                                     "sc_pick": dict(sorted({ka: True, kb: True}.items()))}
    # 整条全不贴时单独勾的照样贴（单独勾的优先）
    store.update(rec, "c01", lambda x: x.update(sc_card=False))
    assert [x["user"] for x in sc.cards(rec, store.get(rec, "c01"))] == ["观众子", "观众丑"]


def test_add_candidates_retrims_old_ranges(tmp_path):
    """老规则切的回应SC 候选（结尾越过下一条、互相包住）：没审过、没动过起止、没出过片的按一条一条 SC 重切；
    审过的、改过起止的不动；再跑一次不再改。"""
    cfg, rec, cands = _setup2(tmp_path)
    old = [{**x, "id": f"c0{n + 1}", "status": "pending", "end": 36.2} for n, x in enumerate(cands)]  # 老规则：都包到最后
    old[1]["status"] = "approved"
    old[2].update(start=17.0, ai_range=[old[2]["start"], 36.2])
    store.save(rec, {"candidates": old})
    logs = []
    assert sc.add_candidates(rec, log=logs.append) == 0 and "1 个按一条一条 SC 重切了起止" in logs[0]
    got = {c["id"]: c for c in store.load(rec)["candidates"]}
    assert got["c01"]["end"] == pytest.approx(cands[0]["end"]) and got["c01"]["end_line"] == cands[0]["end_line"]
    assert got["c02"]["end"] == 36.2 and got["c03"]["start"] == 17.0
    logs.clear()
    assert sc.add_candidates(rec, log=logs.append) == 0 and "重切" not in logs[0]


def test_title_knows_sc(tmp_path, monkeypatch):
    """起标题、歪曲检查都知道这段念的是观众的 SC（不给发送人名字）。"""
    cfg, rec = _setup(tmp_path, cands=[{"id": "c01", "start": 39.0, "end": 53.0, "status": "approved", "title": "x",
                                        "signals": {"top": []}}])
    sc.save(rec, sc.load(rec), sc.match(sc.load(rec), SEGS, cfg))
    gen = FakeLLM(_out([{"title": "【嘉然】唱得好听", "basis": "概括", "lines": [1]}, {"title": "【嘉然】谢谢", "basis": "概括", "lines": []}]))
    chk = FakeLLM({"results": []})
    _llms(monkeypatch, title=gen, check=chk)
    title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert "¥30 的 SC：今天的歌好好听！" in gen.prompts[0] and "不是主播自己的话" in chk.prompts[0]
    assert "观众甲" not in gen.prompts[0]


def _png_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, "PNG")
    return buf.getvalue()


def test_card_duration_and_name(tmp_path):
    """卡片贴多久：读完卡片要的时间（2 秒 + 字数 / 每秒 4 个字）和念完 + 2 秒取较晚的，限在 4~20 秒；接连几张不重叠，
    挨得不到 1 秒的不贴、也不挡前一张。关掉头像也画发送人名字，名字全是 emoji 时写 uid。"""
    cfg, rec = _setup(tmp_path)
    assert sc.read_chars("今天的歌好好听！") == 7 and sc.read_chars("awsl 2077") == 4 and sc.read_chars("🥰！！ ") == 0

    def it(text, read, read_end):
        return {"text": text, "read": read, "read_end": read_end}

    assert sc.card_sec(cfg, it("晚安", 10, 10.5)) == 4.0                                  # 短的：最短 4 秒
    assert sc.card_sec(cfg, it("今天也要好好吃饭早点睡觉哦晚安啦", 10, 11)) == 6.0          # 16 个字：2 + 16 / 4
    assert sc.card_sec(cfg, it("晚安", 10, 20)) == 12.0                                   # 念了 10 秒：念完再留 2 秒
    assert sc.card_sec(cfg, it("长" * 100, 10, 11)) == 20.0                               # 最长 20 秒
    cfg["sc"].update(read_cps=8, card_min_sec=2, card_max_sec=30)
    assert sc.card_sec(cfg, it("今天也要好好吃饭早点睡觉哦晚安啦", 10, 11)) == 4.0 and sc.card_sec(cfg, it("晚安", 10, 10)) == 2.25
    cfg["sc"].update(read_cps=4, card_min_sec=4, card_max_sec=20)

    def item(key, text, read, read_end):
        return {"key": key, "user": key, "uid": "1", "price": 30, "text": text, "t": read - 5, "read": read, "read_end": read_end}

    long_text = "这条很长" * 8  # 32 个字：要 10 秒
    store.save(rec, {"candidates": [{"id": "c01", "start": 0.0, "end": 60.0, "status": "approved", "category": "回应SC",
                                     "sc": [item("甲", long_text, 1.0, 3.0), item("乙", "晚安", 5.0, 5.3), item("丙", "好的", 5.5, 6.0),
                                            item("丁", long_text, 20.0, 22.0), item("戊", "短", 40.0, 40.5)]}]})
    # 默认一张都不贴；只勾甲（回应SC 自己那条）：甲一张贴满 10 秒，不被没勾的乙丙截短
    assert sc.cards(rec, store.get(rec, "c01")) == []
    store.update(rec, "c01", lambda c: c.update(sc_pick={"甲": True}))
    assert [(x["user"], x["at"], x["until"]) for x in sc.cards(rec, store.get(rec, "c01"))] == [("甲", 1.0, 11.0)]
    store.update(rec, "c01", lambda c: c.update(sc_card=True))  # 全贴
    got = sc.cards(rec, store.get(rec, "c01"))
    assert [(x["user"], x["at"], x["until"]) for x in got] == [("甲", 1.0, 5.5), ("丙", 5.5, 9.5), ("丁", 20.0, 30.0),
                                                               ("戊", 40.0, 44.0)]
    assert all(a["until"] <= b["at"] for a, b in zip(got, got[1:]))  # 不重叠；乙和丙挨得太近不贴，甲贴到丙出来
    # 长短 SC 贴的时间不一样（没被下一张截断的：丁 10 秒、戊 4 秒）
    assert got[2]["until"] - got[2]["at"] > got[3]["until"] - got[3]["at"]

    # 关掉头像（默认头像）也画名字：名字不一样卡片就不一样；名字全是 emoji 时写 uid
    cfg["sc"]["avatar"] = False
    a = sc.card_png(cfg, {"price": 30, "user": "超级无敌小饼干", "uid": "1006", "text": "内容"}, 400)
    b = sc.card_png(cfg, {"price": 30, "user": "观众", "uid": "1006", "text": "内容"}, 400)
    assert a.tobytes() != b.tobytes()
    e1 = sc.card_png(cfg, {"price": 30, "user": "🥰🥰", "uid": "1006", "text": "内容"}, 400)
    e2 = sc.card_png(cfg, {"price": 30, "user": "🥰🥰", "uid": "", "text": "内容"}, 400)
    assert e1.tobytes() != e2.tobytes() and e2.tobytes() == b.tobytes()  # 没有 uid 才写「观众」


def _fake_ffmpeg(monkeypatch):
    calls = []

    def run(cmd, cwd=None, quiet=False, low=False):
        calls.append(cmd)
        (cwd / cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(media, "run", run)
    return calls


def test_render_cards_command(tmp_path, monkeypatch):
    """出片：默认一张都不贴，勾了才贴卡片（PNG 输入 + overlay，在 subtitles 前面）；字幕版、无字幕版都贴；多段拼接也贴；
    关掉开关不贴；开关改了「出完又改过 SC 卡片」。"""
    cfg, rec = _setup(tmp_path)
    cfg["render"]["finish"]["sc"] = True  # 这里测贴 SC 卡片：全局默认不贴，打开
    ms = sc.match(sc.load(rec), SEGS, cfg)
    cands, _ = sc.candidates(cfg, sc.load(rec), ms, SEGS, 400)
    a = next(c for c in cands if c["sc"][0]["user"] == "观众甲")
    store.save(rec, {"candidates": [{**a, "id": "c01", "status": "approved"},
                                    {"id": "c02", "start": 30.0, "end": 140.0, "status": "approved", "category": "唱歌",
                                     "parts": [{"s": 30.0, "e": 60.0}, {"s": 110.0, "e": 140.0}]}]})
    sc.save(rec, sc.load(rec), ms)
    calls = _fake_ffmpeg(monkeypatch)
    assert not sc.card_on(cfg, store.get(rec, "c01"))  # 回应SC 候选默认也不贴
    store.update(rec, "c01", lambda c: c.update(sc_card=True))  # 人勾了
    c1 = store.get(rec, "c01")
    assert sc.card_on(cfg, c1) and [x["user"] for x in sc.cards(rec, c1)] == ["观众甲"]
    render.render_clip(rec, c1, version="sub", log=lambda s: None)
    cmd = calls[-1]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "-loop" in cmd and "clip_sc0.png" in cmd and rec.p("clips", "c01", "clip_sc0.png").exists()
    assert "overlay=" in graph and graph.index("overlay=") < graph.index("subtitles=clip.ass") and "enable='between(t," in graph
    render.render_clip(rec, c1, version="nosub", log=lambda s: None)
    assert "overlay=" in calls[-1][calls[-1].index("-filter_complex") + 1] and "subtitles=" not in " ".join(calls[-1])
    v = {x["key"]: x for x in render.versions(rec, store.get(rec, "c01"))}
    assert v["sub"]["cards_stale"] is False and store.get(rec, "c01")["renders"]["sub"]["cards"]
    store.update(rec, "c01", lambda c: c.update(sc_card=False))
    c1 = store.get(rec, "c01")
    assert {x["key"]: x for x in render.versions(rec, c1)}["sub"]["cards_stale"] is True
    render.render_clip(rec, c1, version="sub", force=True, log=lambda s: None)
    assert "overlay=" not in " ".join(calls[-1]) and "-filter_complex" not in calls[-1]

    # 不是回应SC 的多段候选：默认不贴；打开以后两段里念到的都贴，时间按成片算（第二段从 29.5 秒开始）
    c2 = store.get(rec, "c02")
    assert not sc.card_on(cfg, c2) and len(sc.of_cand(rec, c2)) == 3
    store.update(rec, "c02", lambda c: c.update(sc_card=True))
    got = sc.cards(rec, store.get(rec, "c02"))
    assert [x["user"] for x in got] == ["观众甲", "观众丁", "观众戊"] and got[1]["at"] == pytest.approx(29.5 + 10, abs=0.6)
    assert got[1]["until"] <= got[2]["at"]  # 不和下一张重叠
    render.render_clip(rec, store.get(rec, "c02"), version="sub", log=lambda s: None)
    graph = calls[-1][calls[-1].index("-filter_complex") + 1]
    assert graph.count("overlay=") == 3 and "xfade" in graph and graph.index("[vo]subtitles=") > graph.index("overlay=")


def test_real_ffmpeg_card(tmp_path):
    """真的跑一次 ffmpeg（合成 4 秒视频、CPU 编码）：卡片在念的时候出现、之前没有。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    cfg = _cfg(tmp_path)
    cfg["sc"]["avatar"] = False
    cfg["render"].update(max_height=360, cq=35)
    cfg["render"]["finish"]["sc"] = True  # 这里测贴 SC 卡片：全局默认不贴，打开
    rec = _rec(tmp_path, cfg, segs=[{"s": 1.0, "e": 3.0, "t": "有宝宝说今天的歌好好听"}])
    save_json(rec.p("meta.json"), {**rec.meta, "width": 640, "height": 360, "fps": 25.0, "duration": 4.0})
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=25:d=4",
                    "-f", "lavfi", "-i", "sine=f=440:d=4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(rec.src)], check=True)
    store.save(rec, {"candidates": [{"id": "c01", "start": 0.0, "end": 4.0, "status": "approved", "category": "回应SC",
                                     "sc": [{"key": "k", "user": "观众", "uid": "", "price": 1000, "text": "今天的歌好好听",
                                             "t": 0.0, "read": 1.5, "read_end": 2.0}], "sc_pick": {"k": True}}]})
    out = render.render_clip(rec, store.get(rec, "c01"), version="nosub", log=lambda s: None)

    def frame(t):
        png = subprocess.run([ff, "-v", "error", "-ss", str(t), "-i", str(out), "-frames:v", "1", "-f", "image2pipe",
                              "-vcodec", "png", "-"], capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(png)).convert("RGB")

    cw, x, y = sc.place(640, 360, cfg)
    before, during = frame(0.5), frame(3.0)
    px = (x + cw // 2, y + 20)  # 卡片上半部（1000 档浅红底）
    assert sum(before.getpixel(px)) < 60 and during.getpixel(px)[0] > 200


def test_review_sc_api(tmp_path):
    cfg, rec = _setup(tmp_path)
    ms = sc.match(sc.load(rec), SEGS, cfg)
    cands, _ = sc.candidates(cfg, sc.load(rec), ms, SEGS, 400)
    a = next(c for c in cands if c["sc"][0]["user"] == "观众甲")
    store.save(rec, {"candidates": [{**a, "id": "c01", "status": "pending"},
                                    {"id": "c02", "start": 100.0, "end": 140.0, "status": "pending", "category": "唱歌"}]})
    sc.save(rec, sc.load(rec), ms)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{RID}/cands"
    d = client.get(f"{base}/c01/sc").json()
    assert not d["on"] and not d["default"] and not d["set"] and d["items"][0]["user"] == "观众甲" and d["items"][0]["card"] is None
    d = client.put(f"{base}/c01/sc_card", json={"key": d["items"][0]["key"], "on": True}).json()  # 人勾了才贴
    assert d["on"] and d["set"] and d["items"][0]["card"] == 0
    assert d["items"][0]["card_sec"] == pytest.approx(4.1, abs=0.05)  # 「今天的歌好好听！」7 个字要 3.75 秒，念了 2.1 秒 + 2 秒更晚
    d2 = client.get(f"{base}/c02/sc").json()
    assert not d2["on"] and [x["user"] for x in d2["items"]] == ["观众丁", "观众戊"]
    r = client.get(f"{base}/c01/sc_card/0.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and Image.open(io.BytesIO(r.content)).width > 400
    assert client.get(f"{base}/c01/sc_card/9.png").status_code == 404
    assert client.put(f"{base}/c01/sc_card", json={"on": False}).json()["on"] is False
    assert store.get(rec, "c01")["sc_card"] is False
    assert client.put(f"{base}/c01/sc_card", json={"on": None}).json()["on"] is False and "sc_card" not in store.get(rec, "c01")
    assert client.put(f"{base}/c09/sc_card", json={"on": True}).status_code == 404
    cands = client.get(f"/api/streams/{RID}").json()["candidates"]
    assert next(c for c in cands if c["id"] == "c01")["category"] == "回应SC"


def test_review_sc_pick_api(tmp_path):
    """「这段回应的」一条一条勾：默认一张都不勾；单独勾、全贴 / 全不贴（清掉单独勾的）、恢复默认；
    和整条设置一样的不单独记；范围里没有的 SC 404。"""
    cfg, rec, cands = _setup2(tmp_path)
    a = {**cands[0], "id": "c01", "status": "pending", "end": 25.0, "ai_range": [cands[0]["start"], cands[0]["end"]]}
    store.save(rec, {"candidates": [a]})
    client = TestClient(create_app(cfg))
    url = f"/api/recs/{RID}/cands/c01/sc"
    d = client.get(url).json()
    keys = [x["key"] for x in d["items"]]
    assert [(x["user"], x["own"], x["on"], x["default"]) for x in d["items"]] == [
        ("观众子", True, False, False), ("观众丑", False, False, False), ("观众寅", False, False, False)]
    assert not d["on"] and not d["all"] and not d["set"] and [x["card"] for x in d["items"]] == [None, None, None]

    def put(**body):
        r = client.put(url + "_card", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    d = put(key=keys[2], on=True)
    assert [x["on"] for x in d["items"]] == [False, False, True] and d["set"] and [x["card"] for x in d["items"]] == [None, None, 0]
    assert store.get(rec, "c01")["sc_pick"] == {keys[2]: True}
    d = put(key=keys[2], on=False)  # 和默认一样：不单独记
    assert not d["set"] and "sc_pick" not in store.get(rec, "c01")
    d = put(on=True)
    assert d["all"] and store.get(rec, "c01")["sc_card"] is True and [x["card"] for x in d["items"]] == [0, 1, 2]
    d = put(key=keys[0], on=False)
    assert [x["on"] for x in d["items"]] == [False, True, True] and store.get(rec, "c01")["sc_pick"] == {keys[0]: False}
    d = put(on=False)  # 全不贴：单独勾的清掉
    assert not d["on"] and "sc_pick" not in store.get(rec, "c01") and not any(x["on"] for x in d["items"])
    d = put(on=None)
    assert [x["on"] for x in d["items"]] == [False, False, False] and not d["set"] and "sc_card" not in store.get(rec, "c01")
    assert client.put(url + "_card", json={"key": "没有这条", "on": True}).status_code == 404
