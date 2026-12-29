"""字幕位置：字幕往上抬画面高的百分之几（画面底下有翻译、游戏字幕时不挡着）。
全局 [subtitle] lift（设置页第 5 步），每条候选单独调的 sub_lift（null = 跟全局）；成片 ASS、字幕草稿、出片记录、「出完又改过」都按它。
默认 0 = 贴着底边。不跑 ffmpeg，只看写出来的 ASS 和接口。"""

import re

import pytest
from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import render, store
from asoul_cut import setup as setupmod
from asoul_cut.review.server import create_app
from asoul_cut.subdraft import _look, draft_text
from asoul_cut.transcript import OTHER, clean_lift, other_style, sub_lift, write_ass

SEGS = [{"s": 1.0, "e": 2.0, "t": "乃琳说的", "member": "乃琳"}, {"s": 3.0, "e": 4.0, "t": "游戏里的", "member": "待定"}]
COLORS = {"通用": "#292929", "乃琳": "#576690"}


def _margins(text):
    """{样式名: (对齐, 底边距)}"""
    out = {}
    for line in re.findall(r"^Style: (.+)$", text, re.M):
        f = line.split(",")
        out[f[0]] = (int(f[18]), int(f[21]))
    return out


def _ass(tmp_path, w, h, **kw):
    f = tmp_path / "a.ass"
    write_ass(SEGS, f, w, h, "Microsoft YaHei", color="#576690", member_colors=COLORS, other=other_style(_cfg(tmp_path)), **kw)
    return f.read_text(encoding="utf-8-sig")


def test_write_ass_lift(tmp_path):
    base = _ass(tmp_path, 1920, 1080)
    assert _ass(tmp_path, 1920, 1080, lift=0) == base  # 不抬 = 和没给一样
    assert _margins(base)["Default"] == (2, 20)
    # 横屏抬 15%：底边距 20 + 1080 × 15% = 182，对齐方式不变，「其他」小一号的也一起抬
    m = _margins(_ass(tmp_path, 1920, 1080, lift=15))
    assert m["Default"] == m["乃琳"] == m[OTHER] == (2, 182)
    # 竖屏：底边距是画面高的 12%（230），再加 1920 × 10% = 192
    assert _margins(_ass(tmp_path, 1080, 1920))["Default"] == (2, 230)
    assert _margins(_ass(tmp_path, 1080, 1920, lift=10))["Default"] == (2, 422)


def test_lift_choice(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg["subtitle"]["lift"] == 0 and sub_lift(cfg) == 0 and sub_lift(cfg, {}) == 0
    cfg["subtitle"]["lift"] = 12
    assert sub_lift(cfg) == 12 and sub_lift(cfg, {"sub_lift": None}) == 12
    # 这一条单独调的优先，单独调成 0（贴底）也算
    assert sub_lift(cfg, {"sub_lift": 30}) == 30 and sub_lift(cfg, {"sub_lift": 0}) == 0
    # 写错了的：这一条的不认就跟全局，全局也不认就贴底；超出范围的夹到 0～75
    assert sub_lift(cfg, {"sub_lift": "高"}) == 12
    cfg["subtitle"]["lift"] = "x"
    assert sub_lift(cfg) == 0
    assert clean_lift(100) == 75 and clean_lift(-3) == 0 and clean_lift("20.4") == 20
    for bad in ("高", None, True):
        with pytest.raises(ValueError):
            clean_lift(bad)


def test_draft_lift(tmp_path):
    cfg = _cfg(tmp_path)
    d0 = draft_text(SEGS, COLORS)
    assert _margins(d0)["乃琳"] == (2, 20)
    assert draft_text(SEGS, COLORS, lift=0) == d0
    m = _margins(draft_text(SEGS, COLORS, lift=15))
    assert m["乃琳"] == m[OTHER] == m["待定"] == (2, 182)
    sf = {"key": "", "ass": "Microsoft YaHei", "bold": True}
    assert "lift" not in _look(cfg, sf, {}) and _look(cfg, sf, {"sub_lift": 15})["lift"] == 15  # 没抬的不写


def test_params_digest_and_api(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=[{"s": 101.0, "e": 103.0, "t": "你好"}],
               cands=[{"id": "c01", "start": 100, "end": 130, "status": "pending", "title": "t"}])
    c = store.get(rec, "c01")
    d0, p0 = render.subs_digest(rec, c), render.render_params(rec, c, "sub")
    assert "sub_lift" not in p0  # 贴底的不记：以前出的片设置不变

    client = TestClient(create_app(cfg))
    url = f"/api/recs/{R2}/cands/c01"
    r = client.patch(url, json={"sub_lift": 20})
    assert r.status_code == 200 and r.json()["sub_lift"] == 20
    c = store.get(rec, "c01")
    assert c["sub_lift"] == 20 and sub_lift(cfg, c) == 20
    p = render.render_params(rec, c, "sub")
    assert p["sub_lift"] == 20 and p != p0  # 设置变了：再出片不会直接用上一次的
    assert "字幕抬高 20%" in render.params_text({"params": p})
    assert "sub_lift" not in render.render_params(rec, c, "nosub")  # 无字幕版没有字幕，抬不抬都一样
    assert render.subs_digest(rec, c) != d0  # 以前出的字幕版算「出完又改过」
    # 超出范围的夹住，不是数字的报错
    assert client.patch(url, json={"sub_lift": 200}).json()["sub_lift"] == 75
    assert client.patch(url, json={"sub_lift": "高"}).status_code == 422
    # 改别的不动它；null = 跟全局（去掉这一条单独调的），指纹回到原来的
    assert client.patch(url, json={"note": "x"}).json()["sub_lift"] == 75
    r = client.patch(url, json={"sub_lift": None})
    assert r.status_code == 200 and "sub_lift" not in r.json()
    c = store.get(rec, "c01")
    assert "sub_lift" not in c and render.subs_digest(rec, c) == d0
    # 审核页面拿到全局值
    assert client.get(f"/api/streams/{R2}").json()["sub_lift"] == 0


def test_setup_save(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conf = tmp_path / "config.toml"
    conf.write_text("", encoding="utf-8")
    monkeypatch.setattr(setupmod, "config_path", lambda c: conf)

    def reload(c):
        m = re.search(r"^lift = (\d+)", conf.read_text(encoding="utf-8"), re.M)
        if m:
            c["subtitle"]["lift"] = int(m[1])

    monkeypatch.setattr(setupmod, "reload", reload)
    st = setupmod.sub_timing_status(cfg)
    assert st["lift"] == 0 and st["lifts"] == [0, 75]
    msg = setupmod.save_sub_look(cfg, lift=18)
    assert "往上抬 18%" in msg and sub_lift(cfg) == 18 and "lift = 18" in conf.read_text(encoding="utf-8")
    assert "贴着底边" in setupmod.save_sub_look(cfg, lift=0) and sub_lift(cfg) == 0
    for bad in (80, -1, "高"):
        with pytest.raises(RuntimeError):
            setupmod.save_sub_look(cfg, lift=bad)
    # 跟全局的候选跟着全局变，单独调过的不变
    cfg["subtitle"]["lift"] = 10
    assert sub_lift(cfg, {}) == 10 and sub_lift(cfg, {"sub_lift": 0}) == 0
