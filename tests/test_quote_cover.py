"""封面「摞原话」：起标题时 AI 只挑行号、程序照搬原话，AI 写的封面字照样要；
封面样式（cover.LAYOUTS）每条单独选，和标题风格分开；违禁词换几行挑；封面按原话排（白字 + 成员色描边、一句一行、右下角 Q 版表情）。
LLM 一律用假的，不联网。"""

import json

from fastapi.testclient import TestClient
from PIL import Image
from test_styles import _app_cfg
from test_title import FakeLLM, _cfg, _llms, _out, _rec

from asoul_cut import cover, store, styles, title

SEGS = [
    {"s": 100.0, "e": 103.0, "t": "那时候应该会走别的流派吧，", "member": "乃琳"},
    {"s": 103.5, "e": 106.0, "t": "到时如果打出很帅的操作的话", "member": "乃琳"},
    {"s": 106.5, "e": 108.0, "t": "我肯定会录屏发上来。", "member": "乃琳"},
    {"s": 108.5, "e": 111.0, "t": "说不定可能大概一年以后吧？？", "member": "乃琳"},
    {"s": 110.0, "e": 110.8, "t": "哈哈哈", "member": "待定"},
]
TITLES = [{"title": "【乃琳】纯粹网瘾重啊，之后乃宝还会再打一遍🤣", "basis": "概括", "lines": [1, 4]},
          {"title": "【乃琳】标记！一年后看乃琳发影之刃零视频", "basis": "概括", "lines": [4]}]
QUOTE14 = "那时候应该会走别的流派吧/到时如果打出很帅的操作的话/我肯定会录屏发上来/说不定可能大概一年以后吧？？"


def _quote_rec(tmp_path, segs=SEGS, layout="quote"):
    """这条封面用摞原话（候选的 cover_layout）；风格用「详细预览」。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs)
    styles.set_rec(rec, "详细预览")
    store.update(rec, "c01", lambda c: c.update(cover_layout=layout))
    return cfg, rec


def test_cover_line_cleanup():
    assert title.cover_line("那时候应该会走别的流派吧，到时，“很帅”。") == "那时候应该会走别的流派吧 到时 很帅"
    assert title.cover_line("一年以后？？真的！") == "一年以后？？真的！"
    assert title.cover_line("a/b／c") == "a b c"  # "/" 是封面字的分行符
    assert title.cover_line("呃，嗯 糊在我的上牙膛上。") == "糊在我的上牙膛上"  # 句首拖音的语气词去掉
    assert title.cover_line("嗯嗯") == "" and title.cover_line("啊这") == "啊这"


def test_both_cover_texts_every_style(tmp_path, monkeypatch):
    """不管什么风格都要两种封面字：AI 写的 cover_text 和照搬的原话 cover_quote（记下是哪几行、谁说的）。"""
    cfg, rec = _quote_rec(tmp_path)
    styles.set_rec(rec, "纯良温和")
    gen = FakeLLM({**_out(TITLES, cover="一年后/再发视频"), "cover_lines": [1, 4]})
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert res["style"] == "纯良温和"
    assert res["cover_text"] == "一年后/再发视频" and res["cover_quote"] == QUOTE14
    assert res["cover_lines"] == [1, 4] and res["cover_who"] == "乃琳"
    p = gen.prompts[0]
    assert '"cover_lines": [第一行, 最后一行], "cover_text": "..."' in p and "〔念SC〕的行是在念观众写的字" in p
    assert "简短大字，不超过 12 个字" in p  # AI 写的简短封面字的要求照旧（几种写法的见 test_title_forms.py）
    saved = json.loads(rec.p("clips", "c01", "titles.json").read_text(encoding="utf-8"))
    assert saved["cover_lines"] == [1, 4] and saved["cover_quote"] == QUOTE14
    # 封面上写哪份看这条的封面样式
    c = store.get(rec, "c01")
    c["titles"] = res
    assert cover.text_of(rec, c) == QUOTE14
    c["cover_layout"] = ""
    assert cover.text_of(rec, c) == "一年后/再发视频"
    c["cover_text"] = "自己改的"
    assert cover.text_of(rec, c) == "自己改的"


def test_quote_cover_fallbacks(tmp_path, monkeypatch):
    """行号写成字符串、给了一串行号都认；行号不对用 cover_text（唱歌写歌名）；超过 6 句 / 70 个字从头截。"""
    cfg, rec = _quote_rec(tmp_path)
    clip = title.Clip(rec, store.get(rec, "c01"), log=lambda s: None)
    got = title.quote_cover(clip, ["#2", "3", 2], members=["乃琳"])
    assert got["text"] == "到时如果打出很帅的操作的话/我肯定会录屏发上来" and got["lines"] == [2, 3]
    assert title.quote_cover(clip, [0, 99, True, "x"]) is None
    assert title.quote_cover(clip, [5], members=["乃琳"])["who"] == ""  # 待定说的，不算哪位成员

    long = [{"s": 100.0 + i * 2, "e": 101.5 + i * 2, "t": f"第{i}句" + "长" * 12, "member": "乃琳"} for i in range(10)]
    cfg2, rec2 = _quote_rec(tmp_path / "b", long)
    clip2 = title.Clip(rec2, store.get(rec2, "c01"), log=lambda s: None)
    got = title.quote_cover(clip2, [1, 10], members=["乃琳"])
    lines = got["text"].split("/")
    assert len(lines) <= title.QUOTE_LINES and sum(len(x) for x in lines) <= title.QUOTE_CHARS
    assert lines[0].startswith("第0句") and got["lines"][0] == 1

    # 唱歌的片段：cover_lines 空着，摞原话也用 cover_text 写的歌名
    gen = FakeLLM({**_out(TITLES, cover="秋意浓"), "cover_lines": []})
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), force=True, log=lambda s: None)
    assert res["cover_text"] == "秋意浓" and res["cover_quote"] == "" and "cover_lines" not in res
    c = {**store.get(rec, "c01"), "titles": res}
    assert cover.layout_of(rec, c) == "quote" and cover.text_of(rec, c) == "秋意浓"


def test_quote_banned_only_retries_when_used(tmp_path, monkeypatch):
    """原话里有违禁词改不了字：这条用摞原话时让模型换几行挑；用大字时不为它多问，记下 quote_banned。"""
    cfg, rec = _quote_rec(tmp_path)
    (tmp_path / "my_banned.txt").write_text("录屏\n", encoding="utf-8")
    gen = FakeLLM({**_out(TITLES), "cover_lines": [1, 3]}, {**_out(TITLES[:1]), "cover_lines": [4, 4]})
    _llms(monkeypatch, title=gen, check=FakeLLM({"results": []}))
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert res["cover_quote"] == "说不定可能大概一年以后吧？？" and res["cover_lines"] == [4, 4]
    assert len(gen.prompts) == 2 and "封面原话（换别的几行）" in gen.prompts[1] and "「录屏」" in gen.prompts[1]

    cfg2, rec2 = _quote_rec(tmp_path / "b", layout="")
    (tmp_path / "b" / "my_banned.txt").write_text("录屏\n", encoding="utf-8")
    gen2 = FakeLLM({**_out(TITLES), "cover_lines": [1, 3]})
    _llms(monkeypatch, title=gen2, check=FakeLLM({"results": []}))
    res2 = title.generate(rec2, store.get(rec2, "c01"), log=lambda s: None)
    assert len(gen2.prompts) == 1 and res2["quote_banned"] and res2["cover_quote"] == "" and "cover_lines" not in res2


def test_layout_independent_of_style(tmp_path):
    """封面样式只看这条选的（没选看设置里的默认），和起标题用的风格无关；老数据（详细预览起的、没有 cover_quote）当摞原话。"""
    cfg, rec = _quote_rec(tmp_path, layout=None)
    c = store.get(rec, "c01")
    c.pop("cover_layout", None)
    c["titles"] = {"style": "详细预览", "cover_text": "AI 写的", "cover_quote": "原话"}
    assert cover.layout_of(rec, c) == "" and cover.look_of(rec, c) is None and cover.text_of(rec, c) == "AI 写的"
    cfg["cover"]["layout"] = "quote"
    assert cover.layout_of(rec, c) == "quote" and cover.text_of(rec, c) == "原话"
    c["cover_layout"] = ""
    assert cover.layout_of(rec, c) == ""
    old = {"titles": {"style": "详细预览", "cover_text": "老的原话/第二句", "cover_lines": [1, 2], "cover_who": "乃琳"}}
    cfg["cover"]["layout"] = ""
    assert cover.layout_of(rec, old) == "quote" and cover.text_of(rec, old) == "老的原话/第二句"


def test_quote_layout_wraps_and_shrinks(tmp_path):
    cfg = _cfg(tmp_path)
    W, H = cfg["cover"]["width"], cfg["cover"]["height"]
    kw = dict(max_w=int(W * 0.92), max_h=int(H * 0.88), size=int(H * 0.12), min_size=int(H * 0.045))
    f, lines = cover.quote_layout("那时候应该会走别的流派吧/我肯定会录屏发上来", cfg, **kw)
    assert lines == ["那时候应该会走别的流派吧", "我肯定会录屏发上来"] and f.size == kw["size"]
    # 一句太长放不下：拆成几行；句子多了缩字号，几行加起来不超过 max_h
    f2, l2 = cover.quote_layout("长" * 40, cfg, **kw)
    assert len(l2) >= 2 and "".join(l2) == "长" * 40 and all(f2.getlength(x) <= kw["max_w"] for x in l2)
    f3, l3 = cover.quote_layout("/".join("这是第几句话了呀" for _ in range(9)), cfg, **kw)
    assert len(l3) == 9 and len(l3) * int(f3.size * cover.LINE_H) <= kw["max_h"] and f3.size < kw["size"]


def test_deepen_contrast():
    """嘉然的粉色太浅：压暗到和白字对比度够；乃琳的深蓝不动。"""
    pink = cover.deepen("#E799B0")
    assert 1.05 / (cover._luma(pink) + 0.05) >= 3.0 and pink[0] > pink[1]  # 还是偏红的粉
    assert cover.deepen("#576690") == (0x57, 0x66, 0x90)


def test_compose_quote_look_and_sticker(tmp_path, monkeypatch):
    """摞原话的封面：字在上面（白字 + 成员色描边），右下角贴这位成员的 Q 版表情；没有表情就不贴，auto_sticker 关了也不贴。"""
    cfg, rec = _quote_rec(tmp_path)
    cfg["cover"]["stickers"] = str(tmp_path / "stickers")
    c = store.get(rec, "c01")
    c["titles"] = {"style": "详细预览", "cover_who": "乃琳", "cover_text": "x", "cover_quote": "y"}
    look = cover.look_of(rec, c)
    assert look["mode"] == "quote" and look["who"] == "乃琳" and look["color"] == cfg["subtitle"]["colors"]["乃琳"]
    assert look["sticker"] is None  # 表情库里还没有
    d = tmp_path / "stickers" / "乃琳"
    d.mkdir(parents=True)
    Image.new("RGBA", (200, 300), (255, 0, 0, 255)).save(d / "哭.png")
    Image.new("RGBA", (200, 300), (255, 0, 0, 255)).save(d / "惊.png")
    look = cover.look_of(rec, c)
    assert look["sticker"] in (d / "哭.png", d / "惊.png") and cover.look_of(rec, c)["sticker"] == look["sticker"]
    cfg["cover"]["auto_sticker"] = False
    assert cover.look_of(rec, c)["sticker"] is None
    cfg["cover"]["auto_sticker"] = True
    # 没记 cover_who：用这条的字幕样式（嘉然的直播间 → 嘉然），团播找 A-SOUL 的表情
    c2 = {**c, "titles": {"style": "详细预览", "cover_quote": ""}}
    assert cover.look_of(rec, c2)["who"] == "嘉然" and cover.look_of(rec, c2)["sticker"] is None
    (tmp_path / "stickers" / "A-SOUL1.png").write_bytes((d / "哭.png").read_bytes())
    assert cover.sticker_for(cfg, "通用", "k").name == "A-SOUL1.png"

    frame = tmp_path / "f.jpg"
    Image.new("RGB", (640, 360), (0, 0, 255)).save(frame)
    out = tmp_path / "cover.jpg"
    cover.compose(rec, frame, "那时候应该会走别的流派吧/我肯定会录屏发上来", out, look)
    im = Image.open(out).convert("RGB")
    W, H = im.size
    r, g, b = im.getpixel((W - int(W * 0.02) - 20, H - 20))
    assert r > 200 and b < 60  # 右下角贴了表情
    # 上面有白字（第一行在画面上方 5%～17%），下半部分没有字
    top = [im.getpixel((x, y)) for x in range(int(W * 0.04), int(W * 0.6), 6) for y in range(int(H * 0.06), int(H * 0.16), 6)]
    assert any(min(p) > 235 for p in top)
    mid = [im.getpixel((x, int(H * 0.6))) for x in range(int(W * 0.04), int(W * 0.6), 6)]
    assert not any(min(p) > 235 for p in mid)


def test_make_cover_uses_layout(tmp_path, monkeypatch):
    """出封面 / 重画封面都按这条的封面样式排：make_cover、repick 把 look_of 交给 compose；字用 text_of。"""
    cfg, rec = _quote_rec(tmp_path)
    cfg["cover"]["use_vlm"] = False
    c = store.get(rec, "c01")
    c["titles"] = {"style": "纯良温和", "cover_who": "乃琳", "cover_text": "AI 写的", "cover_quote": "我肯定会录屏发上来"}
    frames = []
    for i in range(3):
        f = rec.p("clips", "c01", "frames", f"f0_{i + 1:03d}.jpg")
        f.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (320, 180), (40 * i, 90, 140)).save(f)
        frames.append((f, float(i)))
    monkeypatch.setattr(cover, "sample_frames", lambda rec, c: frames)
    seen = []
    real = cover.compose
    monkeypatch.setattr(cover, "compose", lambda rec, frame, text, out, look=None, edit=None, **kw: (seen.append((text, look)), real(rec, frame, text, out, look, edit, **kw)))
    cover.make_cover(rec, c, force=True)
    cover.repick(rec, c, pick=1)
    assert [(t, x and x["mode"]) for t, x in seen] == [("我肯定会录屏发上来", "quote")] * 2


def test_styles_page_has_no_cover_field(tmp_path):
    """风格页：不再有「封面字」这一项（封面样式在审核页面每条选）；存风格时带了 cover 也丢掉。"""
    from asoul_cut.review import server

    cfg = _app_cfg(tmp_path)
    client = TestClient(server.create_app(cfg))
    d = client.get("/api/styles").json()
    assert "covers" not in d and "cover" not in next(s for s in d["styles"] if s["key"] == "详细预览")
    r = client.post("/api/styles/copy", json={"key": "详细预览", "name": "我的原话"}).json()
    assert "cover" not in r["style"]
    r = client.post("/api/styles/save", json={"name": "我的原话", "old_name": "我的原话", "cover": "quote"}).json()
    assert "cover" not in r["style"]
