"""审核界面里人工标说话人：单句标、按编号整批标、恢复自动；渲染按成员配色；字幕草稿带上人工标注；"""

from test_cut import R2, _cfg, _rec

from asoul_cut import render, store
from asoul_cut import subdraft as sd
from asoul_cut.transcript import apply_edits, load_edited

SEGS = [{"s": 1.0, "e": 2.0, "t": "第一句", "spk": "0:1"},
        {"s": 3.0, "e": 4.0, "t": "第二句", "spk": "0:2", "member": "贝拉"},  # 声纹认的
        {"s": 5.0, "e": 6.0, "t": "第三句", "spk": "0:1"},
        {"s": 7.0, "e": 8.0, "t": "第四句", "spk": "600:1"}]  # 另一块的 1 号，不是同一个人


def test_speaker_labels(tmp_path):
    rec = _rec(tmp_path, _cfg(tmp_path), segs=SEGS)
    store.set_speaker(rec, "0:1", "嘉然")
    got = load_edited(rec)
    assert [(s.get("member"), s.get("member_src")) for s in got] == [
        ("嘉然", "编号"), ("贝拉", None), ("嘉然", "编号"), (None, None)]
    # 单句标的优先；只标说话人不算改字
    e = store.set_edit(rec, 5.0, "第三句", member="乃琳")
    assert e["member"] == "乃琳" and e["text"] == "第三句"
    got = load_edited(rec)
    assert (got[2]["member"], got[2]["member_src"]) == ("乃琳", "句") and "edited" not in got[2]
    # 改字不会冲掉单句标的说话人；「不标」= 没有成员、用片段样式
    store.set_edit(rec, 5.0, "第三句", text="改过的第三句")
    store.set_edit(rec, 3.0, "第二句", member="")
    got = load_edited(rec)
    assert (got[2]["t"], got[2]["member"], got[2]["edited"]) == ("改过的第三句", "乃琳", True)
    assert "member" not in got[1] and got[1]["member_src"] == "句"
    # 恢复自动：单句的去掉后回到整批标的；字改回原文、又没单独标的，整条修改去掉
    store.set_edit(rec, 5.0, "第三句", member="auto")
    store.set_edit(rec, 5.0, "第三句", text="第三句")
    store.set_edit(rec, 3.0, "第二句", member="auto")
    store.set_speaker(rec, "0:1", "auto")
    assert load_edited(rec) == SEGS
    assert apply_edits(SEGS, [], {}) == SEGS


def test_member_colors_and_draft(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    store.set_speaker(rec, "0:1", "乃琳")
    c = {"id": "c01", "start": 0.5, "end": 8.5}
    segs, _ = render.clip_segments(rec, c, log=lambda m: None)
    assert [s.get("member") for s in segs] == ["乃琳", "贝拉", "乃琳", None]
    ass = tmp_path / "a.ass"
    from asoul_cut.transcript import write_ass
    write_ass(segs, ass, 1920, 1080, "Microsoft YaHei", t0=0, t1=8, color="#292929", member_colors=cfg["subtitle"]["colors"])
    text = ass.read_text(encoding="utf-8-sig")
    assert ",乃琳,," in text and ",贝拉,," in text and ",Default,," in text
    # 草稿是重新识别的，编号对不上：按时间重叠带上人工标的；没人工标的保持原样
    lines = [{"s": 0.6, "e": 1.9, "t": "第一句", "member": None}, {"s": 3.1, "e": 3.9, "t": "第二句", "member": "贝拉"},
             {"s": 7.1, "e": 7.9, "t": "第四句", "member": None}]
    assert sd.apply_manual(lines, load_edited(rec)) == 1
    assert [x["member"] for x in lines] == ["乃琳", "贝拉", None]


# 本场成员：嘉然单播里一句被逐句修正认成贝拉；0:2 嘉然、乃琳差得不够标了待定；0:3 是耳语，谁都不够像
LSEGS = [{"s": 1.0, "e": 2.0, "t": "一", "spk": "0:1", "member": "嘉然"},
         {"s": 3.0, "e": 4.0, "t": "二", "spk": "0:1", "member": "贝拉", "member_by": "句"},
         {"s": 5.0, "e": 6.0, "t": "三", "spk": "0:2", "member": "待定"},
         {"s": 7.0, "e": 8.0, "t": "四", "spk": "0:3", "member": "待定"},
         {"s": 9.0, "e": 9.5, "t": "五", "spk": "600:1", "member": "贝拉"}]  # 老转写：没存这个编号的相似度
INFO = {"0:1": {"member": "嘉然", "scores": [["嘉然", 0.8], ["贝拉", 0.53], ["乃琳", 0.36]]},
        "0:2": {"member": "待定", "scores": [["嘉然", 0.8], ["乃琳", 0.78], ["贝拉", 0.5]]},
        "0:3": {"member": "待定", "scores": [["嘉然", 0.5], ["乃琳", 0.3], ["贝拉", 0.28]]}}


def _lineup_rec(tmp_path):
    from asoul_cut.session import save_json

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    save_json(rec.p("transcript.json"), {"segments": LSEGS, "speakers": INFO})
    return cfg, rec


def test_lineup_picks_only_listed(tmp_path):
    from asoul_cut.voiceprint import apply_lineup

    cfg, rec = _lineup_rec(tmp_path)
    who = lambda lineup: [s.get("member") for s in apply_lineup(LSEGS, INFO, lineup, cfg)]  # noqa: E731
    assert who([]) == ["嘉然", "贝拉", "待定", "待定", "贝拉"]  # 没标本场成员：原样
    # 单播只标嘉然：认成贝拉的退回编号的结果；0:2 没了乃琳比，够得上；耳语仍不够像，待定；老转写不在名单里的待定
    assert who(["嘉然"]) == ["嘉然", "嘉然", "嘉然", "待定", "待定"]
    assert who(["嘉然", "贝拉"]) == ["嘉然", "贝拉", "嘉然", "待定", "贝拉"]  # 逐句修正认成本场成员的保留
    # 只在名单里挑：0:2 和乃琳也有 0.78，认成乃琳；别的都不够像，待定，不硬认
    assert who(["乃琳"]) == ["待定", "待定", "乃琳", "待定", "待定"]
    assert "member_by" not in apply_lineup(LSEGS, INFO, ["嘉然"], cfg)[1]

    # 存在 transcript_edits.json：改字、标说话人不会冲掉本场成员；人工标的照样优先
    assert store.set_lineup(rec, ["嘉然", " ", "嘉然"]) == ["嘉然"]
    store.set_edit(rec, 1.0, "一", text="一一")
    store.set_speaker(rec, "0:3", "嘉然")
    from asoul_cut.voiceprint import lineup_of
    assert lineup_of(rec) == ["嘉然"]
    got = load_edited(rec)
    assert [(s["t"], s.get("member"), s.get("member_src")) for s in got] == [
        ("一一", "嘉然", None), ("二", "嘉然", None), ("三", "嘉然", None), ("四", "嘉然", "编号"), ("五", "待定", None)]
    assert store.set_lineup(rec, []) == [] and lineup_of(rec) == []
    assert load_edited(rec)[1]["member"] == "贝拉"


def test_lineup_api(tmp_path):
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg, rec = _lineup_rec(tmp_path)
    store.save(rec, {"candidates": [{"id": "c01", "start": 0.5, "end": 9.5, "title": "t"}]})
    client = TestClient(create_app(cfg))
    assert client.get(f"/api/streams/{R2}").json()["lineup"] == []
    assert client.put(f"/api/streams/{R2}/lineup", json={"members": ["嘉然"]}).json()["lineup"] == ["嘉然"]
    assert client.get(f"/api/streams/{R2}").json()["lineup"] == ["嘉然"]
    got = client.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 10}).json()
    assert [s.get("member") for s in got] == ["嘉然", "嘉然", "嘉然", "待定", "待定"]
    assert client.put(f"/api/streams/{R2}/lineup", json={"members": ["路人"]}).status_code == 400


def test_match_allowed():
    import numpy as np

    from asoul_cut import voiceprint as vp

    bank = {"嘉然": {"emb": [1.0, 0.0]}, "贝拉": {"emb": [0.0, 1.0]}}
    emb = vp.unit(np.array([0.8, 0.9]))  # 嘉然 0.66、贝拉 0.75
    assert vp.match(emb, bank, 0.6, 0.05)[0] == "贝拉"
    who, best, scores = vp.match(emb, bank, 0.6, 0.05, allowed={"嘉然"})
    assert who == "嘉然" and scores[0][0] == "贝拉"  # 存下的相似度还是全库的，以后改本场成员不用重算


def test_default_and_own_speakers(tmp_path):
    """默认只有三位能标；config.toml 的 [subtitle.colors] 加一行就多一位。没配颜色的直播间字幕用「通用」。"""
    from asoul_cut import config
    from asoul_cut.session import Recording, save_json

    assert [k for k in config.DEFAULTS["subtitle"]["colors"] if k != "通用"] == ["嘉然", "贝拉", "乃琳"]
    p = tmp_path / "config.toml"
    p.write_text('[subtitle.colors]\n"小明" = "#22AAFF"\n', encoding="utf-8")
    assert "小明" in config.load_config(p)["subtitle"]["colors"]
    rec = _rec(tmp_path, _cfg(tmp_path))
    meta = rec.meta
    meta["record_info"]["name"] = "别的主播"
    save_json(rec.p("meta.json"), meta)
    assert render.default_sub_style(Recording(src=rec.src, work=rec.work, cfg=rec.cfg)) == "通用"


def test_enroll_from_marked_clips(tmp_path, monkeypatch):
    """用审核页面里人工标过说话人的句子注册声纹：声纹自己认的、太短的、没标的不算；新加的说话人也能注册。"""
    import copy

    import numpy as np
    import pytest

    from asoul_cut import store, voiceprint
    from asoul_cut.asr import qwen3
    from asoul_cut.config import DEFAULTS
    from asoul_cut.session import Recording, load_json, save_json

    cfg = copy.deepcopy(DEFAULTS)
    cfg["subtitle"]["colors"]["小明"] = "#22AAFF"
    cfg["voiceprint"]["file"] = str(tmp_path / "bank.json")
    rec = Recording(src=tmp_path / "a.flv", work=tmp_path / "w", cfg=cfg)
    segs = [{"s": 10.0 * i, "e": 10.0 * i + d, "t": f"第{i}句", "spk": "0:1", **m}
            for i, (d, m) in enumerate([(4, {}), (4, {}), (0.4, {}), (4, {"member": "嘉然"}), (4, {})])]
    save_json(rec.p("transcript.json"), {"segments": segs})
    save_json(rec.p("candidates.json"), {"candidates": [{"id": "c01", "start": 0.0, "end": 25.0, "status": "approved"}]})
    monkeypatch.setattr(qwen3, "load_wav", lambda p: np.zeros(16000 * 60, np.float32))
    monkeypatch.setattr(voiceprint, "Embedder", lambda cfg: lambda x: np.eye(256)[0])
    with pytest.raises(ValueError, match="没有人工标过"):
        voiceprint.enroll_from_clips(cfg, rec, "c01", tmp_path / "a.wav", log=lambda s: None)
    for i in (0, 1, 2, 4):
        store.set_edit(rec, 10.0 * i, f"第{i}句", member="小明")
    got = voiceprint.enroll_from_clips(cfg, rec, "c01", tmp_path / "a.wav", log=lambda s: None)
    assert got == {"小明": (2, 8)} and list(load_json(tmp_path / "bank.json")) == ["小明"]  # 0.4 秒的太短、第 4 句不在 c01 里
