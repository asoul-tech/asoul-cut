"""读弹幕：主播念普通弹幕 / 弹幕复读主播 / 跟弹幕刷梗 / 跟唱 四种情况的区分、时间先后的边界、太短的弹幕不参与、
每场自己量提前量、候选和类别、弹幕气泡（出片、审核接口）。"""

import io
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_title import RID, _cfg, _rec

from asoul_cut import categories, dmread, media, render, sc, store, title
from asoul_cut.follow import _match
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json

# 一场 600 秒的直播（时间都是录播里的秒数；弹幕时间是录播姬收到的时间，比画面早）
SEGS = [
    {"s": 5.0, "e": 8.0, "t": "大家晚上好"},
    # ① 念弹幕：30 秒观众甲发的，主播 46 秒念（「有人说」引导语），接着回应
    {"s": 45.0, "e": 49.0, "t": "有人说今天穿的裙子好漂亮"},
    {"s": 49.5, "e": 55.0, "t": "谢谢谢谢这是新买的哦"},
    {"s": 56.0, "e": 60.0, "t": "你们喜欢就好"},
    # ② 复读：主播 100 秒先说，弹幕跟着刷
    {"s": 100.0, "e": 103.0, "t": "今天的晚饭吃火锅"},
    # ③ 刷梗：主播说之前 5 个人已经在刷
    {"s": 170.0, "e": 173.0, "t": "生日快乐然然"},
    # ④ 时间先后的边界：弹幕 200 秒发、205 秒说到（只早 5 秒，不可能是念的）；弹幕 300 秒发、307.5 秒说到（早 7.5 秒，算念的）
    {"s": 205.0, "e": 208.0, "t": "这个游戏叫什么名字"},
    {"s": 307.5, "e": 310.0, "t": "最喜欢的颜色是什么"},
    {"s": 311.0, "e": 314.0, "t": "我最喜欢粉色"},
    # ⑤ 一处念了以后很多人跟着刷：算复读
    {"s": 400.0, "e": 403.0, "t": "要不要再来一局"},
    # ⑥ 太短的弹幕：「晚安」只有两个字
    {"s": 500.0, "e": 502.0, "t": "晚安"},
]


def _dm(t, user, text, **kw):
    return {"t": t, "k": "dm", "x": text, "u": user, **kw}


EVENTS = [
    _dm(30.0, "观众甲", "今天穿的裙子好漂亮"),
    *[_dm(104.0 + 2 * n, f"复读{n}", "今天的晚饭吃火锅") for n in range(4)],
    *[_dm(150.0 + 2 * n, f"刷梗{n}", "生日快乐然然") for n in range(5)],
    _dm(200.0, "观众乙", "这个游戏叫什么名字"),
    _dm(300.0, "观众丙", "最喜欢的颜色是什么？"),
    _dm(388.0, "观众丁", "要不要再来一局"),
    *[_dm(404.0 + n, f"跟{n}", "要不要再来一局") for n in range(4)],
    _dm(490.0, "观众戊", "晚安"),
    _dm(489.0, "观众己", "哈哈哈哈哈"),
]


def _setup(tmp_path, events=EVENTS, segs=SEGS):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=segs)
    save_json(rec.p("danmaku.json"), events)
    return cfg, rec


def _texts(rows):
    return [r["dm"]["text"] for r in rows]


def test_eligible_short_and_noise():
    """太短的（规范化后不到 4 个字）、只有笑 / 语气词 / 符号 / 数字的、来回两个字的、表情弹幕、天选这类自动弹幕都不参与。"""
    ok = lambda x, **kw: dmread.eligible(_dm(0, "u", x, **kw), 4)  # noqa: E731
    assert not ok("草") and not ok("可爱捏") and not ok("晚安！！") and not ok("哈哈哈哈哈") and not ok("？？？？")
    assert not ok("6666") and not ok("好的好的") and not ok("awwwww") and not ok("hhhhhh")
    assert ok("今天好可爱") and ok("那谁输了？")
    assert not ok("今天好可爱", emo=1) and not ok("今天好可爱", auto=1)
    assert not dmread.eligible({"t": 0, "k": "sc", "x": "今天好可爱", "u": "u"}, 4)


def test_match_three_kinds(tmp_path):
    """念弹幕（弹幕在前、只有一条）/ 复读（主播先说、弹幕跟着刷；或者说完以后暴增）/ 刷梗（主播说之前已经刷屏）分得开；
    只早 5 秒对上的不算念；太短的「晚安」不参与。"""
    cfg, rec = _setup(tmp_path)
    res = dmread.match(EVENTS, SEGS, cfg)
    assert res["lead"] == 7.0  # 样本太少，不量，用 lead_sec
    assert _texts(res["reads"]) == ["今天穿的裙子好漂亮", "最喜欢的颜色是什么？"]
    a = res["reads"][0]
    assert a["dm"]["user"] == "观众甲" and a["how"] == "原文+引导语" and a["users_before"] == 1 and a["users_after"] == 0
    assert 45 <= a["s"] < 47 and a["delay"] == pytest.approx(a["s"] - 30, abs=0.1)
    assert a["k"] == 3 and a["end"] == 60.0  # 念完接着回应，到停顿超过 6 秒为止
    assert res["reads"][1]["s"] == pytest.approx(307.5, abs=0.3) and res["reads"][1]["prev_end"] == a["read_end"]
    echo = {r["dm"]["text"]: r for r in res["echo"]}
    assert echo["今天的晚饭吃火锅"]["users_before"] == 0 and echo["今天的晚饭吃火锅"]["users_after"] == 4
    assert echo["这个游戏叫什么名字"]["users_before"] == 0  # 只早 5 秒：主播开口时这条还没发出来
    assert echo["要不要再来一局"]["users_before"] == 1 and echo["要不要再来一局"]["users_after"] == 4  # 说完以后暴增
    assert _texts(res["flood"]) == ["生日快乐然然"] and res["flood"][0]["users_before"] == 5
    assert not res["sing"] and all("晚安" not in r["dm"]["text"] for k in ("reads", "echo", "flood") for r in res[k])


def test_time_boundary(tmp_path):
    """时间先后的边界：弹幕比主播开口早 lead_sec 秒以上才算念的；正好在边界上的算；主播之前刚说过、弹幕在两次之间的算复读。"""
    segs = [{"s": 100.0, "e": 103.0, "t": "那就明天再见吧"}, {"s": 200.0, "e": 203.0, "t": "能不能唱首歌啊"},
            {"s": 260.0, "e": 263.0, "t": "能不能唱首歌啊"}]
    cfg = _cfg(tmp_path)
    for gap, kind in ((7.2, "reads"), (6.8, "echo"), (0.0, "echo"), (-3.0, "echo")):
        res = dmread.match([_dm(100.0 - gap, "甲", "那就明天再见吧")], segs, cfg)
        assert len(res[kind]) == 1, (gap, res)
    # 主播 200 秒先说了一次，弹幕 230 秒才发（学她说的），260 秒主播又说一次：算到之前那次（复读），不算念
    res = dmread.match([_dm(230.0, "乙", "能不能唱首歌啊")], segs, cfg)
    assert not res["reads"] and len(res["echo"]) == 1
    # 往前找 window_sec 秒：早 50 秒的不算
    res = dmread.match([_dm(150.0, "丙", "能不能唱首歌啊")], segs[1:2], cfg)
    assert not res["reads"]


def test_sing_and_sc_overlap(tmp_path):
    """同一个人两分钟内被「念」了 3 次（在发歌词 / 台词）：算跟唱；念的是 SC（SC 原文也有人当弹幕发了）：回应SC 那边管。"""
    segs = [{"s": 100.0 + 10 * n, "e": 105.0 + 10 * n, "t": t} for n, t in enumerate(
        ["我要甜甜的味道", "我要香香的泡泡", "不要咸咸的眼泪", "宝宝能不能早点睡觉"])]
    evs = [_dm(88.0 + 10 * n, "歌词君", t) for n, t in enumerate(["我要甜甜的味道", "我要香香的泡泡", "不要咸咸的眼泪"])]
    evs.append(_dm(115.0, "观众", "宝宝能不能早点睡觉"))
    cfg = _cfg(tmp_path)
    res = dmread.match(evs, segs, cfg)
    assert len(res["sing"]) == 3 and _texts(res["reads"]) == ["宝宝能不能早点睡觉"]
    scs = [{"key": "k1", "text": "宝宝能不能早点睡觉", "t": 112.0}]
    res = dmread.match(evs, segs, cfg, {"k1": {"s": 130.0, "read_end": 134.0}}, scs)
    assert not res["reads"]


def test_calibrate():
    """每场自己量提前量：单播主播看到马上念（挤在一起）→ 最密的 6 秒往前让 2.5 秒；散开的、样本不够的用 lead_sec；最多 max_lead_sec。"""
    c = {"lead_sec": 7.0, "calibrate": True, "calib_min": 20, "calib_share": 0.6, "max_lead_sec": 15.0}
    tight = [16.0 + 0.1 * n for n in range(30)] + [8.0, 9.0, 30.0, 40.0]
    assert dmread.calibrate(tight, c) == 13.5
    spread = [8.0 + n for n in range(25)]
    assert dmread.calibrate(spread, c) == 7.0
    assert dmread.calibrate(tight[:10], c) == 7.0
    assert dmread.calibrate([40.0 + 0.1 * n for n in range(30)], c) == 15.0
    assert dmread.calibrate(tight, {**c, "calibrate": False}) == 7.0


def test_calibrated_lead_drops_too_early(tmp_path):
    """量出来这场主播最快 13.5 秒念到：只早 9 秒对上的不可能是念的（改成复读），早 16 秒的照样算。"""
    segs, evs = [], []
    for n in range(25):  # 25 处「看到马上念」：弹幕早 16 秒
        t = 100.0 + 30 * n
        text = f"第{'一二三四五六七八九十'[n % 10]}个问题{'甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥天地人'[n]}是什么"
        segs.append({"s": t, "e": t + 3, "t": text})
        evs.append(_dm(t - 16.0, f"u{n}", text))
    segs.append({"s": 2000.0, "e": 2003.0, "t": "这个蛋糕真好吃啊"})
    evs.append(_dm(1991.0, "早9秒", "这个蛋糕真好吃啊"))
    cfg = _cfg(tmp_path)
    res = dmread.match(evs, segs, cfg)
    assert res["lead"] == 13.5 and len(res["reads"]) == 25 and _texts(res["echo"]) == ["这个蛋糕真好吃啊"]


def test_candidates_and_categories(tmp_path):
    """候选：从开始念的那句开头切到回应完，不越过下一处的开头，最短 5 秒；类别 互动·读弹幕（规则）；
    add_candidates 补候选、第二次不重复加、每小时多的标落选；实时模式按念的那条认老候选。"""
    cfg, rec = _setup(tmp_path)
    res = dmread.match(EVENTS, SEGS, cfg)
    cands = dmread.candidates(cfg, res["reads"], SEGS, 600.0)
    a, b = cands
    assert a["start"] == pytest.approx(45.0 - cfg["highlight"]["pad_before"]) and a["end"] == pytest.approx(60.0 + cfg["highlight"]["pad_after"])
    assert a["category"] == "互动" and a["cat_sub"] == "读弹幕" and a["source"] == "dmread" and a["cat_src"] == "rule"
    assert a["dmread"][0]["user"] == "观众甲" and a["dmread"][0]["before"] == 1 and "引导语" in a["reason"]
    assert a["llm_score"] == 5  # 念完回应了 10 秒以上 + 引导语
    assert b["end"] - b["start"] >= 5 and b["dmread"][0]["text"] == "最喜欢的颜色是什么？"
    v = categories.view(a)
    assert v["label"] == "互动·读弹幕" and v["src"] == "rule"
    categories.decide(a)
    assert categories.view(a)["label"] == "互动·读弹幕" and a["cat_rule"] == "dmread"
    assert categories.SUBS["互动"] == ["读弹幕"]

    store.save(rec, {"candidates": [{"id": "c01", "start": 40.0, "end": 70.0, "status": "approved", "category": "搞笑"}]})
    cfg["dmread"]["per_hour"] = 0
    assert dmread.add_candidates(rec, log=lambda s: None) == 2
    doc = store.load(rec)["candidates"]
    assert [c["id"] for c in doc] == ["c01", "c02", "c03"] and doc[1]["source"] == "dmread" and doc[1]["status"] == "pending"
    assert rec.has(dmread.FILE) and not any(c.get("dropped") for c in doc)
    assert dmread.add_candidates(rec, log=lambda s: None) == 0  # 已经有了
    # 每小时最多 per_hour 个：600 秒的场次 6 个/小时 → 留 1 个，另一个标落选（按分：回应长、有引导语的留下）
    store.save(rec, {"candidates": []})
    cfg["dmread"]["per_hour"] = 6
    dmread.add_candidates(rec, log=lambda s: None)
    doc = store.load(rec)["candidates"]
    assert [c["dmread"][0]["user"] for c in doc if not c.get("dropped")] == ["观众甲"] and sum(bool(c.get("dropped")) for c in doc) == 1
    # 关掉 dmread.enabled 时 prepare 不补（命令行 asoul-cut dmread 不看开关）
    cfg["dmread"]["enabled"] = False
    store.save(rec, {"candidates": []})
    assert dmread.add_candidates(rec, log=lambda s: None) == 0
    # 实时模式重算候选：读弹幕候选只和念同一条弹幕的老候选认，不抢重叠的普通候选的审核结果
    old = [{"id": "c01", "start": 44.0, "end": 61.0, "status": "approved"}, {**a, "id": "c05", "status": "rejected"}]
    assert _match(dict(a), old)["id"] == "c05"
    assert _match(dict(a), old[:1]) is None


def test_title_background(tmp_path):
    """起标题的背景里交代这段念的是观众的弹幕（不给发送人名字）。"""
    cfg, rec = _setup(tmp_path)
    res = dmread.run(rec)
    c = dmread.candidates(cfg, res["reads"], SEGS, 600.0)[0]
    bg = title._background(rec, c)
    assert "念观众发的弹幕" in bg and "今天穿的裙子好漂亮" in bg and "观众甲" not in bg
    # 别的候选范围里念了也算（dmread.json 里查）
    other = {"id": "c09", "start": 40.0, "end": 62.0}
    assert len(dmread.of_cand(rec, other)) == 1 and "今天穿的裙子好漂亮" in dmread.title_block(rec, other)


def test_bubble_card_and_render_command(tmp_path, monkeypatch):
    """弹幕气泡：默认不贴；打开以后出片时贴（PNG 输入 + overlay，在字幕下面），出片记录的设置里记 dm_card；
    开关改了「出完又改过卡片」；画出来是半透明的。"""
    cfg, rec = _setup(tmp_path)
    res = dmread.run(rec)
    a = dmread.candidates(cfg, res["reads"], SEGS, 600.0)[0]
    store.save(rec, {"candidates": [{**a, "id": "c01", "status": "approved"}]})
    calls = []

    def run(cmd, cwd=None, quiet=False, low=False):
        calls.append(cmd)
        (cwd / cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(media, "run", run)
    c1 = store.get(rec, "c01")
    assert not dmread.card_on(cfg, c1) and dmread.cards(rec, c1) == []
    render.render_clip(rec, c1, version="sub", log=lambda s: None)
    assert "-filter_complex" not in calls[-1] and "dm_card" not in render.render_params(rec, c1, "sub")
    store.update(rec, "c01", lambda c: c.update(dm_card=True))
    c1 = store.get(rec, "c01")
    assert {x["key"]: x for x in render.versions(rec, c1)}["sub"]["cards_stale"] is True
    got = dmread.cards(rec, c1)
    assert len(got) == 1 and got[0]["at"] == pytest.approx(1.6, abs=0.5)
    assert got[0]["until"] - got[0]["at"] == pytest.approx(sc.card_sec(cfg, got[0]), abs=0.01)
    render.render_clip(rec, c1, version="sub", log=lambda s: None)
    cmd = calls[-1]
    graph = cmd[cmd.index("-filter_complex") + 1]
    png = next(x for x in cmd if str(x).endswith("_dmc0.png"))
    assert png.startswith("clip_") and rec.p("clips", "c01", png).exists()
    assert graph.index("overlay=") < graph.index("subtitles=")
    assert render.render_params(rec, c1, "sub")["dm_card"] is True
    assert {x["key"]: x for x in render.versions(rec, store.get(rec, "c01"))}["sub"]["cards_stale"] is False
    render.render_clip(rec, c1, version="danmaku", log=lambda s: None)  # 弹幕版自己画弹幕，不贴气泡
    assert not any("_dmc" in str(x) for x in calls[-1])
    im = dmread.card_png(cfg, {"user": "观众甲", "text": "今天穿的裙子好漂亮" * 6}, 340)
    assert im.mode == "RGBA" and 0 < im.getpixel((im.width // 2, im.height // 2))[3] < 255
    assert dmread.card_png(cfg, {"user": "🥰", "text": "嗯"}, 340).height < im.height  # 名字全是 emoji 写「观众」，内容最多 3 行


def test_review_dmread_api(tmp_path):
    cfg, rec = _setup(tmp_path)
    res = dmread.run(rec)
    a = dmread.candidates(cfg, res["reads"], SEGS, 600.0)[0]
    store.save(rec, {"candidates": [{**a, "id": "c01", "status": "pending"},
                                    {"id": "c02", "start": 450.0, "end": 520.0, "status": "pending", "category": "搞笑"}]})
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{RID}/cands"
    d = client.get(f"{base}/c01/dmread").json()
    assert d["enabled"] and not d["on"] and not d["default"] and not d["set"]
    assert d["items"][0]["user"] == "观众甲" and d["items"][0]["before"] == 1 and d["items"][0]["card"] is None
    assert client.get(f"{base}/c02/dmread").json()["items"] == []
    r = client.get(f"{base}/c01/dm_card/0.png")
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).width > 340
    assert client.get(f"{base}/c01/dm_card/3.png").status_code == 404
    d = client.put(f"{base}/c01/dm_card", json={"on": True}).json()
    assert d["on"] and d["set"] and d["items"][0]["card"] == 0 and d["items"][0]["card_sec"] > 4
    assert store.get(rec, "c01")["dm_card"] is True
    assert not client.put(f"{base}/c01/dm_card", json={"on": None}).json()["on"] and "dm_card" not in store.get(rec, "c01")
    assert client.put(f"{base}/c09/dm_card", json={"on": True}).status_code == 404
    cats = client.get(f"/api/streams/{RID}").json()
    c1 = next(c for c in cats["candidates"] if c["id"] == "c01")
    assert c1["cat"]["label"] == "互动·读弹幕" and {"name": "互动", "subs": ["读弹幕"]}.items() <= next(
        x for x in cats["categories"] if x["name"] == "互动").items()


def test_real_ffmpeg_bubble(tmp_path):
    """真的跑一次 ffmpeg（合成 4 秒视频、CPU 编码）：开了弹幕气泡，念的时候气泡在画面左上方、之前没有。"""
    try:
        ff = media.ffmpeg({"paths": {}})
        subprocess.run([ff, "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("没有 ffmpeg")
    cfg = _cfg(tmp_path)
    cfg["render"].update(max_height=360, cq=35)
    rec = _rec(tmp_path, cfg, segs=[{"s": 1.0, "e": 3.0, "t": "有人说今天的裙子好漂亮"}])
    save_json(rec.p("meta.json"), {**rec.meta, "width": 640, "height": 360, "fps": 25.0, "duration": 4.0})
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=640x360:r=25:d=4",
                    "-f", "lavfi", "-i", "sine=f=440:d=4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(rec.src)], check=True)
    store.save(rec, {"candidates": [{"id": "c01", "start": 0.0, "end": 4.0, "status": "approved", "category": "互动",
                                     "source": "dmread", "dm_card": True,
                                     "dmread": [{"key": "k", "user": "观众", "text": "今天的裙子好漂亮", "t": 0.0,
                                                 "read": 1.5, "read_end": 2.0}]}]})
    out = render.render_clip(rec, store.get(rec, "c01"), version="nosub", log=lambda s: None)

    def frame(t):
        png = subprocess.run([ff, "-v", "error", "-ss", str(t), "-i", str(out), "-frames:v", "1", "-f", "image2pipe",
                              "-vcodec", "png", "-"], capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(png)).convert("RGB")

    cw, x, y = sc.place(640, 360, cfg)
    before, during = frame(0.5), frame(3.0)
    px = (x + int(cw * 0.85) // 2, y + 8)  # 气泡里（半透明深色叠在白底上）
    assert sum(before.getpixel(px)) > 700 and sum(during.getpixel(px)) < 500


def test_bubble_mosaic(tmp_path):
    """气泡打码：只动小圆点和名字，换名字图一模一样；单条 / 整条、审核接口、指纹、出片设置。"""
    from PIL import ImageChops

    from asoul_cut.follow import HUMAN_WORK, REVIEW_KEYS

    cfg, rec = _setup(tmp_path)
    it = {"key": "1:观众甲", "t": 12.0, "user": "观众甲", "text": "今天穿的裙子好漂亮"}
    plain, m = dmread.card_png(cfg, it, 340), dmread.card_png(cfg, it, 340, mosaic=True)
    box = ImageChops.difference(plain.convert("RGB"), m.convert("RGB")).getbbox()
    assert plain.size == m.size and box and box[3] <= 50  # 只有最上面一行（小圆点和名字）变了
    other = dmread.card_png(cfg, {**it, "user": "另一个人的名字特别特别长"}, 340, mosaic=True)
    assert ImageChops.difference(m.convert("RGB"), other.convert("RGB")).getbbox() is None  # 真名字没进图里

    assert not sc.mosaic_wanted({"sc_mosaic": True}, "k", dmread.MOSAIC)  # 和 SC 卡片的设置互不相干
    assert sc.mosaic_wanted({"dm_mosaic_pick": {"k": True}}, "k", dmread.MOSAIC)
    assert {"dm_mosaic", "dm_mosaic_pick"} <= set(REVIEW_KEYS) and {"dm_mosaic", "dm_mosaic_pick"} <= set(HUMAN_WORK)

    res = dmread.run(rec)
    a = dmread.candidates(cfg, res["reads"], SEGS, 600.0)[0]
    store.save(rec, {"candidates": [{**a, "id": "c01", "status": "pending", "dm_card": True}]})
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{RID}/cands/c01"
    key = client.get(f"{base}/dmread").json()["items"][0]["key"]
    c = store.get(rec, "c01")
    d0 = render.cards_digest(rec, c)
    assert "dm_mosaic" not in render.render_params(rec, c, "sub")
    before = client.get(f"{base}/dm_card/0.png").content
    d = client.put(f"{base}/dm_mosaic", json={"key": key, "on": True}).json()
    assert d["items"][0]["mosaic"] is True and not d["mosaic_all"]
    assert client.get(f"{base}/dm_card/0.png").content != before  # 审核页面的气泡图跟着变
    c = store.get(rec, "c01")
    params = render.render_params(rec, c, "sub")
    assert render.cards_digest(rec, c) != d0 and params["dm_mosaic"] == {"all": False, "pick": {key: True}}
    assert "弹幕气泡名字打码" in render.params_text({"params": params})
    out = dmread.overlays(rec, c, rec.work, "x", (1920, 1080), log=lambda s: None)
    assert out and (rec.work / out[0]["file"]).exists()
    d = client.put(f"{base}/dm_mosaic", json={"on": True}).json()  # 整条：单独设的清掉
    assert d["mosaic_all"] and d["items"][0]["mosaic"] and "dm_mosaic_pick" not in store.get(rec, "c01")
    assert not client.put(f"{base}/dm_mosaic", json={"key": key, "on": False}).json()["items"][0]["mosaic"]  # 全打里单独不打这条
    client.put(f"{base}/dm_mosaic", json={"on": None})
    c = store.get(rec, "c01")
    assert "dm_mosaic" not in c and "dm_mosaic_pick" not in c and render.cards_digest(rec, c) == d0  # 恢复默认：和没打码时一样
    assert client.put(f"{base.replace('c01', 'c09')}/dm_mosaic", json={"on": True}).status_code == 404
