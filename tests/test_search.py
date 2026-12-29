"""按字幕 / 弹幕找时间点：怎么比对、弹幕扎堆、跳到哪；审核页面 /api/streams/{rid}/search；
看直播的 /api/dm（叠弹幕）、/api/subs（叠字幕）、/api/search。"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient
from test_cut import R2
from test_danmaku_render import _d, _sc_el, _setup, _xml
from test_watch import ROOM, svc  # noqa: F401 — svc 是看直播的夹具

from asoul_cut import search
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json, work_dir_for
from asoul_cut.watch.service import create_app as watch_app


def _ev(t, x, k="dm", **kw):
    return {"t": t, "k": k, "x": x, "u": "观众", **kw}


def test_terms_and_match():
    """空格隔开都要有；不分大小写、全角半角；原文里的空格不挡。"""
    assert search.terms_of("  哈哈  ＡＢ  哈哈 ") == ["哈哈", "ab"]
    assert search.terms_of("") == []
    assert search.match("我AB了，哈哈哈", ["哈哈", "ab"]) and search.match("Ａ Ｂ 哈哈", ["ab", "哈哈"])
    assert not search.match("只有哈哈", ["哈哈", "ab"]) and not search.match("什么都有", [])


def test_tx_hits():
    segs = [{"s": 10.0, "e": 12.0, "t": "今天吃什么", "member": "嘉然"}, {"s": 20.0, "e": 21.0, "t": "吃饭", "deleted": True},
            {"s": 30.5, "e": 32.0, "t": "吃什么好呢"}]
    got = search.tx_hits(segs, ["吃什么"])
    assert [(x["t"], x["at"], x["who"]) for x in got] == [(10.0, 9.0, "嘉然"), (30.5, 29.5, "")]  # 删掉的不算，跳到开头前 1 秒


def test_dm_hits_piles():
    """命中的弹幕隔不到 20 秒的算一堆：条数、最多的几种说法、最密的 10 秒；跳到最密那段开头再往前（观众延迟 + 3 秒）。
    SC 一条一条列；抽奖这类自动弹幕、表情弹幕（字只是表情名）不算。"""
    evs = [_ev(100, "哈哈哈"), _ev(130, "哈哈"), _ev(131, "哈哈哈"), _ev(132, "哈哈哈"), _ev(133, "哈哈哈哈"),
           _ev(134, "参与天选 哈哈", auto=1), _ev(134.5, "[哈哈表情包_大笑]", emo=1), _ev(135, "哈哈 好好笑", k="sc", v=30, u="老板"),
           _ev(200, "没关系")]
    got = search.dm_hits(sorted(evs, key=lambda e: e["t"]), ["哈哈"], delay=6)
    assert [x["k"] for x in got] == ["dm", "dm", "sc"]
    one, pile, sc = got
    assert one["n"] == 1 and one["who"] == "观众" and one["at"] == 100 - 9
    assert pile["n"] == 4 and pile["t"] == 130 and pile["t1"] == 133 and pile["xs"][0] == ["哈哈哈", 2, [[0, 2]]] and pile["who"] == ""
    assert pile["peak"] == 130 and pile["at"] == 121
    assert sc["x"] == "哈哈 好好笑" and sc["who"] == "老板" and sc["v"] == 30 and sc["at"] == 126
    # 一堆拉得很长时跳到最密的那 10 秒，不是第一条
    evs = [_ev(t, "草") for t in (0, 15, 30, 45, 50, 51, 52, 53, 54)]
    pile = search.dm_hits(evs, ["草"], delay=0)[0]
    assert pile["n"] == 9 and pile["peak"] == 45 and pile["at"] == 42


def test_trim_limits(monkeypatch):
    monkeypatch.setattr(search, "LIMITS", {"tx": 2, "dm": 1, "sc": 1})
    items = [{"k": "tx", "at": t} for t in (5, 1, 3)] + [{"k": "dm", "at": 9, "n": 2}, {"k": "dm", "at": 2, "n": 50}]
    keep, total, lvn = search.trim(items)
    assert total == {"tx": 3, "dm": 2} and lvn == {"0": 5}
    assert [(x["k"], x["at"]) for x in keep] == [("tx", 1), ("dm", 2), ("tx", 3)]  # 字幕留前面的、弹幕留条数多的，按时间排
    # 先按档次：原字的全留着，拼音的排后面、超了先扔
    items = [{"k": "tx", "at": 1, "lv": 3}, {"k": "tx", "at": 9, "lv": 0}, {"k": "tx", "at": 5, "lv": 1}]
    keep, total, lvn = search.trim(items)
    assert [(x["lv"], x["at"]) for x in keep] == [(0, 9), (1, 5)] and lvn == {"0": 1, "1": 1, "3": 1}


def test_pinyin_levels():
    """原字 0 > 拼音相同 1 > 读音相近 3；按读音找要两个汉字以上；多音字只算常用的 + 词组里用到过的读音；数字按中文读。"""
    q = search.Query("乃琳")
    assert q.find("乃琳在吗") == (0, [[0, 2]])
    assert q.find("奶琳在吗") == (1, [[0, 2]])          # 同音字
    assert q.find("你好乃玲") == (3, [[2, 4]])          # 前后鼻音不分
    assert q.find("嘉然") is None
    assert search.Query("琳").find("玲") is None         # 一个字只按原字
    assert search.Query("是不是").find("四不四") == (3, [[0, 3]])  # 平翘舌不分
    assert search.Query("银航").find("去银行") == (1, [[1, 3]])    # 「行」读 hang（银行）也算
    assert search.Query("乃琳").find("爱琳") is None      # 「乃」的冷门读音 ai 不算
    assert search.Query("666").find("聊聊聊") is None     # 「聊」的冷门读音 liu 不算
    assert search.Query("666").find("六六六") == (1, [[0, 3]])
    # 几个词都要有，档次按最差的那个；标的位置是原文里的（全角、空格都对得回去）
    assert search.Query("乃琳 嘉然").find("奶琳和嘉然") == (1, [[0, 2], [3, 5]])
    assert search.Query("ab 嘉然").find("Ａ Ｂ 佳然") == (1, [[0, 3], [4, 6]])
    assert search.Query("乃琳 嘉然").find("只有奶琳") is None


def test_pinyin_letters():
    """打拼音字母：全拼对上算拼音相同（1），有首字母 / 没打完的算拼音缩写（2，要打够 3 个字母）；至少对上两个字。"""
    assert search.Query("jiaran").find("嘉然好") == (1, [[0, 2]])
    assert search.Query("JiaRan").find("佳然") == (1, [[0, 2]])
    assert search.Query("jran").find("今天嘉然来了") == (2, [[2, 4]])
    assert search.Query("jiar").find("嘉然") == (2, [[0, 2]])
    assert search.Query("jr").find("嘉然") is None        # 两个字母太短，只按原字
    assert search.Query("jr").find("jr来了") == (0, [[0, 2]])
    assert search.Query("jia").find("回家") is None       # 只对上一个字的不算
    assert search.Query("zhangsan").find("张三") == (1, [[0, 2]])
    assert search.Query("zsan").find("张三") == (2, [[0, 2]])
    assert search.Query("zhsan").find("张三") == (2, [[0, 2]])
    assert search.Query("jiaran").find("帝江然比") is None  # jia 只是 jiang 的开头：只打一半的不认
    assert search.Query("jran").find("就让回") is None     # ran 只是 rang 的开头


def test_dm_piles_by_level():
    """不同档次的弹幕分开扎堆：原字的一堆在前，同音的另一堆在后；每种说法带标哪几段。"""
    evs = [_ev(0, "嘉然"), _ev(1, "佳然来了"), _ev(2, "嘉然嘉然")]
    a, b = search.dm_hits(evs, search.Query("嘉然"), delay=0)
    assert (a["lv"], a["n"], b["lv"], b["n"]) == (0, 2, 1, 1)
    assert a["xs"] == [["嘉然", 1, [[0, 2]]], ["嘉然嘉然", 1, [[0, 4]]]] and b["xs"] == [["佳然来了", 1, [[0, 2]]]]


# ---------------------------------------------------------------- 审核页面

def test_review_search(tmp_path):
    """审核页面顶栏「搜索」：这场每个文件的转写（叠了人工改字）和弹幕；每条带 rid、off（开播后晚了几秒）、at。"""
    segs = [{"s": 10.0, "e": 12.0, "t": "今天吃什么"}, {"s": 40.0, "e": 42.0, "t": "随便"}]
    els = [_d(50.0, "吃什么啊"), _d(51.0, "吃什么"), _d(300.0, "别的"), _sc_el(60.0, "老板", 30, "吃什么都行")]
    cfg, rec = _setup(tmp_path, els, [], segs=segs)
    c = TestClient(create_app(cfg))
    d = c.get(f"/api/streams/{R2}/search", params={"q": "吃什么"}).json()
    assert d["terms"] == ["吃什么"] and d["notx"] == [] and d["total"] == {"tx": 1, "dm": 1, "sc": 1} and d["lv"] == {"0": 3}
    assert [(x["k"], x["at"], x["rid"], x["off"]) for x in d["items"]] == [("tx", 9.0, R2, 0.0), ("dm", 41.0, R2, 0.0), ("sc", 51.0, R2, 0.0)]
    assert d["items"][1]["n"] == 2
    # 打拼音也找得到：全拼算拼音相同，每条带标哪几段
    d = c.get(f"/api/streams/{R2}/search", params={"q": "chishenme"}).json()
    assert d["lv"] == {"1": 3} and d["items"][0]["hl"] == [[2, 5]] and d["items"][1]["xs"][0][2] == [[0, 3]]
    # 人改过的字照样搜得到（原文搜不到了）
    assert c.put(f"/api/recs/{R2}/edits", json={"s": 40.0, "orig": "随便", "text": "随便吃点什么"}).status_code == 200
    d = c.get(f"/api/streams/{R2}/search", params={"q": "随便 什么"}).json()
    assert [(x["k"], x["x"]) for x in d["items"]] == [("tx", "随便吃点什么")]
    assert c.get(f"/api/streams/{R2}/search", params={"q": " "}).json()["items"] == []


# ---------------------------------------------------------------- 看直播

def _dm_line(t, text, **kw):
    return ET.tostring(_d(t, text, **kw), encoding="unicode")


def test_watch_dm_subs_search(svc):  # noqa: F811
    """看直播：/api/dm 给这个文件某段时间的弹幕（边录边写的 XML 增量读，新写的下次就有；自动弹幕、表情弹幕不给），
    /api/subs 给跟直播的转写（没有工作目录 has false），/api/search 在这个房间最近的文件里找。"""
    cfg, w, f1, f2, t2 = svc["cfg"], svc["w"], svc["f1"], svc["f2"], svc["t2"]
    c = TestClient(watch_app(w))
    xml = f2.with_suffix(".xml")
    lines = [_dm_line(3.0, "哈哈哈"), _dm_line(4.0, "哈哈哈", color=0x00FF00), _dm_line(5.0, "顶上的", mode=5),
             _dm_line(6.0, "参与天选", msg_type=1), _dm_line(7.0, "赞", dm_type=1)]
    xml.write_text('<?xml version="1.0" encoding="utf-8"?>\n<i>\n' + "\n".join(lines) + "\n", encoding="utf-8")  # 还在写：没有 </i>

    def dm(t0, t1, f=f2):
        return c.get("/api/dm", params={"room": ROOM, "file": f.name, "t0": t0, "t1": t1}).json()

    d = dm(0, 60)
    assert d["items"] == [[3.0, "哈哈哈", "", 1], [4.0, "哈哈哈", "#00FF00", 1], [5.0, "顶上的", "", 5]]
    assert d["end"] == 7.0 and d["offset"] == cfg["render"]["danmaku"]["offset"]
    assert [x[0] for x in dm(4.0, 5.0)["items"]] == [4.0]
    with xml.open("a", encoding="utf-8") as fh:  # 录制接着写
        fh.write(_dm_line(29.0, "哈哈好好笑") + "\n")
    assert dm(7.0, 60)["items"] == [[29.0, "哈哈好好笑", "", 1]]  # 隔了 25 秒：搜索时另算一堆
    assert dm(0, 60, f=f1)["items"] == []  # 没有 XML 的文件
    assert c.get("/api/dm", params={"room": ROOM, "file": "别的.flv", "t0": 0, "t1": 9}).status_code == 404

    s = c.get("/api/subs", params={"room": ROOM, "file": f2.name, "t0": 0, "t1": 60}).json()
    assert s == {"has": False, "segs": [], "covered": 0}
    work = work_dir_for(cfg, f2)
    work.mkdir(parents=True)
    save_json(work / "meta.json", {"duration": 30.0, "source": str(f2)})
    save_json(work / "transcript.json", {"partial": True, "covered": 25.0, "segments": [
        {"s": 2.0, "e": 4.0, "t": "大家好，哈哈。", "member": "贝拉"}, {"s": 40.0, "e": 41.0, "t": "后面的"}]})
    s = c.get("/api/subs", params={"room": ROOM, "file": f2.name, "t0": 0, "t1": 30}).json()
    assert s["has"] is True and s["covered"] == 25.0 and s["segs"] == [{"s": 2.0, "e": 4.0, "t": "大家好 哈哈", "m": "贝拉"}]

    r = c.get("/api/search", params={"room": ROOM, "q": "哈哈"}).json()
    assert r["notx"] == [f1.name] and r["total"] == {"tx": 1, "dm": 2}
    p1, tx, p2 = r["items"]  # 按跳到的时间排：弹幕那堆往前退到了 0 秒
    assert tx["k"] == "tx" and tx["file"] == f2.name and tx["abs"] == round(t2 + 1.0, 3) and tx["who"] == "贝拉"
    assert p1["n"] == 2 and p1["at"] == 0 and p2["n"] == 1 and p2["abs"] == round(t2 + 29 - 9, 3)
    assert c.get("/api/search", params={"room": ROOM, "q": ""}).json()["items"] == []
    assert c.get("/api/search", params={"room": "1", "q": "哈哈"}).json()["items"] == []


def test_watch_rooms_sub_colors(svc):  # noqa: F811
    d = TestClient(watch_app(svc["w"])).get("/api/rooms").json()
    assert d["sub"]["colors"]["嘉然"] == svc["cfg"]["subtitle"]["colors"]["嘉然"] and d["sub"]["other"]
    assert d["dm_offset"] == svc["cfg"]["render"]["danmaku"]["offset"]


def test_xml_helper_roundtrip(tmp_path):
    """_xml 写的完整 XML 也能读（看直播读的是录完的文件时）。"""
    p = tmp_path / "a.xml"
    _xml(p, [_d(1.0, "一")])
    from asoul_cut.danmaku import XmlTail

    assert [e["x"] for e in XmlTail(p).poll()] == ["一"]
