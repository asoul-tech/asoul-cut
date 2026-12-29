"""存储空间：每场占多少、清掉能重新生成的预览 / 成片 / 转写音频，审核结果、标题、字幕、封面都不动。"""

import copy

import pytest

from asoul_cut import render, storage, store
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, load_json, save_json


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    return cfg


def _put(p, n: int):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)


def _make(tmp_path, rid, src=True, legacy=False):
    """一个出过片的录播工作目录：c01 有出片记录（o1 字幕版、o2 无字幕版），c02 是老候选（没有 outputs，按文件算出片记录）。"""
    w = tmp_path / "work" / rid
    w.mkdir(parents=True)
    flv = tmp_path / "rec" / f"{rid}.flv"
    if src:
        _put(flv, 10)
    save_json(w / "meta.json", {"duration": 600, "source": str(flv), "width": 1920, "height": 1080,
                                "record_info": {"roomid": rid.split("-")[0], "name": "乃琳Queen", "title": "【3D】测试"}})
    c1 = {"id": "c01", "start": 10, "end": 40, "status": "approved", "chosen_title": "【乃琳】标题",
          "preview": {"file": "previews/c01.mp4", "offset": 0, "duration": 60},
          "outputs": [{"id": "o1", "n": 1, "version": "sub", "file": "clips/c01/clip.mp4", "at": 1},
                      {"id": "o2", "n": 2, "version": "nosub", "file": "clips/c01/clip_nosub.mp4", "at": 2}], "out_seq": 2}
    c2 = {"id": "c02", "start": 100, "end": 130, "status": "approved",
          "renders": {"sub": {"at": 5, "subs": "abc"}}}
    save_json(w / "candidates.json", {"candidates": [c1, c2]})
    save_json(w / "transcript.json", {"segments": []})
    _put(w / "audio.wav", 3000)
    _put(w / "previews" / "c01.mp4", 1000)
    _put(w / "previews" / "c01_cut.mp4", 500)
    _put(w / "previews" / "c02.mp4", 1000)
    for name, n in (("clip.mp4", 2000), ("clip_nosub.mp4", 1500), ("clip.ass", 7), ("clip.srt", 5), ("cover.jpg", 30),
                    ("draft.ass", 9), ("titles.json", 4), ("info.json", 4)):
        _put(w / "clips" / "c01" / name, n)
    _put(w / "clips" / "c01" / "cover_frames" / "k1.jpg", 20)
    _put(w / "clips" / "c02" / "clip.mp4", 800)
    _put(w / "clips" / "c02" / "clip.srt", 5)
    return w


def test_kind_of():
    assert storage.kind_of(("previews", "c01.mp4")) == "previews"
    assert storage.kind_of(("previews", "c01_cut.mp4")) == "previews"
    assert storage.kind_of(("audio.wav",)) == "audio"
    assert storage.kind_of(("clips", "c01", "clip_3.mp4")) == "clips"
    for keep in (("candidates.json",), ("transcript.json",), ("clips", "c01", "clip.ass"), ("clips", "c01", "cover.jpg"),
                 ("clips", "c01", "cover_frames", "k1.jpg"), ("clips", "c01", "draft.ass"), ("audio.tmp.wav",)):
        assert storage.kind_of(keep) == "other", keep


def test_streams_sizes(tmp_path):
    cfg = _cfg(tmp_path)
    _make(tmp_path, "22625027-20261105-205634")
    d = storage.streams(cfg)
    assert len(d["streams"]) == 1
    x = d["streams"][0]
    assert x["bytes"]["previews"] == 2500 and x["bytes"]["clips"] == 2000 + 1500 + 800 and x["bytes"]["audio"] == 3000
    assert x["cleanable"] == 2500 + 4300 + 3000 and x["total"] > x["cleanable"]
    assert x["src_ok"] and not x["live"] and x["cands"] == 2 and x["approved"] == 2
    assert d["totals"]["previews"] == 2500 and d["disk"]


def test_clean_keeps_decisions(tmp_path):
    cfg = _cfg(tmp_path)
    w = _make(tmp_path, "22625027-20261105-205634")
    before = load_json(w / "candidates.json")
    dry = storage.clean(cfg, ["22625027-20261105-205634"], ["previews", "clips", "audio"], dry_run=True)
    assert dry["files"] == 3 + 3 + 1 and dry["bytes"] == 2500 + 4300 + 3000
    assert (w / "audio.wav").exists() and (w / "clips" / "c01" / "clip.mp4").exists()  # 只是看看，没删
    assert load_json(w / "candidates.json") == before

    res = storage.clean(cfg, ["22625027-20261105-205634"], ["previews", "clips", "audio"])
    assert res["files"] == 7 and res["bytes"] == 9800 and not res["skipped"]
    assert not list((w / "previews").glob("*.mp4")) and not (w / "audio.wav").exists()
    assert not list((w / "clips").rglob("*.mp4"))
    for keep in ("candidates.json", "transcript.json", "clips/c01/clip.ass", "clips/c01/clip.srt", "clips/c01/cover.jpg",
                 "clips/c01/draft.ass", "clips/c01/titles.json", "clips/c01/info.json", "clips/c01/cover_frames/k1.jpg",
                 "clips/c02/clip.srt"):
        assert (w / keep).exists(), keep
    rec = Recording.from_work(cfg, w)
    c1, c2 = store.get(rec, "c01"), store.get(rec, "c02")
    assert c1["status"] == "approved" and c1["chosen_title"] == "【乃琳】标题"
    assert [o["id"] for o in c1["outputs"]] == ["o1", "o2"] and all(o.get("cleaned") for o in c1["outputs"])
    # 老候选：出片记录原来是按文件补出来的，清之前先写进候选，文件没了记录还在
    assert [o["id"] for o in c2["outputs"]] == ["sub"] and c2["outputs"][0]["cleaned"] and c2["out_seq"] == 1
    rows = render.output_rows(rec, c1)
    assert [r["exists"] for r in rows] == [False, False]
    assert render.resolve_output(rec, c1) is None  # 要用就得重新出片
    # 重新出片另记一条（名字不和清掉的那条撞）
    n, name = render._next_name(rec, c1, "sub", render.outputs(rec, c1))
    assert n == 3 and name == "clip_3"
    assert storage.lazy_previews(rec)
    h = storage.history(w)
    assert h[-1]["files"] == 7 and h[-1]["kinds"] == ["previews", "clips", "audio"]


def test_clean_only_some_kinds(tmp_path):
    cfg = _cfg(tmp_path)
    w = _make(tmp_path, "22625027-20261105-205634")
    res = storage.clean(cfg, ["22625027-20261105-205634"], ["previews"])
    assert res["files"] == 3 and (w / "audio.wav").exists() and (w / "clips" / "c01" / "clip.mp4").exists()
    rec = Recording.from_work(cfg, w)
    assert "outputs" not in store.get(rec, "c02")  # 没清成片就不碰出片记录
    with pytest.raises(ValueError):
        storage.clean(cfg, ["22625027-20261105-205634"], ["candidates"])


def test_skip_missing_src_live_busy(tmp_path):
    cfg = _cfg(tmp_path)
    w1 = _make(tmp_path, "22625027-20261101-200000", src=False)
    w2 = _make(tmp_path, "22637261-20261102-200000")
    save_json(w2 / "live.json", {"status": "running"})
    w3 = _make(tmp_path, "22632424-20261103-200000")
    ids = ["22625027-20261101-200000", "22637261-20261102-200000", "22632424-20261103-200000", "nope"]
    busy = lambda rids: "有「出片」任务在排队或在做，等它做完再清" if "22632424-20261103-200000" in rids else ""
    res = storage.clean(cfg, ids, ["previews", "clips", "audio"], busy=busy)
    why = {x["id"]: x["why"] for x in res["skipped"]}
    assert "录播文件不在了" in why["22625027-20261101-200000"]
    assert "正在跟直播" in why["22637261-20261102-200000"]
    assert "出片" in why["22632424-20261103-200000"]
    assert "没有这场" in why["nope"]
    assert res["files"] == 0
    for w in (w1, w2, w3):
        assert (w / "audio.wav").exists()
    res = storage.clean(cfg, ["22625027-20261101-200000"], ["previews"], missing_src=True)
    assert res["files"] == 3 and not res["skipped"]


def test_multi_file_stream(tmp_path):
    """断流重连的几个录播文件算一场，一起清。"""
    cfg = _cfg(tmp_path)
    w1 = _make(tmp_path, "22625027-20261105-205634")
    save_json(w1 / "meta.json", {**load_json(w1 / "meta.json"), "duration": 4150})  # 到 22:05:44，3 秒后接着录
    _make(tmp_path, "22625027-20261105-220547")
    d = storage.streams(cfg)
    assert len(d["streams"]) == 1 and d["streams"][0]["files"] == 2
    res = storage.clean(cfg, ["22625027-20261105-220547"], ["audio"])  # 写这场里任意一个文件的编号都行
    assert res["files"] == 2 and res["streams"][0]["id"] == "22625027-20261105-205634"


def test_api_and_lazy_previews(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from asoul_cut.review import server

    cfg = _cfg(tmp_path)
    w = _make(tmp_path, "22625027-20261105-205634")
    client = TestClient(server.create_app(cfg))
    d = client.get("/api/storage").json()
    assert d["streams"][0]["id"] == "22625027-20261105-205634" and [k["key"] for k in d["kinds"]] == ["previews", "clips", "audio"]
    assert client.get("/storage").status_code == 200
    r = client.post("/api/storage/clean", json={"ids": ["22625027-20261105-205634"], "kinds": ["previews"], "dry_run": True})
    assert r.json()["files"] == 3 and (w / "previews" / "c01.mp4").exists()
    r = client.post("/api/storage/clean", json={"ids": ["22625027-20261105-205634"], "kinds": ["previews"]})
    assert r.json()["bytes"] == 2500
    assert client.post("/api/storage/clean", json={"ids": ["x"], "kinds": []}).status_code == 400
    assert client.post("/api/storage/clean", json={"ids": ["x"], "kinds": ["previews"]},
                       headers={"Origin": "https://evil.example"}).status_code == 403

    # 清过预览：打开这场不再整场补，只补页面上点开的那条
    made = []

    def fake_preview(rec, c, force=False):
        made.append(c["id"])
        return {"file": f"previews/{c['id']}.mp4", "offset": 0, "duration": 200}

    monkeypatch.setattr(server, "AUTO_PREVIEW", True)
    monkeypatch.setattr(server.render, "render_preview", fake_preview)
    client.get("/api/streams/22625027-20261105-205634")
    st = client.get("/api/recs/22625027-20261105-205634/previews").json()
    assert set(st["missing"]) == {"c01", "c02"} and st["state"] is None
    client.get("/api/recs/22625027-20261105-205634/previews?cid=c02")
    import time

    for _ in range(50):
        if made:
            break
        time.sleep(0.05)
    assert made == ["c02"]


# ---------- 删除整场（挪进回收站）、恢复、彻底删除 ----------


def test_trash_restore_purge(tmp_path):
    cfg = _cfg(tmp_path)
    w1 = _make(tmp_path, "22625027-20261105-205634")
    save_json(w1 / "meta.json", {**load_json(w1 / "meta.json"), "duration": 4150})
    w2 = _make(tmp_path, "22625027-20261105-220547")  # 和 w1 是同一场（断流重连）
    w3 = _make(tmp_path, "22637261-20261102-200000")
    loose = tmp_path / "work" / "22632424-20261114-100159"  # 接收端只写了 closed.json、没处理过的
    loose.mkdir()
    save_json(loose / "closed.json", {"file_size": 1})

    res = storage.trash(cfg, ["22625027-20261105-220547"], dry_run=True)  # 写这场里任意一个文件的编号
    assert res["dry_run"] and res["streams"][0]["files"] == 2 and w1.exists() and w2.exists()
    res = storage.trash(cfg, ["22625027-20261105-220547", loose.name, "nope"])
    assert [x["id"] for x in res["streams"]] == ["22625027-20261105-205634", loose.name]
    assert [x["why"] for x in res["skipped"]] == ["没有这场"]
    assert not w1.exists() and not w2.exists() and not loose.exists() and w3.exists()
    root = storage.trash_root(cfg)
    assert root == tmp_path / "work_trash"
    items = storage.trash_list(cfg)
    one = next(x for x in items if x["id"] == "22625027-20261105-205634")
    assert one["files"] == 2 and one["cands"] == 4 and one["approved"] == 4 and one["title"] == "【3D】测试" and one["bytes"] > 0
    assert (root / one["key"] / "22625027-20261105-205634" / "candidates.json").exists()  # 审核结果跟着走
    d = storage.streams(cfg)
    assert [x["id"] for x in d["streams"]] == ["22637261-20261102-200000"] and len(d["trash"]) == 2

    # 恢复：原样挪回来；删了以后又处理过（工作目录里有同名的）的不覆盖、留在回收站
    w2.mkdir()
    save_json(w2 / "meta.json", {"duration": 1, "source": "x"})
    got = storage.restore(cfg, one["key"])
    assert got == {"restored": ["22625027-20261105-205634"], "conflicts": ["22625027-20261105-220547"], "left": 1}
    assert (w1 / "candidates.json").exists() and load_json(w2 / "meta.json")["duration"] == 1
    with pytest.raises(ValueError):
        storage.restore(cfg, "../work")

    # 彻底删除
    res = storage.purge(cfg, [one["key"]])
    assert res["removed"] == 1 and not (root / one["key"]).exists()
    res = storage.purge(cfg, everything=True)
    assert res["removed"] == 1 and storage.trash_list(cfg) == []


def test_trash_skips_live_busy_and_locked(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    w1 = _make(tmp_path, "22637261-20261102-200000")
    save_json(w1 / "live.json", {"status": "running"})
    _make(tmp_path, "22632424-20261103-200000")
    busy = lambda rids: "有「出片」任务在排队或在做，等它做完再清" if "22632424-20261103-200000" in rids else ""
    res = storage.trash(cfg, ["22637261-20261102-200000", "22632424-20261103-200000"], busy=busy)
    assert not res["streams"] and sorted(x["why"][:6] for x in res["skipped"]) == ["有「出片」任", "正在跟直播："]

    # 一场两个文件，第二个挪不动（有文件被占用）：第一个挪回去，整场不动
    a = _make(tmp_path, "22625027-20261105-205634")
    save_json(a / "meta.json", {**load_json(a / "meta.json"), "duration": 4150})
    b = _make(tmp_path, "22625027-20261105-220547")
    real = storage.os.replace

    def flaky(src, dst):
        if str(src) == str(b):
            raise PermissionError(5, "拒绝访问。")
        return real(src, dst)

    monkeypatch.setattr(storage.os, "replace", flaky)
    res = storage.trash(cfg, ["22625027-20261105-205634"])
    assert not res["streams"] and "正被占用" in res["skipped"][0]["why"]
    assert a.exists() and b.exists() and storage.trash_list(cfg) == []


def test_trash_api(tmp_path):
    from fastapi.testclient import TestClient

    from asoul_cut.review import server

    cfg = _cfg(tmp_path)
    w = _make(tmp_path, "22625027-20261105-205634")
    client = TestClient(server.create_app(cfg))
    assert client.post("/api/storage/trash", json={"ids": [w.name]}, headers={"Origin": "https://evil.example"}).status_code == 403
    r = client.post("/api/storage/trash", json={"ids": [w.name]}).json()
    assert r["streams"][0]["key"] and not w.exists()
    assert client.get("/api/recs").json() == []  # 场次下拉框里没了
    d = client.get("/api/storage").json()
    assert d["streams"] == [] and d["trash"][0]["id"] == w.name and d["trash_root"].endswith("work_trash")
    key = d["trash"][0]["key"]
    r = client.post("/api/storage/restore", json={"keys": [key, "nope"]}).json()["results"]
    assert r[0]["restored"] == [w.name] and "没有" in r[1]["error"] and w.exists()
    assert [x["id"] for x in client.get("/api/recs").json()] == [w.name]
    client.post("/api/storage/trash", json={"ids": [w.name]})
    assert client.post("/api/storage/purge", json={}).status_code == 400
    assert client.post("/api/storage/purge", json={"all": True}).json()["removed"] == 1
    assert client.get("/api/storage").json()["trash"] == []
