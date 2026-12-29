"""SC 卡片的头像和名字打码：每张单独选 / 整条全打，内容和金额不打；马赛克不碰真头像、真名字；成片、弹幕版侧栏、审核页面都按它；
打了码的算「设置变了」，没打码的老记录不受影响。不联网。"""

import hashlib
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from test_sc import SEGS, _cfg, _setup
from test_title import RID

from asoul_cut import danmaku_render, render, sc, store
from asoul_cut.follow import HUMAN_WORK, REVIEW_KEYS
from asoul_cut.review.server import create_app

ITEM = {"key": "12.000:1001", "t": 12.0, "price": 30, "user": "超级无敌小饼干", "uid": "1001", "text": "今天的歌好好听！"}


def _bbox(a, b):
    return ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox()


def test_mosaic_hides_only_face_and_name(tmp_path):
    cfg = _cfg(tmp_path)
    plain, m = sc.card_png(cfg, ITEM, 400), sc.card_png(cfg, ITEM, 400, mosaic=True)
    assert plain.size == m.size  # 卡片大小不变
    box = _bbox(plain, m)
    assert box and box[3] <= 8 + 62  # 只有上半部（头像和名字）变了，下半部的内容一模一样
    # 金额那一行也没动：上半部里金额的位置（名字下面）和原来一样
    price = (8 + 12 + 44 + 10, 8 + 9 + 23, 8 + 12 + 44 + 10 + 80, 8 + 9 + 23 + 18)
    assert ImageChops.difference(plain.crop(price).convert("RGB"), m.crop(price).convert("RGB")).getbbox() is None


def test_mosaic_does_not_depend_on_real_name_or_avatar(tmp_path):
    """换一个名字、换一张头像，打了码的卡片一个像素都不变：真的信息没进图里。"""
    cfg = _cfg(tmp_path)
    a = sc.card_png(cfg, ITEM, 400, mosaic=True)
    b = sc.card_png(cfg, {**ITEM, "user": "另一个人的名字特别特别长", "uid": "999"}, 400, Image.new("RGB", (128, 128), "red"), mosaic=True)
    assert _bbox(a, b) is None
    assert _bbox(a, sc.card_png(cfg, {**ITEM, "t": 13.0}, 400, mosaic=True))  # 不同的 SC 色块不一样，不是一块固定的贴图


def test_mosaic_wanted_order():
    assert not sc.mosaic_wanted({}, "a")
    assert sc.mosaic_wanted({"sc_mosaic": True}, "a")
    assert not sc.mosaic_wanted({"sc_mosaic": True, "sc_mosaic_pick": {"a": False}}, "a")  # 单独设的优先
    assert sc.mosaic_wanted({"sc_mosaic_pick": {"a": True}}, "a") and not sc.mosaic_wanted({"sc_mosaic_pick": {"a": True}}, "b")


def _cand(rec):
    ms = sc.match(sc.load(rec), SEGS, rec.cfg)
    cands, _ = sc.candidates(rec.cfg, sc.load(rec), ms, SEGS, 400)
    a = next(c for c in cands if c["sc"][0]["user"] == "观众甲")
    store.save(rec, {"candidates": [{**a, "id": "c01", "status": "pending", "sc_pick": {a["sc"][0]["key"]: True}}]})  # 人勾了贴
    return a["sc"][0]["key"]


def test_api_and_digest(tmp_path):
    cfg, rec = _setup(tmp_path)
    key = _cand(rec)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{RID}/cands/c01"

    d0 = render.cards_digest(rec, store.get(rec, "c01"))
    got = sc.cards(rec, store.get(rec, "c01"))
    assert d0 == hashlib.sha1(json.dumps([[x["key"], x["at"], x["until"]] for x in got]).encode()).hexdigest()[:12]  # 没打码的指纹和以前一样
    assert render.render_params(rec, store.get(rec, "c01"), "sub").get("sc_mosaic") is None

    plain = Image.open(io.BytesIO(client.get(f"{base}/sc_card/0.png").content))
    info = client.get(f"{base}/sc").json()
    assert info["items"][0]["mosaic"] is False and info["mosaic_all"] is False and info["mosaic_set"] is False

    info = client.put(f"{base}/sc_mosaic", json={"key": key, "on": True}).json()
    assert info["items"][0]["mosaic"] is True and info["mosaic_set"] is True
    c = store.get(rec, "c01")
    assert c["sc_mosaic_pick"] == {key: True} and "sc_mosaic" not in c
    assert _bbox(plain, Image.open(io.BytesIO(client.get(f"{base}/sc_card/0.png").content)))  # 审核页面的卡片图跟着变
    assert render.cards_digest(rec, c) != d0  # 出过的片会标「出完又改过 SC 卡片」
    assert render.render_params(rec, c, "sub")["sc_mosaic"] == {"all": False, "pick": {key: True}}
    assert "打码" in render.params_text({"params": render.render_params(rec, c, "sub")})

    info = client.put(f"{base}/sc_mosaic", json={"key": key, "on": False}).json()  # 和整条一样（不打）：不单独记
    assert info["items"][0]["mosaic"] is False and "sc_mosaic_pick" not in store.get(rec, "c01")

    info = client.put(f"{base}/sc_mosaic", json={"on": True}).json()  # 整条全打
    assert info["mosaic_all"] is True and info["items"][0]["mosaic"] is True
    info = client.put(f"{base}/sc_mosaic", json={"key": key, "on": False}).json()  # 全打里单独不打这一张
    assert info["items"][0]["mosaic"] is False and store.get(rec, "c01")["sc_mosaic_pick"] == {key: False}
    info = client.put(f"{base}/sc_mosaic", json={"on": None}).json()  # 恢复默认：单独设的也清掉
    c = store.get(rec, "c01")
    assert info["items"][0]["mosaic"] is False and "sc_mosaic" not in c and "sc_mosaic_pick" not in c
    assert render.cards_digest(rec, c) == d0
    assert client.put(f"{base}/sc_mosaic", json={"on": True}).status_code == 200
    assert client.put("/api/recs/x/cands/c01/sc_mosaic", json={"on": True}).status_code == 404


def test_overlays_use_mosaic(tmp_path, monkeypatch):
    """成片的卡片（画面上方、弹幕版排在弹幕区下面）都按这条候选的打码设置画。"""
    cfg, rec = _setup(tmp_path)
    key = _cand(rec)
    store.update(rec, "c01", lambda c: c.update(sc_mosaic=True))
    c = store.get(rec, "c01")
    out = sc.overlays(rec, c, rec.work, "x", (1920, 1080), log=lambda s: None)
    assert out and (rec.work / out[0]["file"]).exists()
    region = danmaku_render.panel(1920, 1080, danmaku_render.settings(rec.cfg))
    side = sc.overlays(rec, c, rec.work, "y", (1920, 1080), log=lambda s: None, region=region, max_lines=3)
    assert side and (rec.work / side[0]["file"]).exists()


def test_review_keys_keep_mosaic():
    assert {"sc_mosaic", "sc_mosaic_pick"} <= set(REVIEW_KEYS) and {"sc_mosaic", "sc_mosaic_pick"} <= set(HUMAN_WORK)
    assert "sc_sent" in REVIEW_KEYS and "sc_sent" in HUMAN_WORK  # 「这段时间发出的」全贴
