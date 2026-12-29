"""简介自动写哪几样（[title] desc_parts）：默认「直播时间和标题」+「本场成员的主页」（@昵称 主页链接，一行一个），
AI 的介绍要勾了才放；全不勾简介空着，要人自己写。LLM 一律假的，不联网。"""

import json

from fastapi.testclient import TestClient
from test_title import RID, FakeLLM, _cfg, _llms, _out, _rec

from asoul_cut import pipeline, speakers, store, title
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json

JR = "@嘉然今天吃什么 https://space.bilibili.com/672328094"
NL = "@乃琳Queen https://space.bilibili.com/672342685"
BL = "@贝拉kira https://space.bilibili.com/672353429"


def test_default_live_and_host(tmp_path):
    """默认：直播那行 + 直播间主播的主页；不放 AI 的介绍、不写标题出处。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    assert title.desc_parts(cfg) == ["live", "members"]
    desc = title.compose_desc(rec, {"basis": "概括"}, "AI 写的介绍")
    assert desc.splitlines() == ["直播：2026-10-04 嘉然今天吃什么直播间《测试直播》 https://live.bilibili.com/22637261", JR]
    assert title.manual_desc(rec, "AI 写的介绍") == desc


def test_lineup_members(tmp_path):
    """标了本场成员：一人一行，直播间主播排第一，没有 B 站号的（外面来的嘉宾、自己加的说话人）不列。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    store.set_lineup(rec, ["贝拉", "塔菲", "嘉然", "乃琳"])
    assert title.desc_members(rec) == ["嘉然", "贝拉", "乃琳"]
    assert title.compose_desc(rec, {}, "").splitlines()[1:] == [JR, BL, NL]
    store.set_lineup(rec, ["乃琳"])  # 只标了别人（主播不在）：就列标的
    assert title.member_lines(rec) == [NL]
    # 不是成员的直播间、也没标：不列
    meta = json.loads(rec.p("meta.json").read_text(encoding="utf-8"))
    meta["record_info"]["name"] = "别人的直播间"
    rec.p("meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    store.set_lineup(rec, [])
    assert title.member_lines(rec) == []


def test_uid_table():
    """每个有昵称的成员都有 B 站号；昵称就是直播间名（SHORT_NAMES 反过来）。"""
    assert set(speakers.UIDS) == set(speakers.NICKS)
    assert speakers.NICKS["嘉然"] == "嘉然今天吃什么" and speakers.UIDS["乃琳"] == 672342685


def test_parts_order_and_empty(tmp_path, monkeypatch):
    """勾了几样就写几样、按固定顺序（介绍 → 标题出处 → 直播 → 成员）；全不勾是空的，人写了几句就用人写的。"""
    cfg = _cfg(tmp_path)
    cfg["title"]["desc_parts"] = ["members", "intro", "live", "不认识的"]
    assert title.desc_parts(cfg) == ["intro", "live", "members"]
    cfg["title"]["desc_source"] = True
    rec = _rec(tmp_path, cfg)
    lines = title.compose_desc(rec, {"basis": "概括"}, "介绍").splitlines()
    assert lines[0] == "介绍" and lines[1] == "标题出处：对这段内容的概括" and lines[2].startswith("直播：") and lines[3] == JR

    cfg["title"].update(desc_source=False, desc_parts=[])
    assert title.compose_desc(rec, {"basis": "原话"}, "介绍") == ""
    _llms(monkeypatch, title=FakeLLM(_out([{"title": "【嘉然】聊典礼", "basis": "概括", "lines": []}])),
          check=FakeLLM({"results": []}))
    store.update(rec, "c01", lambda x: x.update(titles=title.generate(rec, store.get(rec, "c01"), log=lambda s: None)))
    c = store.get(rec, "c01")
    assert pipeline.clip_text(rec, c)["desc"] == ""
    rec.p("clips", "c01", "clip.mp4").write_bytes(b"x")
    pipeline.write_manifest(rec, c, log=lambda s: None)
    mf = rec.p("clips", "c01", pipeline.MANIFEST)
    assert load_json(mf)["desc"] == ""
    # 人写了几句：清单跟着改
    client = TestClient(create_app(cfg))
    assert client.patch(f"/api/recs/{RID}/cands/c01", json={"desc": "我写的简介"}).status_code == 200
    assert load_json(mf)["desc"] == "我写的简介"


def test_intro_off_no_retry_no_check(tmp_path, monkeypatch):
    """不放 AI 的介绍时：介绍里有违禁词不为它重问，歪曲检查也不查它；勾上时照旧。"""
    cfg = _cfg(tmp_path)
    cfg["title"]["check"] = True
    (tmp_path / "my_banned.txt").write_text("西瓜\n", encoding="utf-8")
    rec = _rec(tmp_path, cfg)
    gen = FakeLLM(_out([{"title": "【嘉然】聊典礼", "basis": "概括", "lines": []},
                        {"title": "【嘉然】真的会谢", "basis": "概括", "lines": []}], desc="嘉然聊西瓜典礼。"))
    chk = FakeLLM({"results": [{"id": "t1", "ok": True, "issue": ""}]})
    _llms(monkeypatch, title=gen, check=chk)
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert res["rounds"] == 1 and len(gen.prompts) == 1 and res["description"] == ""
    assert "简介：" not in chk.prompts[0]

    cfg["title"]["desc_parts"] = ["intro", "live"]
    gen = FakeLLM(_out([{"title": "【嘉然】聊典礼", "basis": "概括", "lines": []},
                        {"title": "【嘉然】真的会谢", "basis": "概括", "lines": []}], desc="嘉然聊西瓜典礼。"),
                  _out([], desc="嘉然聊典礼。"))
    _llms(monkeypatch, title=gen, check=chk)
    res = title.generate(rec, store.get(rec, "c01"), force=True, log=lambda s: None)
    assert len(gen.prompts) == 2 and res["description"] == "嘉然聊典礼。"
    assert res["items"][0]["desc"].startswith("嘉然聊典礼。\n直播：")


def test_existing_titles_keep_their_desc(tmp_path, monkeypatch):
    """改了设置只影响之后起的标题：起过的（AI 那几条、人起标题的那份 desc_manual）照起的时候拼好的，和页面简介框里一样。"""
    cfg = _cfg(tmp_path)
    cfg["title"]["desc_parts"] = []
    rec = _rec(tmp_path, cfg)
    _llms(monkeypatch, title=FakeLLM(_out([{"title": "【嘉然】聊典礼", "basis": "概括", "lines": []}])), check=FakeLLM({"results": []}))
    store.update(rec, "c01", lambda x: x.update(titles=title.generate(rec, store.get(rec, "c01"), log=lambda s: None)))
    cfg["title"]["desc_parts"] = ["intro", "live", "members"]
    c = store.get(rec, "c01")
    assert pipeline.clip_desc(rec, c, "【嘉然】聊典礼") == "" and pipeline.clip_desc(rec, c, "【嘉然】人起的") == ""
    del c["titles"]["desc_manual"]  # 很老的标题没存这份：照现在的设置拼
    assert pipeline.clip_desc(rec, c, "【嘉然】人起的").splitlines()[-1] == JR


def test_no_titles_gets_template(tmp_path):
    """还没起标题的（直播中切的、还没转写）：简介照设置拼（直播来源、成员主页不靠转写）。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    c = store.get(rec, "c01")
    assert pipeline.clip_text(rec, c)["desc"].splitlines()[-1] == JR


def test_setting_api(tmp_path):
    """设置页第 7 步：勾选存进 config.toml（只认 DESC_PARTS 的键），/api/setup 给现在勾的和每样的说明。"""
    cfg = _cfg(tmp_path)
    p = tmp_path / "config.toml"
    p.write_text(f"[paths]\nwork_dir = '{(tmp_path / 'work').as_posix()}'\n"
                 "[title]\ncount = 2  # 几条\n", encoding="utf-8")
    cfg["_config_path"] = str(p)
    client = TestClient(create_app(cfg))
    s = client.get("/api/setup").json()["desc_parts"]
    assert s["on"] == ["live", "members"] and [x["key"] for x in s["parts"]] == ["intro", "live", "members"]
    assert {"name": "嘉然", "line": JR} in s["members"]
    r = client.put("/api/setup/desc-parts", json={"parts": ["members", "intro"]})
    assert r.status_code == 200 and "已经起过标题的简介不变" in r.json()["message"]
    assert cfg["title"]["desc_parts"] == ["intro", "members"] and "count = 2  # 几条" in p.read_text(encoding="utf-8")
    r = client.put("/api/setup/desc-parts", json={"parts": []})
    assert r.status_code == 200 and "简介空着" in r.json()["message"] and title.desc_parts(cfg) == []
    assert client.put("/api/setup/desc-parts", json={"parts": ["别的"]}).status_code == 400
    assert title.desc_parts(cfg) == []
