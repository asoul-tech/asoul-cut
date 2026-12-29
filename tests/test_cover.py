"""封面：出封面时留下候选画面、只改封面字不重新抽帧、审核页面换画面 / 按现在的封面字重画（不调模型、
不重新出片）、老封面从 frames/ 补候选画面、叠加图。抽帧换成假的（不跑 ffmpeg），看图模型关掉。"""

from fastapi.testclient import TestClient
from PIL import Image
from test_cut import R2, _cfg, _rec

from asoul_cut import cover, store
from asoul_cut.review.server import create_app

CAND = {"id": "c01", "start": 10.0, "end": 40.0, "status": "approved"}


def _frames(rec, c, n=8):
    """假的抽帧：frames/ 下 n 张不同的图（条纹粗细不一样，清晰度得分不同），返回 [(图, 成片里的秒)]。"""
    d = rec.p("clips", c["id"], "frames")
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for i in range(n):
        im = Image.new("RGB", (320, 180), (40 + 20 * i, 90, 140))
        for x in range(0, 320, 4 + i):
            for y in range(180):
                im.putpixel((x, y), (250, 250, 250))
        f = d / f"f0_{i + 1:03d}.jpg"
        im.save(f)
        out.append((f, 1.0 + 3.5 * i))
    return out


def _setup(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["cover"]["use_vlm"] = False
    rec = _rec(tmp_path, cfg, cands=[dict(CAND)])
    calls = []

    def fake_sample(rec, c):
        calls.append(c["id"])
        return _frames(rec, c)

    monkeypatch.setattr(cover, "sample_frames", fake_sample)
    return cfg, rec, calls


def test_choices_kept_and_reused(tmp_path, monkeypatch):
    cfg, rec, calls = _setup(tmp_path, monkeypatch)
    c = store.get(rec, "c01")
    cover.make_cover(rec, c, text="两箱牛奶/办成大事", force=True)
    cv = c["cover"]
    assert len(calls) == 1 and len(cv["choices"]) == cover.CHOICES and cv["pick"] == 0 and cv["text"] == "两箱牛奶/办成大事"
    assert all(rec.p(x["file"]).exists() for x in cv["choices"]) and rec.p(cv["file"]).exists()
    # 只改封面字：不重新抽帧，画面不变
    cover.make_cover(rec, c, text="换了封面字", force=True)
    assert len(calls) == 1 and c["cover"]["text"] == "换了封面字" and c["cover"]["frame"] == cv["frame"]
    # 人在审核页面挑了第 3 张：重新渲染（resample）也不重新挑
    cover.repick(rec, c, pick=2)
    assert c["cover"]["manual"] and c["cover"]["why"] == "人工挑的第 3 张" and c["cover"]["frame"] == "k3.jpg"
    cover.make_cover(rec, c, text="换了封面字", force=True, resample=True)
    assert len(calls) == 1 and c["cover"]["pick"] == 2 and c["cover"]["manual"]
    # 改了起止：以前的画面不是这一段的了，重新抽、人挑的作废
    c["end"] = 50.0
    cover.make_cover(rec, c, text="换了封面字", force=True)
    assert len(calls) == 2 and c["cover"]["pick"] == 0 and "manual" not in c["cover"]
    # 没挑过时重新渲染照样重新抽
    cover.make_cover(rec, c, text="换了封面字", force=True, resample=True)
    assert len(calls) == 3


def test_repick_text_and_errors(tmp_path, monkeypatch):
    cfg, rec, calls = _setup(tmp_path, monkeypatch)
    c = store.get(rec, "c01")
    try:
        cover.repick(rec, c, pick=0)
        raise AssertionError("没出过封面应该报错")
    except ValueError as e:
        assert "先出一次片" in str(e)
    cover.make_cover(rec, c, text="原来的字", force=True)
    before = rec.p(c["cover"]["file"]).read_bytes()
    cv = cover.repick(rec, c, text="按现在的字重画")
    assert cv["text"] == "按现在的字重画" and cv["pick"] == 0 and "manual" not in cv
    assert rec.p(cv["file"]).read_bytes() != before
    try:
        cover.repick(rec, c, pick=cover.CHOICES)
        raise AssertionError("越界应该报错")
    except ValueError as e:
        assert f"只有 {cover.CHOICES} 张" in str(e)
    assert len(calls) == 1  # 重画都不抽帧


def test_legacy_cover_gets_choices(tmp_path, monkeypatch):
    cfg, rec, calls = _setup(tmp_path, monkeypatch)
    c = store.get(rec, "c01")
    frames = _frames(rec, c)
    worst = min(frames, key=lambda f: cover.frame_score(f[0]))[0]  # 老封面用的是得分最低的一张（看图模型挑的）
    cover.compose(rec, worst, "老封面", rec.p("clips", "c01", "cover.jpg"))
    c["cover"] = {"file": "clips/c01/cover.jpg", "frame": worst.name, "why": "VLM: 表情好", "text": "老封面"}
    ch = cover.choices_of(rec, c)
    assert ch[0]["src"] == worst.name and len(ch) == cover.CHOICES
    cv = cover.repick(rec, c, text="新的字")
    assert cv["pick"] == 0 and cv["choices"][0]["src"] == worst.name and cv["why"] == "VLM: 表情好"
    assert calls == []
    # 抽的帧也没了：没有候选画面
    c2 = {"id": "c02", "cover": {"file": "clips/c02/cover.jpg", "frame": "f0_001.jpg"}}
    assert cover.choices_of(rec, c2) == []


def test_overlays(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    frame = tmp_path / "f.jpg"
    Image.new("RGB", (640, 360), (0, 0, 255)).save(frame)
    sticker = tmp_path / "贴纸.png"
    Image.new("RGBA", (100, 100), (255, 0, 0, 255)).save(sticker)
    cfg["cover"]["overlays"] = [{"file": str(sticker), "x": 0.1, "y": 0.2, "w": 0.1},
                                {"file": str(tmp_path / "没有这个.png")}]  # 不存在的跳过
    out = tmp_path / "cover.jpg"
    cover.compose(rec, frame, "", out)
    im = Image.open(out).convert("RGB")
    W, H = im.size
    r, g, b = im.getpixel((int(W * 0.1), int(H * 0.2)))
    assert r > 200 and b < 60  # 贴纸叠上去了
    r, g, b = im.getpixel((int(W * 0.5), int(H * 0.3)))
    assert b > 200 and r < 60  # 别处还是原来的画面


def test_no_member_tag(tmp_path):
    """封面左上角不贴成员名字：嘉然的直播间，左上角还是原来的画面。"""
    from asoul_cut.session import Recording, save_json

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    meta = rec.meta
    meta["record_info"]["name"] = "嘉然今天吃什么"
    save_json(rec.p("meta.json"), meta)
    rec = Recording(src=rec.src, work=rec.work, cfg=cfg)
    frame = tmp_path / "f.jpg"
    Image.new("RGB", (640, 360), (0, 0, 255)).save(frame)
    out = tmp_path / "cover.jpg"
    cover.compose(rec, frame, "", out)
    im = Image.open(out).convert("RGB")
    W, H = im.size
    for x, y in ((0.05, 0.07), (0.08, 0.1)):  # 原来成员标签的位置
        r, g, b = im.getpixel((int(W * x), int(H * y)))
        assert b > 200 and r < 60


def test_cover_api(tmp_path, monkeypatch):
    cfg, rec, calls = _setup(tmp_path, monkeypatch)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}/cands/c01/cover"
    assert client.get(base).json() == {"cover": None, "choices": []}
    assert client.put(base, json={"pick": 1}).status_code == 400  # 还没出过封面
    store.update(rec, "c01", lambda c: cover.make_cover(rec, c, text="封面字", force=True))
    d = client.get(base).json()
    assert len(d["choices"]) == cover.CHOICES and d["cover"]["pick"] == 0
    assert client.get(f"/files/{R2}/{d['choices'][1]['file']}").status_code == 200  # 页面能直接显示候选画面
    d = client.put(base, json={"pick": 1}).json()
    assert d["cover"]["pick"] == 1 and d["cover"]["manual"]
    d = client.put(base, json={"text": " 按现在的字 "}).json()
    assert d["cover"]["text"] == "按现在的字" and d["cover"]["pick"] == 1
    c = store.get(rec, "c01")
    assert c["cover_text"] == "按现在的字" and c["cover"]["pick"] == 1  # 封面字也存下：之后出片不会因为字不一样又重画
    bad = client.put(base, json={"pick": 99})
    assert bad.status_code == 400 and "只有" in bad.json()["detail"]
    # 封面字删光（只剩空格、分行的 / 也算）：存成空的、重画成不带字的；没给 text 的照现在的画，不会又冒出字来
    cand = base.removesuffix("/cover")
    assert client.patch(cand, json={"cover_text": " / "}).json()["cover_text"] == ""
    d = client.put(base, json={"text": " / "}).json()
    assert d["cover"]["text"] == "" and store.get(rec, "c01")["cover_text"] == "" and d["hist"][0]["why"] == "去掉封面字"
    assert client.put(base, json={"pick": 0}).json()["cover"]["text"] == ""
    assert client.put(base, json={"text": "放回来"}).json()["cover"]["text"] == "放回来"
    assert client.put(base, json={"pick": 0}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert calls == ["c01"]


def test_cover_only_before_render(tmp_path, monkeypatch):
    """还没出过片也能「只出封面」：抽帧、挑画面、叠字，不渲染视频；标 pre，
    再按字重画不重新抽帧；出片时沿用这张、去掉 pre；出片前改了起止的重新抽。"""
    from test_versions import _fake_ffmpeg

    from asoul_cut import pipeline, title

    cfg, rec, calls = _setup(tmp_path, monkeypatch)
    client = TestClient(create_app(cfg))
    base = f"/api/recs/{R2}/cands/c01/cover"
    text = "连饼干都咬得我牙疼/八颗蛀牙补牙材料/轮番脱落"
    d = client.put(base, json={"text": text}).json()
    assert d["made"] and d["cover"]["pre"] and d["cover"]["text"] == text and calls == ["c01"]
    c = store.get(rec, "c01")
    assert c["cover_text"] == text and c["cover"]["pre"] and rec.p(c["cover"]["file"]).exists() and not c.get("outputs")
    d = client.put(base, json={"text": "换个字"}).json()
    assert "made" not in d and d["cover"]["pre"] and d["cover"]["text"] == "换个字" and calls == ["c01"]

    _fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(title, "generate", lambda *a, **kw: {"titles": ["【嘉然】标题"], "tags": ["嘉然"], "cover_text": "AI 的字",
                                                           "description": "简介"})
    pipeline.finish_clip(rec, "c01", log=lambda s: None)
    c = store.get(rec, "c01")
    assert "pre" not in c["cover"] and c["cover"]["text"] == "换个字" and calls == ["c01"]  # 沿用，不重新抽帧

    # 封面字删光了、封面还没跟着重画：出片时重画成不带字的，不用默认的 AI 封面字；再出一次不重画
    store.update(rec, "c01", lambda x: x.update(cover_text=""))
    pipeline.finish_clip(rec, "c01", log=lambda s: None)
    c = store.get(rec, "c01")
    assert c["cover"]["text"] == "" and c["cover_text"] == "" and calls == ["c01"]
    # 还没有封面、封面字是空的：「只出封面」也不带字
    store.update(rec, "c01", lambda x: x.update(cover=None))
    d = client.put(base, json={"text": ""}).json()
    assert d["made"] and d["cover"]["text"] == "" and calls == ["c01", "c01"]
    calls.pop()

    # 另一条：只出了封面以后改了起止，出片时重新抽
    store.update(rec, "c01", lambda x: x.update(cover=None))
    client.put(base, json={"text": "字"})
    assert calls == ["c01", "c01"]
    store.update(rec, "c01", lambda x: x.update(end=45.0))
    pipeline.finish_clip(rec, "c01", force=True, log=lambda s: None)
    assert calls == ["c01", "c01", "c01"] and "pre" not in store.get(rec, "c01")["cover"]


def test_three_line_layout(tmp_path):
    """横屏封面最多 3 行；16 个字以内的照旧两行、字号不变；"/" 分的行太多就缩字号、不超出画面。"""
    cfg = _cfg(tmp_path)
    W, H = cfg["cover"]["width"], cfg["cover"]["height"]
    kw = dict(max_w=int(W * 0.9), size=int(H * 0.14), min_size=int(H * 0.06), max_h=int(H * 0.85))
    f, lines = cover._layout("连饼干都咬得我牙疼/八颗蛀牙补牙材料/轮番脱落", cfg, max_lines=3, **kw)
    assert lines == ["连饼干都咬得我牙疼", "八颗蛀牙补牙材料", "轮番脱落"] and f.size == kw["size"]
    f2, l2 = cover._layout("两箱牛奶办成大事真是太好了", cfg, max_lines=3, **kw)
    f3, l3 = cover._layout("两箱牛奶办成大事真是太好了", cfg, max_lines=2, **kw)
    assert len(l2) == 2 and l2 == l3 and f2.size == f3.size == kw["size"]
    f4, l4 = cover._layout("乃琳牙齿竟咬不动饼干咬得牙疼前天又去补牙了八颗蛀牙", cfg, max_lines=3, **kw)
    assert len(l4) == 3 and f4.size == kw["size"]
    f5, l5 = cover._layout("/".join("第几行" for _ in range(8)), cfg, max_lines=3, **kw)
    assert len(l5) == 8 and len(l5) * int(f5.size * cover.LINE_H) <= kw["max_h"] and f5.size < kw["size"]
