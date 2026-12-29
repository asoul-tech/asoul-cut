"""人认 SC：「念到的 SC」下面列这段时间发出的其他 SC，规则没对上的人点「就是这条」认在播放位置念的；
认了默认贴卡片、起标题时交代在念观众的 SC，重算候选时留着。不联网。"""

from fastapi.testclient import TestClient
from test_sc import SEGS, _setup
from test_title import RID

from asoul_cut import sc, store
from asoul_cut.follow import HUMAN_WORK, REVIEW_KEYS
from asoul_cut.review.server import create_app

BASE = f"/api/recs/{RID}/cands/c01"


def _prep(tmp_path, start=118.0, end=135.0):
    cfg, rec = _setup(tmp_path)
    scs = sc.load(rec)
    sc.save(rec, scs, sc.match(scs, SEGS, cfg))
    store.save(rec, {"candidates": [{"id": "c01", "start": start, "end": end, "source": "manual", "status": "pending",
                                     "title": "感冒那段", "llm_score": 5}]})
    return cfg, rec, {s["user"]: s["key"] for s in scs}


def test_nearby_lists_unread_scs_in_window(tmp_path):
    cfg, rec, keys = _prep(tmp_path)
    d = TestClient(create_app(cfg)).get(f"{BASE}/sc").json()
    have = {x["user"] for x in d["items"]}
    assert {"观众丁", "观众戊"} <= have  # 规则比对到在 120 秒念的
    near = {x["user"]: x for x in d["nearby"]}
    # 片段往前 window_sec（600）秒到结尾发出的、还没算念到的都列：念在别处的写在哪念的，没对上的写 None
    assert near["观众甲"]["elsewhere"] is not None and near["观众甲"]["elsewhere"] < 118
    assert any(x["elsewhere"] is None for x in near.values())  # 规则没找到念的地方的也列（「五周年快乐」两人发只算给一个）
    assert "超级无敌小饼干" not in near  # 150 秒发的，片段 135 秒就结束了
    assert not have & set(near)
    assert d["window"] == cfg["sc"]["window_sec"]


def test_manual_mark_and_cards(tmp_path):
    cfg, rec, keys = _prep(tmp_path)
    client = TestClient(create_app(cfg))
    d = client.put(f"{BASE}/sc_manual", json={"key": keys["观众丙"], "read": 129.0}).json()
    it = next(x for x in d["items"] if x["user"] == "观众丙")
    assert it["manual"] and it["how"] == sc.MANUAL and it["read"] == 129.0
    assert not it["on"] and not it["default"] and it["card"] is None  # 认了不等于贴
    assert all(x["user"] != "观众丙" for x in d["nearby"])
    c = store.get(rec, "c01")
    assert c["sc_manual"] == {keys["观众丙"]: {"read": 129.0}}
    d = client.put(f"{BASE}/sc_card", json={"key": keys["观众丙"], "on": True}).json()  # 勾了才贴
    assert next(x for x in d["items"] if x["user"] == "观众丙")["card"] is not None
    assert any(x["key"] == keys["观众丙"] for x in sc.cards(rec, store.get(rec, "c01")))
    assert "五周年快乐" in sc.title_block(rec, c)  # 起标题时交代这段在念观众的 SC
    # 规则比对到的别的 SC 不贴
    assert not next(x for x in d["items"] if x["user"] == "观众丁")["on"]

    # 认了在别处念的那条：以人认的为准
    d = client.put(f"{BASE}/sc_manual", json={"key": keys["观众甲"], "read": 125.0}).json()
    assert next(x for x in d["items"] if x["user"] == "观众甲")["read"] == 125.0

    # 去掉：回到列表里
    d = client.put(f"{BASE}/sc_manual", json={"key": keys["观众丙"], "read": None}).json()
    assert all(x["user"] != "观众丙" for x in d["items"]) and any(x["user"] == "观众丙" for x in d["nearby"])
    d = client.put(f"{BASE}/sc_manual", json={"key": keys["观众甲"], "read": None}).json()
    assert "sc_manual" not in store.get(rec, "c01")


def test_manual_rejects_bad_input(tmp_path):
    cfg, rec, keys = _prep(tmp_path)
    client = TestClient(create_app(cfg))
    r = client.put(f"{BASE}/sc_manual", json={"key": keys["观众丙"], "read": 300.0})
    assert r.status_code == 400 and "片段里" in r.json()["detail"]
    r = client.put(f"{BASE}/sc_manual", json={"key": "1.000:nobody", "read": 129.0})
    assert r.status_code == 400 and "没有这条 SC" in r.json()["detail"]
    assert "sc_manual" not in store.get(rec, "c01")


def test_manual_kept_when_candidates_recomputed():
    assert "sc_manual" in REVIEW_KEYS and "sc_manual" in HUMAN_WORK
    assert "notes" in REVIEW_KEYS  # 说明文字原来漏了：AI 候选被认成同一条时会丢
