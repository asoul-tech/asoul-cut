"""候选在时间轴上的分布总览（overview.py）和审核接口：泳道分配（重叠的不在同一行）、接口返回类别和泳道、改类别能存、
规则补类别排进任务队列、整场弹幕热度。"""

import itertools
import random
import time

from fastapi.testclient import TestClient
from test_categories import SEGS, _dm
from test_cut import R1, R2, _cfg, _rec

from asoul_cut import categories, overview, store
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json


def _overlap(a, b, gap=0.0):
    return a[0] < b[1] + gap and b[0] < a[1] + gap


def test_lanes():
    spans = [(0, 10), (5, 15), (10, 20), (12, 13), (30, 40), (20, 30)]
    ls = overview.lanes(spans)
    for i, j in itertools.combinations(range(len(spans)), 2):
        if spans[i][0] < spans[j][1] and spans[j][0] < spans[i][1]:  # 真重叠的不在同一行
            assert ls[i] != ls[j], (spans[i], spans[j])
    assert max(ls) + 1 == 3  # 12~13 那一刻叠了三个
    assert ls[0] == ls[2] == ls[5] == ls[4] == 0  # 首尾相接的可以同一行，按开始时间先放
    assert overview.lanes([]) == [] and overview.lanes([(1, 2), (1.2, 1.8)], gap=0.5) == [0, 1]
    # 随机：重叠的永远不在同一行，行数 = 同一时刻最多叠了几个
    rnd = random.Random(7)
    for _ in range(200):
        sp = [(a, a + rnd.uniform(1, 30)) for a in (rnd.uniform(0, 100) for _ in range(rnd.randint(1, 15)))]
        ls = overview.lanes(sp, gap=0.5)
        assert all(ls[i] != ls[j] for i, j in itertools.combinations(range(len(sp)), 2) if _overlap(sp[i], sp[j], 0.5))
        deepest = max(sum(1 for s in sp if s[0] - 0.5 < t[0] + 1e-9 < s[1] + 0.5) for t in sp)
        assert max(ls) + 1 <= deepest


def test_assign_stream_lanes():
    """一场直播的几个文件：时间按开播后算（跨文件的段按它那个文件换算），多段按整体范围，落选的排在后面。"""
    cands = [
        {"rid": "a", "offset": 0, "start": 0, "end": 50},
        {"rid": "a", "offset": 0, "start": 40, "end": 60, "dropped": True},
        {"rid": "a", "offset": 0, "start": 90, "end": 100, "parts": [{"s": 90, "e": 95}, {"rid": "b", "s": 0, "e": 10}]},
        {"rid": "b", "offset": 100, "start": 5, "end": 20},  # 开播后 105~120，和上一条的第二段（100~110）重叠
        {"rid": "b", "offset": 100, "start": 50, "end": 60},
    ]
    overview.assign(cands, {"a": 0, "b": 100})
    assert [c["lane"] for c in cands] == [0, 1, 0, 1, 0]
    # 落选的放得下就放进已有的行里：没落选的只有 1 行时，和第一条重叠的落选的开新行
    cands = [{"rid": "a", "offset": 0, "start": 0, "end": 50}, {"rid": "a", "offset": 0, "start": 60, "end": 70, "dropped": True},
             {"rid": "a", "offset": 0, "start": 10, "end": 20, "dropped": True}]
    overview.assign(cands, {"a": 0})
    assert [c["lane"] for c in cands] == [0, 0, 1]


def test_api_categories_and_overview(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cands = [{"id": "c01", "start": 9.0, "end": 20.0, "category": "情感", "title": "a", "status": "pending", "source": "llm"},
             {"id": "c02", "start": 15.0, "end": 30.0, "category": "", "title": "b", "status": "approved", "source": "manual"},
             {"id": "c03", "start": 100.0, "end": 120.0, "category": "回应SC", "title": "c", "status": "pending", "source": "sc",
              "sc": [{"key": "k", "user": "甲", "price": 30}]}]
    rec = _rec(tmp_path, cfg, dur=300.0, segs=SEGS, cands=cands)
    save_json(rec.p("danmaku.json"), _dm(10, 200, "哈哈哈", 100))
    client = TestClient(create_app(cfg))
    d = client.get(f"/api/streams/{R2}").json()
    by = {c["id"]: c for c in d["candidates"]}
    assert [x["name"] for x in d["categories"]] == categories.CATEGORIES and d["cat_unset"] == "未分类"
    assert d["categories"][2]["subs"] == ["唱", "跳"]
    assert (by["c01"]["cat"]["name"], by["c01"]["cat"]["src"]) == ("真情流露", "model")
    assert by["c02"]["cat"]["name"] == "未分类" and by["c03"]["cat"]["src"] == "rule"
    assert by["c01"]["lane"] != by["c02"]["lane"] and by["c03"]["lane"] == 0  # 重叠的分在两行

    # 改类别：存进 cat_manual；不认识的 400；null 恢复自动；别的网站发来的挡掉
    base = f"/api/recs/{R2}/cands/c01/category"
    r = client.put(base, json={"category": "歌舞", "sub": "唱"}).json()
    assert r["cat"]["label"] == "歌舞·唱" and r["cat"]["src"] == "manual" and r["cat"]["auto"]["name"] == "真情流露"
    assert store.get(rec, "c01")["cat_manual"] == {"category": "歌舞", "sub": "唱"}
    assert client.get(f"/api/streams/{R2}").json()["candidates"][0]["cat"]["label"] == "歌舞·唱"
    assert client.put(base, json={"category": "唱歌"}).status_code == 400
    assert client.put(base, json={"category": "搞笑", "sub": "跳"}).status_code == 400
    assert client.put(f"/api/recs/{R2}/cands/c99/category", json={"category": "搞笑"}).status_code == 404
    assert client.put(base, json={"category": "搞笑"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.put(base, json={"category": None}).json()["cat"]["src"] == "model" and "cat_manual" not in store.get(rec, "c01")

    # 规则补类别：排进任务队列，老名字换成新的、回应SC 标规则
    job = client.post(f"/api/streams/{R2}/categories").json()
    assert job["key"] == f"{R2}/categories"
    for _ in range(100):
        j = next(x for x in client.get("/api/jobs").json() if x["key"] == job["key"])
        if j["state"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert j["state"] == "done", j["log"]
    assert store.get(rec, "c01")["category"] == "真情流露" and store.get(rec, "c03")["cat_rule"] == "sc"

    # 整场热度：每 step 秒一个点，没有弹幕的文件是 None
    h = client.get(f"/api/streams/{R2}/heat?points=100").json()
    assert h["step"] == 3 and len(h["heat"]) == 100 and h["heat"][5] is not None


def test_stream_heat_two_files(tmp_path):
    """两个录播文件：后一个按它比开播晚多少秒接在后面，中间没录到的是 None。"""
    cfg = _cfg(tmp_path)
    a = _rec(tmp_path, cfg, rid=R1, dur=100.0, cands=[])
    b = _rec(tmp_path, cfg, rid=R2, dur=100.0, cands=[])
    save_json(a.p("danmaku.json"), _dm(0, 100, "哈", 50))
    from asoul_cut.danmaku import Danmaku

    out = overview.stream_heat([(a, 0.0), (b, 150.0)], lambda r: Danmaku.load(r) if r is a else None, points=50)
    assert out["step"] == 5 and out["duration"] == 250.0 and len(out["heat"]) == 50
    assert out["heat"][0] is not None and out["heat"][25] is None and out["heat"][40] is None


def test_pages_have_filter_and_overview(tmp_path):
    """审核页面有类别筛选和候选分布总览、改类别的下拉框（id 不和字幕样式的 subSel 撞），话题时间轴的候选按类别上色；
    三套主题都有类别颜色。"""
    client = TestClient(create_app(_cfg(tmp_path)))
    page = client.get("/").text
    for key in ('id="ovw"', 'id="catF"', 'id="ovwLanes"', "/api/streams/${gid}/heat", "/category'", 'id="catSub"', "asoul.listFilter"):
        assert key in page, key
    assert page.count('id="subSel"') == 1
    assert "catColor" in client.get("/timeline").text
    css = client.get("/ui/theme.css").text
    assert css.count("--cat-1:") == 3 and css.count("--cat-none:") == 3
