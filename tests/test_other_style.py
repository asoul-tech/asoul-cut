"""「其他」字幕：不是成员说的（游戏 NPC、影视、放的歌……）。声纹认不准的「待定」、人工标成其他的（member ""）
用小一号、中性色的「其他」样式，不再沿用片段的字幕样式（单播 = 主播色）；没开声纹、没认过人的句子照旧用片段样式。"""

import re

from test_cut import _cfg, _rec

from asoul_cut import render, store
from asoul_cut import subdraft as sd
from asoul_cut.transcript import OTHER, load_edited, other_style, sub_member, write_ass

COLORS = {"通用": "#292929", "乃琳": "#576690", "嘉然": "#E799B0"}
SEGS = [{"s": 1.0, "e": 2.0, "t": "乃琳说的", "spk": "0:1", "member": "乃琳"},
        {"s": 3.0, "e": 4.0, "t": "碧桃桃我们多年前曾有过一面之缘", "spk": "0:3", "member": "待定"},  # 游戏 NPC
        {"s": 5.0, "e": 6.0, "t": "认不准的主播", "spk": "0:2", "member": "待定"},
        {"s": 7.0, "e": 8.0, "t": "没认过人的", "spk": "600:1"}]  # 没开声纹 / 没认过


def _events(path):
    text = path.read_text(encoding="utf-8-sig")
    styles = {m[0]: m[1] for m in re.findall(r"^Style: ([^,]+),[^,]+,(\d+),", text, re.M)}
    return styles, [(ln.split(",")[3], ln.split(",", 9)[9]) for ln in text.splitlines() if ln.startswith("Dialogue:")]


def test_sub_member():
    members = {"乃琳", "嘉然"}
    assert sub_member({"member": "乃琳"}, members) == "乃琳"
    assert sub_member({"member": "待定"}, members) == OTHER
    assert sub_member({"member_src": "句"}, members) == OTHER  # 人工标成其他（member ""）
    assert sub_member({"member": "乃琳", "member_src": "编号"}, members) == "乃琳"
    assert sub_member({}, members) is None  # 没认过人：片段样式
    assert sub_member({"member": "小明"}, members) is None  # 不在字幕样式里的名字：照旧片段样式


def test_burn_other_style(tmp_path):
    cfg = _cfg(tmp_path)
    assert other_style(cfg) == {"color": "#606060", "scale": 0.85}
    f = tmp_path / "a.ass"
    write_ass(SEGS, f, 1920, 1080, "微软雅黑", color="#576690", member_colors=COLORS, other=other_style(cfg))
    styles, ev = _events(f)
    assert styles["Default"] == "90" and styles["乃琳"] == "90" and styles[OTHER] == "76"  # 小一号
    assert "&H00606060" in f.read_text(encoding="utf-8-sig")
    assert [s for s, _ in ev] == ["乃琳", OTHER, OTHER, "Default"]
    # 竖屏同样按比例缩
    write_ass(SEGS, f, 720, 1280, "微软雅黑", color="#576690", member_colors=COLORS, other=other_style(cfg))
    styles, _ = _events(f)
    assert int(styles[OTHER]) == round(int(styles["乃琳"]) * 0.85)
    # 不按成员上色（by_member 关了）：都是片段样式，也不写「其他」
    write_ass(SEGS, f, 1920, 1080, "微软雅黑", color="#576690", member_colors=None, other=other_style(cfg))
    styles, ev = _events(f)
    assert OTHER not in styles and {s for s, _ in ev} == {"Default"}
    # 不传 other（老调用）：和原来一样，待定用 Default
    write_ass(SEGS, f, 1920, 1080, "微软雅黑", member_colors=COLORS)
    styles, ev = _events(f)
    assert OTHER not in styles and [s for s, _ in ev] == ["乃琳", "Default", "Default", "Default"]


def test_other_config(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["subtitle"].update(other_color="#808080", other_scale=3)
    assert other_style(cfg) == {"color": "#808080", "scale": 1.0}  # 不会比成员还大


def test_manual_other_in_render_and_draft(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    # 认不准的主播标回乃琳；没认过人的那句标成「其他」
    store.set_speaker(rec, "0:2", "乃琳")
    c = {"id": "c01", "start": 0.5, "end": 8.5}
    before = render.subs_digest(rec, c)
    store.set_labels(rec, [{"s": 7.0, "orig": "没认过人的"}], "")
    assert render.subs_digest(rec, c) != before  # 标成其他以后字幕样式变了，出过的片要提示
    segs, _ = render.clip_segments(rec, c, log=lambda m: None)
    f = tmp_path / "a.ass"
    write_ass(segs, f, 1920, 1080, "微软雅黑", t0=0, t1=8, color="#576690", member_colors=cfg["subtitle"]["colors"],
              other=other_style(cfg))
    _, ev = _events(f)
    assert [s for s, _ in ev] == ["乃琳", OTHER, "乃琳", OTHER]
    # 字幕草稿：人工标成其他的写「其他」样式（和成片一样小一号、在底部），认不准的还是红色「待定」留给人看
    lines = [{"s": 0.6, "e": 1.9, "t": "乃琳说的", "member": "乃琳", "label": "0:1"},
             {"s": 3.1, "e": 3.9, "t": "一面之缘", "member": "待定", "label": "0:3"},
             {"s": 7.1, "e": 7.9, "t": "没认过人的", "member": None, "label": "0:4"}]
    assert sd.apply_manual(lines, load_edited(rec)) == 1  # 只有最后一行压着人工标过的句子
    assert [x["member"] for x in lines] == ["乃琳", "待定", OTHER]
    d = tmp_path / "d.ass"
    sd.write_draft_ass(lines, d, cfg["subtitle"]["colors"], default="乃琳", other=other_style(cfg))
    text = d.read_text(encoding="utf-8-sig")
    assert ",待定,0:3," in text and f",{OTHER},0:4," in text
    style = next(ln for ln in text.splitlines() if ln.startswith(f"Style: {OTHER},")).split(",")
    assert style[2] == "76" and style[18] == "2"  # 小一号、放底部（和成片一样）
