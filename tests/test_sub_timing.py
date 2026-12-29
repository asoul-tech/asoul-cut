"""烧录字幕的时间：每句说完多停一会儿（hold）、长句拆屏按逐字时间换屏（split_for_display）。"""

import copy

import pytest

from asoul_cut import cut, setup as setupmod
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, save_json
from asoul_cut.transcript import char_times, hold, hold_args, screen_lines, split_for_display, write_ass


def _line(s, e, **kw):
    return {"s": s, "e": e, **kw}


def test_hold_rules():
    # 后面空着：多停 0.8 秒
    assert hold([_line(0, 1), _line(3, 4)], 0.8, 0.3)[0]["e"] == pytest.approx(1.8)
    # 下一句 0.5 秒后就开始：直接接到下一句开头（无缝，不重叠）
    assert hold([_line(0, 1), _line(1.5, 3)], 0.8, 0.3)[0]["e"] == pytest.approx(1.5)
    # 多停以后离下一句只剩 0.2 秒（< chain_gap）：也接上，不闪一下空白
    assert hold([_line(0, 1), _line(2.0, 3)], 0.8, 0.3)[0]["e"] == pytest.approx(2.0)
    # 剩 0.4 秒：不接
    assert hold([_line(0, 1), _line(2.2, 3)], 0.8, 0.3)[0]["e"] == pytest.approx(1.8)
    # 本来就和下一句重叠（抢话）：不动，也不缩短
    assert hold([_line(0, 2), _line(1.5, 3)], 0.8, 0.3)[0]["e"] == 2
    # 不越过这一段的结尾（多段拼接 / 片尾），离结尾近也不去接下一段的
    out = hold([_line(0, 1, hi=1.3), _line(1.4, 2)], 0.8, 0.3)
    assert out[0]["e"] == pytest.approx(1.3)
    # 最后一句只到 hi
    assert hold([_line(5, 6, hi=6.5)], 0.8, 0.3)[0]["e"] == pytest.approx(6.5)
    # 0 = 原样（只排序）
    assert [x["e"] for x in hold([_line(3, 4), _line(0, 1)], 0, 0.3)] == [1, 4]
    # 不改传进来的
    src = [_line(0, 1)]
    hold(src, 0.8, 0.3)
    assert src[0]["e"] == 1


def test_hold_args_defaults_and_clamp():
    cfg = copy.deepcopy(DEFAULTS)
    assert hold_args(cfg) == (0.8, 0.3)
    cfg["subtitle"]["lead_out"] = 5
    cfg["subtitle"]["chain_gap"] = -1
    assert hold_args(cfg) == (2.0, 0.0)
    del cfg["subtitle"]["lead_out"]
    assert hold_args(cfg)[0] == 0.8


def _seg():
    """26 个字一句（横屏一屏 18 个字放不下）：前一半 1 秒念完，后一半慢慢说了 5 秒。"""
    a, b = "我们今天先来唱一首歌，", "然后再陪大家聊一会儿天好不好呀"
    w = [[10 + k * 0.1, 10 + k * 0.1 + 0.1, ch] for k, ch in enumerate(a[:-1])]
    w[-1][2] += "，"
    w += [[12 + k * 0.33, 12 + k * 0.33 + 0.3, ch] for k, ch in enumerate(b)]
    return {"s": 10, "e": w[-1][1], "t": a + b, "w": w}


def test_split_uses_word_times():
    seg = _seg()
    parts = split_for_display(seg, 18)
    assert [p["t"] for p in parts] == ["我们今天先来唱一首歌，", "然后再陪大家聊一会儿天好不好呀"]
    # 第二屏从「然」开始念的时候换上（12 秒），不是按字数比例（10 + 总长 × 11/26 ≈ 12.2）
    assert parts[1]["s"] == pytest.approx(12)
    assert parts[0]["s"] == 10 and parts[0]["e"] == parts[1]["s"] and parts[1]["e"] == seg["e"]


def test_split_edited_text_aligns_to_words():
    seg = _seg()
    seg.update(t="我们今天先来唱一首歌曲，然后再陪大家聊一会儿天好不好", edited=True, orig=seg["t"])  # 插了一个字、删了尾巴
    times = char_times(seg)
    assert len(times) == len(seg["t"])
    parts = split_for_display(seg, 18)
    assert parts[1]["t"].startswith("然后") and parts[1]["s"] == pytest.approx(12)


def test_split_without_words_is_proportional():
    seg = {"s": 0, "e": 26, "t": "我们今天先来唱一首歌，然后再陪大家聊一会儿天好不好呀", "added": True}
    parts = split_for_display(seg, 18)
    assert parts[1]["s"] == pytest.approx(11)  # 按字数：11 / 26
    assert char_times(seg) is None


def test_screen_lines_and_ass(tmp_path):
    segs = [{"s": 0, "e": 1, "t": "第一句。"}, {"s": 1.4, "e": 2.5, "t": "接得很紧的第二句"}, {"s": 6, "e": 7, "t": "最后。", "hi": 7.5}]
    lines = screen_lines(segs, 18, t1=10, lead_out=0.8, chain_gap=0.3)
    assert [(x["s"], round(x["e"], 2), x["text"]) for x in lines] == [(0, 1.4, "第一句"), (1.4, 3.3, "接得很紧的第二句"), (6, 7.5, "最后")]
    write_ass(segs, tmp_path / "a.ass", 1920, 1080, "微软雅黑", t1=10, lead_out=0.8)
    ev = [x for x in (tmp_path / "a.ass").read_text(encoding="utf-8-sig").splitlines() if x.startswith("Dialogue")]
    assert ev[0].startswith("Dialogue: 0,0:00:00.00,0:00:01.40,") and ev[1].split(",")[2] == "0:00:03.30"
    # 不传 lead_out（老调用）：说完就消失
    write_ass(segs, tmp_path / "b.ass", 1920, 1080, "微软雅黑", t1=10)
    ev = [x for x in (tmp_path / "b.ass").read_text(encoding="utf-8-sig").splitlines() if x.startswith("Dialogue")]
    assert ev[0].split(",")[2] == "0:00:01.00"


def test_cut_segments_shift_word_times(tmp_path):
    """多段拼接：句子换到成片时间轴时逐字时间也跟着换（拆屏要用）。"""
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    rid = "22637261-20261004-203326"
    w = tmp_path / "work" / rid
    w.mkdir(parents=True)
    save_json(w / "meta.json", {"duration": 600, "width": 1920, "height": 1080, "fps": 60.0, "acodec": "aac",
                                "source": str(tmp_path / f"{rid}.flv"), "record_info": {"roomid": "22637261"}})
    seg = _seg()
    seg.update(s=110, e=seg["e"] + 100, w=[[a + 100, b + 100, t] for a, b, t in seg["w"]])
    save_json(w / "transcript.json", {"segments": [seg]})
    rec = Recording(src=tmp_path / f"{rid}.flv", work=w, cfg=cfg)
    pieces, _, _ = cut.layout(rec, {"start": 105, "end": 130})
    out = cut.segments(pieces, "")
    assert out[0]["s"] == pytest.approx(5) and out[0]["w"][0][0] == pytest.approx(5)
    assert split_for_display(out[0], 18)[1]["s"] == pytest.approx(7)


def test_save_sub_timing(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    p = tmp_path / "config.toml"
    p.write_text("[subtitle]\nlyrics = true  # 认歌\n", encoding="utf-8")
    cfg["_config_path"] = str(p)
    assert "多停 0.6 秒" in setupmod.save_sub_timing(cfg, 0.6)
    assert cfg["subtitle"]["lead_out"] == 0.6 and "lead_out = 0.6" in p.read_text(encoding="utf-8")
    assert "# 认歌" in p.read_text(encoding="utf-8")  # 别的注释留着
    assert setupmod.sub_timing_status(cfg)["lead_out"] == 0.6
    assert "说完就消失" in setupmod.save_sub_timing(cfg, 0)
    for bad in (-1, 3, "x"):
        with pytest.raises(RuntimeError):
            setupmod.save_sub_timing(cfg, bad)

