"""标题、封面字的几种写法：概括 / 原话复述 / 关键原话 / 简短一次一起起，每条标着是哪种；
封面字的关键原话、原话复述由程序照搬原话；大字封面默认用哪种看 [cover] text_form。LLM 一律用假的，不联网。"""

import pytest
from test_quote_cover import SEGS, _quote_rec
from test_title import FakeLLM, _cfg, _llms, _rec

from asoul_cut import cover, store, title

KEYS = "那时候应该会走别的流派吧/说不定可能大概一年以后吧？？"
QUOTE24 = "到时如果打出很帅的操作的话/我肯定会录屏发上来/说不定可能大概一年以后吧？？"


def _forms_cfg(tmp_path, per=2):
    cfg = _cfg(tmp_path)
    cfg["title"].update(forms=list(title.FORMS_DEFAULT), per_form=per)
    return cfg


def _t(text, form, basis="概括", lines=(1,)):
    return {"title": text, "form": form, "basis": basis, "lines": list(lines)}


ALL8 = [_t("【乃琳】简短一", "简短"), _t("【乃琳】乃琳说一年后再发录屏，到时打出帅操作一定发上来，还会换流派", "概括"),
        _t("【乃琳】“我肯定会录屏发上来”乃琳：说不定大概一年以后吧", "原话复述", "原话", [3, 4]),
        _t("【乃琳】说不定可能大概一年以后吧？？", "关键原话", "原话", [4]),
        _t("【乃琳】二周目会换流派，打出帅操作就录屏发上来", "summary"), _t("【乃琳】简短二", "short"),
        _t("【乃琳】乃琳：那时候应该会走别的流派吧，到时打得帅就发", "复述", "原话", [1, 2]),
        _t("【乃琳】我肯定会录屏发上来", "关键原话", "原话", [3])]


def _res(titles, **kw):
    out = {"titles": titles, "cover_text": "一年后/再发视频", "cover_summary": "二周目换流派/打得帅就录屏/大概一年以后",
           "cover_keys": [4, "#1"], "cover_lines": [2, 4], "description": "乃琳聊二周目。", "tags": ["乃琳", "A-SOUL", "虚拟偶像"]}
    out.update(kw)
    return out


def test_forms_all_in_one_call(tmp_path, monkeypatch):
    cfg = _forms_cfg(tmp_path)
    rec = _rec(tmp_path, cfg, SEGS)
    gen = FakeLLM(_res(ALL8))
    chk = FakeLLM({"results": [{"id": "cover_s", "ok": False, "issue": "没说换流派"}, {"id": "cover", "ok": True, "issue": ""}]})
    _llms(monkeypatch, title=gen, check=chk)
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert len(gen.prompts) == 1  # 一次就起齐
    p = gen.prompts[0]
    assert "按写法分：概括 2 个、原话复述 2 个、关键原话 2 个、简短 2 个" in p and '"form": "写法"' in p
    assert "最要紧的事放在前 20 个字里" in p and "cover_summary：概括" in p and "cover_keys：关键原话" in p
    # 按 forms 的顺序排，第一种的第一条默认选上；写法的近义叫法（summary、复述）也认
    assert [it["form"] for it in res["items"]] == ["summary"] * 2 + ["retell"] * 2 + ["key"] * 2 + ["short"] * 2
    assert res["titles"][0].startswith("【乃琳】乃琳说一年后再发录屏") and res["titles"] == [it["title"] for it in res["items"]]
    # 封面字四种：模型写的概括 / 简短，程序照搬的关键原话（不挨着的两句）/ 原话复述（连续几行）
    cv = {x["form"]: x for x in res["covers"]}
    assert [x["form"] for x in res["covers"]] == ["summary", "key", "retell", "short"]
    assert cv["key"]["text"] == KEYS and cv["key"]["lines"] == [1, 4] and cv["key"]["who"] == "乃琳"
    assert [m["n"] for m in cv["key"]["marks"]] == [1, 4] and cv["key"]["marks"][0]["src"] is not None
    assert cv["retell"]["text"] == QUOTE24 == res["cover_quote"] and [m["n"] for m in cv["retell"]["marks"]] == [2, 3, 4]
    assert cv["short"]["text"] == res["cover_text"] == "一年后/再发视频"
    # 歪曲检查只查模型写的两种，结果挂在各自那条上
    ids = [x.split("]")[0][1:] for x in chk.prompts[0].split("要检查的内容")[1].splitlines() if x.startswith("[")]
    assert ids == [f"t{i}" for i in range(1, 9)] + ["cover", "cover_s"] and "[cover_s] 封面字：二周目换流派" in chk.prompts[0]
    assert cv["summary"]["check"]["ok"] is False and cv["short"]["check"]["ok"] is True and "check" not in cv["key"]

    # 默认的封面字：大字看 [cover] text_form（默认概括），摞原话用原话复述；人写过的不动
    c = store.get(rec, "c01")
    c["titles"] = res
    assert cover.default_form(rec, c) == "summary" and cover.text_of(rec, c) == cv["summary"]["text"]
    rec.cfg["cover"]["text_form"] = "short"
    assert cover.text_of(rec, c) == "一年后/再发视频"
    rec.cfg["cover"]["text_form"] = "不认识的"
    assert cover.text_of(rec, c) == cv["summary"]["text"]
    c["cover_layout"] = "quote"
    assert cover.default_form(rec, c) == "retell" and cover.text_of(rec, c) == QUOTE24
    c["cover_text"] = "自己写的"
    assert cover.text_of(rec, c) == "自己写的"
    # 点了关键原话（关键原话的那几句是谁说的就用谁的颜色）
    c["cover_text"] = KEYS
    assert cover.look_of(rec, c)["who"] == "乃琳"


def test_old_titles_without_covers_fall_back(tmp_path):
    """改版前起的标题没有 covers：大字照旧用 AI 写的简短封面字。"""
    cfg = _forms_cfg(tmp_path)
    rec = _rec(tmp_path, cfg, SEGS)
    c = store.get(rec, "c01")
    c["titles"] = {"titles": ["【乃琳】x"], "cover_text": "老的/封面字", "cover_quote": "原话"}
    assert cover.text_of(rec, c) == "老的/封面字"
    c["cover_layout"] = "quote"
    assert cover.text_of(rec, c) == "原话"


def test_missing_forms_asked_again(tmp_path, monkeypatch):
    """第一轮缺了几种写法：第二轮只要缺的那几种，告诉模型已经定下来的；某种写法已经够了的不要。"""
    cfg = _forms_cfg(tmp_path)
    rec = _rec(tmp_path, cfg, SEGS)
    first = [x for x in ALL8 if x["form"] in ("简短", "short", "概括", "summary")] + [_t("【乃琳】第三条简短", "简短")]
    gen = FakeLLM(_res(first), _res([x for x in ALL8 if x["form"] in ("原话复述", "复述", "关键原话")]))
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert len(gen.prompts) == 2 and res["rounds"] == 2
    p2 = gen.prompts[1]
    assert "按写法分：原话复述 2 个、关键原话 2 个" in p2 and "概括 2 个" not in p2
    assert "已经定下来的标题（不要重复）" in p2 and "这次需要 4 个新标题（原话复述 2 个、关键原话 2 个）" in p2
    assert len(res["items"]) == 8 and "【乃琳】第三条简短" not in res["titles"]


def test_unlabeled_go_to_missing_and_stale_stops(tmp_path, monkeypatch):
    """没写写法的放进还缺的第一种；模型一直给不出缺的那种：连着两轮没多出标题就不再问（不白问 10 轮）。"""
    cfg = _forms_cfg(tmp_path, per=1)
    rec = _rec(tmp_path, cfg, SEGS)
    out = _res([{"title": "【乃琳】没写写法的", "basis": "概括", "lines": [1]}, _t("【乃琳】简短的", "简短")])
    gen = FakeLLM(out)
    logs = []
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), log=logs.append)
    assert [(it["form"], it["title"]) for it in res["items"]] == [("summary", "【乃琳】没写写法的"), ("short", "【乃琳】简短的")]
    assert len(gen.prompts) == 3 and any("连着两轮没给出缺的标题" in x for x in logs)


def test_key_cover_banned_and_fallbacks(tmp_path, monkeypatch):
    """关键原话含违禁词：这条封面默认用它时让模型换几句，不是就不为它多问（记 key_banned）；行号写错的不要。"""
    cfg, rec = _quote_rec(tmp_path, layout="")
    cfg["title"].update(forms=["summary"], per_form=1)
    (tmp_path / "my_banned.txt").write_text("流派\n", encoding="utf-8")
    one = [_t("【乃琳】二周目打得帅就录屏发上来", "概括")]
    gen = FakeLLM(_res(one, cover_summary="打得帅就录屏/大概一年以后"))
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), force=True, log=lambda s: None)
    assert res.get("key_banned") and "key" not in {x["form"] for x in res["covers"]} and len(gen.prompts) == 1
    assert res.get("summary_banned") is None  # 概括封面字没含违禁词

    cfg["cover"]["text_form"] = "key"
    gen = FakeLLM(_res(one, cover_summary="打得帅就录屏"), _res(one, cover_summary="打得帅就录屏", cover_keys=[3, 4]))
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), force=True, log=lambda s: None)
    assert len(gen.prompts) == 2 and "封面关键原话（换别的几句）" in gen.prompts[1]
    assert {x["form"]: x["text"] for x in res["covers"]}["key"] == "我肯定会录屏发上来/说不定可能大概一年以后吧？？"

    clip = title.Clip(rec, store.get(rec, "c01"), log=lambda s: None)
    assert title.key_cover(clip, [0, 99, True, "x"]) is None
    got = title.key_cover(clip, ["#4", 2, 2, 1, 3, 5], members=["乃琳"])  # 去重、按顺序、最多 4 句
    assert got["lines"] == [1, 2, 3, 4] and len(got["text"].split("/")) == title.KEY_LINES




def test_form_names():
    assert title._form_key("概括") == "summary" and title._form_key(" 「简略」") == "short"
    assert title._form_key("原文复述") == "retell" and title._form_key("关键句") == "key" and title._form_key("乱写") is None
    assert title.title_forms({"title": {"forms": ["short", "x", "short", "key"]}}) == ["short", "key"]
    assert title.title_forms({"title": {}}) == title.FORMS_DEFAULT and title.title_forms({"title": {"forms": []}}) == []


# ---------- 设置页只改默认、大字样式拆长句 ----------

from test_setup import root  # noqa: E402,F401（夹具）

from asoul_cut import pipeline  # noqa: E402
from asoul_cut import setup as setupmod  # noqa: E402
from asoul_cut.config import load_config  # noqa: E402


def test_default_title_follows_setting(tmp_path, monkeypatch):
    """没选过标题：投默认那种写法的第一条（[title] default_form），改了全局就跟着变；选过的不动；老标题不分写法用第一条。"""
    cfg = _forms_cfg(tmp_path)
    rec = _rec(tmp_path, cfg, SEGS)
    _llms(monkeypatch, title=FakeLLM(_res(ALL8)), check=FakeLLM({"results": []}))
    c = store.get(rec, "c01")
    c["titles"] = title.generate(rec, c, log=lambda s: None)
    assert title.chosen_title(cfg, c) == c["titles"]["items"][0]["title"] and pipeline.clip_text(rec, c)["title"].startswith("【乃琳】乃琳说")
    cfg["title"]["default_form"] = "key"
    assert title.chosen_title(cfg, c) == "【乃琳】说不定可能大概一年以后吧？？" == pipeline.clip_text(rec, c)["title"]
    cfg["title"]["default_form"] = "乱写"
    assert title.default_form(cfg) == "summary"
    c["chosen_title"] = "【乃琳】自己挑的"
    assert title.chosen_title(cfg, c) == "【乃琳】自己挑的"
    assert title.default_title(cfg, {"titles": ["老的一", "老的二"]}) == "老的一" and title.default_title(cfg, None) == ""


def test_setup_default_forms(root):  # noqa: F811
    """设置页第 10 步：标题、封面字默认写法写进 [title] default_form / [cover] text_form，写错的不让存。"""
    cfg = load_config()
    st = setupmod.finish_status(cfg)
    assert (st["title_form"], st["cover_form"]) == ("summary", "summary")
    assert [x["value"] for x in st["title_forms"]] == list(title.FORMS) and [x["value"] for x in st["cover_forms"]] == list(title.COVER_FORMS)
    msg = setupmod.save_finish(cfg, title_form="short", cover_form="key", shade="top")
    assert "标题默认用「简短」" in msg and "封面字默认用「关键原话」" in msg and "只重画封面" in msg
    assert cfg["title"]["default_form"] == "short" and cfg["cover"]["text_form"] == "key" and cfg["cover"]["shade"] == "top"
    for kw in ({"title_form": "长的"}, {"cover_form": "长的"}):
        with pytest.raises(RuntimeError, match="写法"):
            setupmod.save_finish(cfg, **kw)


def test_big_layout_wraps_long_quote_lines(tmp_path):
    """大字样式：照搬的长原话一行二十多个字时拆开（字号比一直缩大得多），拆开的同一句同一种字色；人分好的、只长一点的行照旧缩一点。"""
    from PIL import Image

    cfg = _cfg(tmp_path)
    H = cfg["cover"]["height"]
    long = "糊在我的上牙膛上 然后后面就可以像棒棒糖一样舔着吃/难怪8颗蛀牙啊！/最近奶淇琳最伤我的一句话是蛀八姐"
    L = cover.auto_layers(cfg, long, None, False)[0]
    assert len(L["lines"]) > 3 and L["size"] >= int(H * 0.14) * 0.75
    assert L["lines"][0] == "糊在我的上牙膛上"  # 先在原话的标点（空格）处断
    assert "".join(L["lines"]).replace(" ", "") == long.replace("/", "").replace(" ", "")
    assert L["groups"] == cover.line_groups(long, L["lines"]) and L["groups"][0] == 0 and L["groups"][-1] == 2
    human = "单播的温柔大姐姐去哪了？/负心奶淇琳说的一定是别的女人罢"  # 长一点的两行：不拆，缩一点
    L2 = cover.auto_layers(cfg, human, None, False)[0]
    assert L2["lines"] == human.split("/") and "groups" not in L2
    assert cover.line_groups("没有分行的字", ["没有分行", "的字"]) is None and cover.line_groups("a/b", ["a", "c"]) is None
    # 画出来：拆开的一句同一种字色（黄白隔行按句轮）
    im = Image.new("RGB", (cfg["cover"]["width"], H))
    from PIL import ImageDraw
    one = {**L, "shadow": None, "sw": 0, "fills": ["#FF0000", "#00FF00"]}
    cover._draw_text(ImageDraw.Draw(im), cfg, one)
    y1 = int(one["y"] + one["size"] * 0.6)
    y2 = int(one["y"] + one["size"] * LINE_H_ + one["size"] * 0.6)
    row = lambda y: {im.getpixel((x, y)) for x in range(0, im.width, 3)}  # noqa: E731
    assert (255, 0, 0) in row(y1) and (255, 0, 0) in row(y2) and (0, 255, 0) not in row(y2)  # 第二行还是第一句：红
    # 编辑器存下来时 groups 跟着留；行数对不上就不要
    kept = cover.clean_layers(cfg, [L])[0]
    assert kept["groups"] == L["groups"]
    assert "groups" not in cover.clean_layers(cfg, [{**L, "lines": L["lines"][:2]}])[0]
    assert "groups" not in cover.retext({"layers": [L]}, "新的/封面字")["layers"][0]


LINE_H_ = cover.LINE_H
