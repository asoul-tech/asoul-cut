"""候选的类别（categories.py）：老名字换新的、规则补类别（回应SC、认歌、跳舞）、人工改类别、选片提示词里的类别。"""

import pytest
from test_cut import _cfg, _rec
from test_title import FakeLLM

from asoul_cut import categories, highlight, lyrics, store
from asoul_cut.session import save_json


def test_normalize_view_and_manual():
    assert categories.normalize("唱歌") == ("歌舞", "唱") and categories.normalize("跳舞") == ("歌舞", "跳")
    assert categories.normalize("情感") == ("真情流露", None) and categories.normalize("名场面") == ("整活/名场面", None)
    assert categories.normalize("整活") == ("整活/名场面", None) and categories.normalize("杂谈") == ("其他", None)
    assert categories.normalize("") == ("", None) and categories.normalize("瞎写的") == ("", None)
    assert set(categories.CATEGORIES) <= set(categories.SCHEMA_ENUM) and "唱歌" in categories.SCHEMA_ENUM

    # 没有类别 = 未分类；模型给的；规则的（回应SC、按弹幕出的）
    assert categories.view({"category": ""})["label"] == categories.view({})["label"] == "未分类" and categories.view({})["src"] == ""
    v = categories.view({"category": "唱歌"})
    assert (v["name"], v["sub"], v["label"], v["src"]) == ("歌舞", "唱", "歌舞·唱", "model")
    assert categories.view({"category": "回应SC", "source": "sc"})["src"] == "rule"

    # 人工改：优先于自动的，自动的那份留在 auto 里；改成和自动一样的不单独记；None 恢复自动
    c = {"category": "搞笑"}
    categories.set_manual(c, "歌舞", "跳")
    v = categories.view(c)
    assert (v["label"], v["src"], v["auto"]["name"]) == ("歌舞·跳", "manual", "搞笑") and c["cat_manual"] == {"category": "歌舞", "sub": "跳"}
    categories.set_manual(c, "搞笑")
    assert "cat_manual" not in c
    categories.set_manual(c, "游戏")
    categories.set_manual(c, None)
    assert categories.label(c) == "搞笑"
    with pytest.raises(ValueError, match="类别只能是"):
        categories.set_manual(c, "唱歌")  # 老名字不能当人工选的
    with pytest.raises(ValueError, match="没有「唱」"):
        categories.set_manual(c, "游戏", "唱")


def test_decide_rules():
    # 老名字换成新的，来源还是模型
    c = {"category": "唱歌"}
    categories.decide(c)
    assert (c["category"], c["cat_sub"]) == ("歌舞", "唱") and "cat_src" not in c

    # 回应SC：source = sc 的是规则定的
    c = {"category": "回应SC", "source": "sc", "sc": [{"user": "甲", "price": 30}]}
    categories.decide(c)
    assert c["cat_rule"] == "sc" and "甲" in c["cat_why"] and categories.view(c)["src"] == "rule"

    # 认歌：唱的部分够多 → 歌舞·唱（模型原来的留在 cat_ai）；改了起止后不够了 → 回到模型的，歌名还记着；这次没认 → 不动
    c = {"category": "情感", "title": "五周年心态"}
    categories.decide(c, {"songs": [{"name": "兔子先生", "artist": ""}], "share": 0.8})
    assert (categories.label(c), c["cat_ai"], c["cat_rule"]) == ("歌舞·唱", "真情流露", "lyrics") and "《兔子先生》" in c["cat_why"]
    categories.decide(c, None, None)
    assert categories.label(c) == "歌舞·唱"
    categories.decide(c, {"songs": [{"name": "兔子先生", "artist": ""}], "share": 0.3})
    assert categories.label(c) == "真情流露" and "cat_src" not in c and c["songs"][0]["name"] == "兔子先生" and c["sing_share"] == 0.3
    assert categories.view(c)["songs"] == ["兔子先生"]
    categories.decide(c, {"songs": [], "share": 0})
    assert "songs" not in c

    # 跳舞：规则成立 → 歌舞·跳；查过不是了 → 回去
    c = {"category": "搞笑"}
    categories.decide(c, None, "几乎没说话，弹幕在说跳舞")
    assert categories.label(c) == "歌舞·跳" and c["cat_ai"] == "搞笑"
    categories.decide(c, None, "")
    assert categories.label(c) == "搞笑"

    # 模型说歌舞、没分唱跳：按标题摘要猜；按弹幕出的候选不改
    c = {"category": "歌舞", "title": "跳了一段宅舞"}
    categories.decide(c)
    assert c["cat_sub"] == "跳"
    c = {"category": "唱歌", "source": "danmaku"}
    categories.decide(c, {"songs": [], "share": 0}, "")
    assert categories.label(c) == "歌舞·唱" and categories.view(c)["src"] == "rule"
    assert categories.guess_sub("唱完又跳了一段") is None


SEGS = [
    {"s": 10.0, "e": 14.0, "t": "今天跟大家讲一个特别好笑的事情"},
    {"s": 14.5, "e": 19.0, "t": "就是我昨天出门的时候摔了一跤哈哈哈"},
    {"s": 60.0, "e": 64.0, "t": "啦啦啦小兔子乖乖把门开开"},
    {"s": 64.5, "e": 68.0, "t": "快点开开我要进来"},
    {"s": 68.5, "e": 72.0, "t": "不开不开我不开"},
    {"s": 150.0, "e": 151.0, "t": "嗯"},
]


def _dm(t0, t1, text, n):
    return [{"t": t0 + (t1 - t0) * i / n, "k": "dm", "x": text, "u": f"u{i}"} for i in range(n)]


def test_fill_songs_and_dance(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["lyrics"] = True
    cands = [
        {"id": "c01", "start": 9.0, "end": 20.0, "category": "搞笑", "title": "摔跤", "status": "pending", "source": "llm"},
        {"id": "c02", "start": 58.0, "end": 74.0, "category": "互动", "title": "唱了一首儿歌", "status": "pending", "source": "llm"},
        {"id": "c03", "start": 120.0, "end": 160.0, "category": "整活", "title": "开场表演", "status": "pending", "source": "llm"},
        {"id": "c04", "start": 60.0, "end": 70.0, "category": "唱歌", "title": "并掉的", "status": "merged", "source": "llm"},
    ]
    rec = _rec(tmp_path, cfg, dur=300.0, segs=SEGS, cands=cands)
    # 120~160 秒几乎没说话、弹幕刷跳舞（弹幕的时间比画面晚 delay_sec，往后放一点）
    delay = cfg["danmaku"]["delay_sec"]
    save_json(rec.p("danmaku.json"), _dm(10 + delay, 20 + delay, "哈哈哈", 20) + _dm(120 + delay, 160 + delay, "跳舞好好看", 30)
              + _dm(120 + delay, 160 + delay, "来了", 40))
    asked = []

    def fake_correct(segs, api=None, log=print, max_songs=2, raise_errors=False):
        asked.append(segs[0]["t"] if segs else "")
        sung = [s for s in segs if "开" in s["t"]]
        if not sung:
            return segs, []
        return segs, [{"id": 1, "name": "小兔子乖乖", "artist": "儿歌",
                       "fixed": [{"s": s["s"], "e": s["e"], "asr": s["t"], "lyric": s["t"], "ratio": 1.0} for s in sung]}]

    monkeypatch.setattr(lyrics, "correct", fake_correct)
    monkeypatch.setattr(lyrics.Library, "__init__", lambda self, folder: setattr(self, "songs", [1]))
    logs = []
    st = categories.fill(rec, log=logs.append)
    doc = {c["id"]: c for c in store.load(rec)["candidates"]}
    assert categories.label(doc["c02"]) == "歌舞·唱" and doc["c02"]["songs"] == [{"name": "小兔子乖乖", "artist": "儿歌"}]
    assert doc["c02"]["cat_ai"] == "互动" and doc["c02"]["sing_share"] >= 0.5
    assert categories.label(doc["c03"]) == "歌舞·跳" and "跳舞" in doc["c03"]["cat_why"] and doc["c03"]["cat_ai"] == "整活/名场面"
    assert categories.label(doc["c01"]) == "搞笑" and "cat_src" not in doc["c01"]
    assert doc["c04"]["category"] == "唱歌"  # 并进别的候选的不动
    assert len(asked) == 1  # 只认像在唱歌的（标题里有「唱」）：c01 没去认
    assert st["src"] == {"model": 1, "rule": 2, "manual": 0, "": 0} and st["label"]["歌舞·唱"] == 1
    assert rec.p("clips", "c02", "lyrics.json").exists()  # 认歌结果和出片共用一份缓存

    # 认歌联网出错：这次不按歌名改，已有的不动，说一声
    def broken(*a, **k):
        raise RuntimeError("网络不通")

    monkeypatch.setattr(lyrics, "correct", broken)
    store.update(rec, "c02", lambda c: c.update(end=75.0))  # 改了起止，缓存对不上，要重新认
    logs.clear()
    categories.fill(rec, log=logs.append)
    assert categories.label(store.get(rec, "c02")) == "歌舞·唱" and any("认歌没成" in x for x in logs)

    # 不联网（songs=False）：只跑不联网的规则
    categories.fill(rec, log=lambda s: None, songs=False)
    assert categories.label(store.get(rec, "c03")) == "歌舞·跳"


def test_highlight_prompt_and_categories(tmp_path, monkeypatch):
    """选片：提示词里有每一类的说明；模型写老名字（唱歌、名场面、跳舞）也认，存成新的。"""
    cfg = _cfg(tmp_path)
    cfg["sc"]["enabled"] = False
    cfg["highlight"].update(merge=False, top_k_min=1)
    rec = _rec(tmp_path, cfg, dur=300.0, segs=SEGS)
    save_json(rec.p("danmaku.json"), [])
    fake = FakeLLM({"highlights": [
        {"start_line": 2, "end_line": 4, "title": "儿歌", "summary": "唱了小兔子乖乖", "reason": "r", "category": "唱歌", "score": 8},
        {"start_line": 0, "end_line": 1, "title": "摔跤", "summary": "s", "reason": "r", "category": "名场面", "score": 7},
        {"start_line": 5, "end_line": 5, "title": "宅舞", "summary": "跳了一段", "reason": "r", "category": "歌舞", "score": 6}]})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: fake)
    f = highlight.Finder(rec)
    out = f.ask(0, 300, max_n=3)  # 一个窗口问出来的（定稿时还要去重，这里只看类别）
    f.raw_log.close()
    assert categories.prompt_block() in fake.prompts[0] and "搞笑|互动|歌舞|真情流露|整活/名场面|游戏|回应SC|其他" in fake.prompts[0]
    got = {c["title"]: categories.label(c) for c in out}
    assert got == {"儿歌": "歌舞·唱", "摔跤": "整活/名场面", "宅舞": "歌舞·跳"}
