"""同一房间前后几个录播文件分场：断流重连并成一场，下播后接着开的另一场（标题变了）分开。"""

import copy
import os
import time
from datetime import datetime

from asoul_cut import stream
from asoul_cut.config import DEFAULTS
from asoul_cut.hook import Hook
from asoul_cut.session import load_json, save_json, work_dir_for


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    return cfg


def _make(tmp_path, rid, dur, title, ended=None):
    """建一个已经出了候选的工作目录；ended 是开始后多少秒下播（接收端记的）。"""
    w = tmp_path / "work" / rid
    w.mkdir(parents=True)
    save_json(w / "meta.json", {"duration": dur, "source": str(tmp_path / f"{rid}.flv"),
                                "record_info": {"roomid": rid.split("-")[0], "name": "乃琳Queen", "title": title}})
    save_json(w / "candidates.json", {"candidates": []})
    if ended is not None:
        t0 = datetime.strptime(rid.split("-", 1)[1], "%Y%m%d-%H%M%S").timestamp()
        save_json(w / stream.STREAM_END, {"at": t0 + ended})


def _ids(cfg):
    return sorted([r.id for r, _ in g] for g in stream.groups(cfg))


def _ids_all(cfg):
    return sorted([r.id for r, _ in g] for g in stream.groups(cfg, all_recs=True))


def test_split_after_stream_ended(tmp_path):
    """22:16 下播、22:20 开「突击」是另一场。"""
    cfg = _cfg(tmp_path)
    _make(tmp_path, "22625027-20261105-205634", 4150, "【3D】四季歌回")  # 到 22:05:44
    _make(tmp_path, "22625027-20261105-220547", 237, "【3D】四季歌回")  # 到 22:09:44
    _make(tmp_path, "22625027-20261105-221000", 412, "【3D】四季歌回", ended=393)  # 22:16:33 下播
    _make(tmp_path, "22625027-20261105-222001", 600, "【突击day6】影之刃零")  # 空了 189 秒
    assert _ids(cfg) == [
        ["22625027-20261105-205634", "22625027-20261105-220547", "22625027-20261105-221000"],
        ["22625027-20261105-222001"]]


def test_split_rules(tmp_path):
    cfg = _cfg(tmp_path)
    # 标题变了、空了 18 秒、没下播：中途改标题又断流重连，还是一场
    _make(tmp_path, "22637261-20260110-120000", 1200, "【突击】先看新三国然后只狼复健！")  # 到 12:20:00
    _make(tmp_path, "22637261-20260110-122018", 600, "【突击】只狼复健！")
    # 标题变了、空了 60 秒、接收端记了下播：换场
    _make(tmp_path, "22632424-20260108-200000", 1200, "【3D】枝江装起来指南", ended=1190)  # 到 20:20:00
    _make(tmp_path, "22632424-20260108-202100", 600, "【突击】研究恋人不行！")
    # 标题变了、空了 200 秒、没开接收端：换场（处理老录播时靠间隔）
    _make(tmp_path, "22625027-20251106-200000", 1200, "【3D】线下后日谈")  # 到 20:20:00
    _make(tmp_path, "22625027-20251106-202320", 600, "【突击】你，可有何话说")
    # 标题没变、下播过、空了 90 秒：技术事故重开，还算一场
    _make(tmp_path, "22634198-20260301-200000", 1200, "【3D】同一场", ended=1195)
    _make(tmp_path, "22634198-20260301-202130", 600, "【3D】同一场")
    # 标题没变、空了 6 分钟：超过 merge_gap_sec（5 分钟），分开
    _make(tmp_path, "22625027-20260527-130000", 600, "【突击】战双")  # 到 13:10:00
    _make(tmp_path, "22625027-20260527-131600", 600, "【突击】战双")
    assert _ids(cfg) == [
        ["22625027-20251106-200000"], ["22625027-20251106-202320"],
        ["22625027-20260527-130000"], ["22625027-20260527-131600"],
        ["22632424-20260108-200000"], ["22632424-20260108-202100"],
        ["22634198-20260301-200000", "22634198-20260301-202130"],
        ["22637261-20260110-120000", "22637261-20260110-122018"]]

    cfg["review"]["title_split_gap_sec"] = 0  # 只看下播：没记下播的 200 秒那对又并回去
    assert ["22625027-20251106-200000", "22625027-20251106-202320"] in _ids(cfg)


def test_lineup_follows_stream(tmp_path):
    """本场成员标完以后录播姬才切出来的文件跟着同一场走；下播后另开的一场不跟。"""
    from asoul_cut import store
    from asoul_cut.session import Recording
    from asoul_cut.voiceprint import lineup_of

    cfg = _cfg(tmp_path)
    ids = ["22625027-20261105-205634", "22625027-20261105-220547", "22625027-20261105-221000",
           "22625027-20261105-222001"]
    _make(tmp_path, ids[0], 4150, "【3D】四季歌回")
    _make(tmp_path, ids[1], 237, "【3D】四季歌回")
    _make(tmp_path, ids[2], 412, "【3D】四季歌回", ended=393)
    _make(tmp_path, ids[3], 600, "【突击day6】影之刃零")
    recs = [Recording.from_work(cfg, tmp_path / "work" / i) for i in ids]
    assert [lineup_of(r) for r in recs] == [[], [], [], []]

    store.set_lineup(recs[0], ["乃琳"])  # 只存进了当时的第一个文件
    assert [lineup_of(r) for r in recs] == [["乃琳"], ["乃琳"], ["乃琳"], []]

    # 自己标了的用自己的；前面都没标的看后面的
    store.set_lineup(recs[3], ["乃琳", "嘉然"])
    assert lineup_of(recs[3]) == ["乃琳", "嘉然"] and lineup_of(recs[2]) == ["乃琳"]
    store.set_lineup(recs[0], [])
    store.set_lineup(recs[2], ["贝拉"])
    assert [lineup_of(r) for r in recs[:3]] == [["贝拉"], ["贝拉"], ["贝拉"]]
    for r in recs[:3]:  # 整场改成「不限」（审核页面、命令行都是整场一起改）
        store.set_lineup(r, [])
    assert [lineup_of(r) for r in recs[:3]] == [[], [], []]


def _event(typ, eid, **data):
    return {"EventType": typ, "EventId": eid,
            "EventData": {"RoomId": 22625027, "Name": "乃琳Queen", "Title": "测试", "SessionId": "s"} | data}


class _Runner:
    def submit(self, src, reason):
        return {"state": "queued"}


def test_hook_records_stream_end(tmp_path):
    cfg = _cfg(tmp_path)
    hook = Hook(cfg, _Runner(), log=lambda s: None)
    rel = "22625027-乃琳Queen/录制-22625027-20261105-221000-960-【3D】四季歌回.flv"
    src = (tmp_path / "rec" / rel).resolve()
    hook.handle(_event("FileOpening", "e1", RelativePath=rel))
    work = work_dir_for(cfg, src)
    work.mkdir(parents=True)  # follow 建的
    before = time.time()
    assert "记到 22625027-20261105-221000" in hook.handle(_event("StreamEnded", "e2"))
    got = load_json(work / stream.STREAM_END)
    assert got["at"] >= before and got["title"] == "测试"

    # 接收端中途重启过（不知道正在录哪个）：记到这个房间最近开始的工作目录；别的房间、还没开始的不算
    (work / stream.STREAM_END).unlink()
    root = tmp_path / "work"
    (root / "22625027-20261101-175800").mkdir()
    (root / "22637261-20261105-221500").mkdir()
    (root / "22625027-29991231-000000").mkdir()
    hook = Hook(cfg, _Runner(), log=lambda s: None)
    assert "记到 22625027-20261105-221000" in hook.handle(_event("StreamEnded", "e3"))
    assert (work / stream.STREAM_END).exists()

    # 这个房间一个工作目录都没有：只记日志
    assert Hook(cfg, _Runner(), log=lambda s: None).handle(_event("StreamEnded", "e4", RoomId=1)) == "已记录"


# ---------- 中间没处理的录播把前后接上 ----------

BELLA = "【突击】战双·流光抛诸寰宇"


def _raw(tmp_path, hms, dur, title=BELLA, room="22632424", day="20261114", recording=False):
    """录播姬目录里的一个录播（不建工作目录）：文件名按录播姬默认格式，修改时间 = 录完的时间。返回录播编号。"""
    rid = f"{room}-{day}-{hms}"
    d = tmp_path / "rec" / f"{room}-贝拉kira"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"录制-{rid}-123-{title}.flv"
    f.write_bytes(b"FLV")
    t0 = datetime.strptime(f"{day}{hms}", "%Y%m%d%H%M%S").timestamp()
    end = time.time() if recording else t0 + dur
    os.utime(f, (end, end))
    return rid


def test_unprocessed_parts_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(stream, "SCAN_TTL", 0)  # 测试里文件会变，不用缓存
    cfg = _cfg(tmp_path)
    hms = ["095159", "100159", "101159", "102159", "103159", "104159", "105159", "110159"]
    ids = [_raw(tmp_path, h, 600) for h in hms]
    for i in (0, 3, 4, 7):  # 处理过、出了候选的
        _make(tmp_path, ids[i], 600, BELLA)
    # 跟完了却没转写结果（没有 candidates.json，live.json 是 done）：不列，但在时间线上
    w = tmp_path / "work" / ids[5]
    w.mkdir(parents=True)
    save_json(w / "meta.json", {"duration": 600, "source": str(tmp_path / "x.flv"),
                                "record_info": {"roomid": "22632424", "title": BELLA}})
    save_json(w / "live.json", {"status": "done"})

    assert _ids(cfg) == [[ids[0], ids[3], ids[4], ids[7]]]  # 一场，不再拆成三条
    others = stream.others_of(cfg, ids[3])
    assert [(p.rid, p.state()) for p in others] == [
        (ids[1], "raw"), (ids[2], "raw"), (ids[5], "partial"), (ids[6], "raw")]
    # all_recs（存储空间、本场成员）：处理过的都列，没处理的接前后
    assert _ids_all(cfg) == [[ids[0], ids[3], ids[4], ids[5], ids[7]]]
    assert [p.rid for p in stream.others_of(cfg, ids[0], all_recs=True)] == [ids[1], ids[2], ids[6]]

    # 没配录播姬目录：还是只看工作目录，中间空着就拆开（和以前一样）
    cfg["hook"]["recorder_dir"] = ""
    assert _ids(cfg) == [[ids[0]], [ids[3], ids[4]], [ids[7]]]


def test_unprocessed_parts_keep_stream_rules(tmp_path, monkeypatch):
    """接上前后的录播也照换场的规则：空了 5 分钟以上、标题变了又下播过的，不接。"""
    monkeypatch.setattr(stream, "SCAN_TTL", 0)
    cfg = _cfg(tmp_path)
    a = _raw(tmp_path, "200000", 600)
    b = _raw(tmp_path, "201000", 600)  # 没处理
    c = _raw(tmp_path, "202000", 600)
    d = _raw(tmp_path, "204000", 600)  # 空了 10 分钟：另一场
    e = _raw(tmp_path, "205000", 600, title="【3D】另一场")  # 没处理、标题变了
    f = _raw(tmp_path, "210000", 600, title="【3D】另一场")
    for x in (a, c, d, f):
        _make(tmp_path, x, 600, BELLA if x != f else "【3D】另一场")
    assert _ids(cfg) == [[a, c], [d, f]]  # 标题变了、没记下播、空不到 3 分钟：中途改标题，还是一场
    # d 录着的时候（20:49:30）接收端记了下播：没处理的 e 开始是新的一场
    save_json(tmp_path / "work" / d / stream.STREAM_END, {"at": datetime.strptime("20261114204930", "%Y%m%d%H%M%S").timestamp()})
    assert _ids(cfg) == [[a, c], [d], [f]]
    assert [p.rid for p in stream.others_of(cfg, a)] == [b]
    assert [p.rid for p in stream.others_of(cfg, f)] == [e]


def test_unprocessed_parts_recording(tmp_path, monkeypatch):
    """录播姬正在写、接收端还没跟上的：state 是 recording（页面上不让「处理」）。"""
    monkeypatch.setattr(stream, "SCAN_TTL", 0)
    cfg = _cfg(tmp_path)
    a = _raw(tmp_path, "200000", 600, day="20261101")
    _make(tmp_path, a, 600, BELLA)
    b = _raw(tmp_path, "201000", 0, day="20261101", recording=True)  # 修改时间是现在：还在写
    [p] = stream.others_of(cfg, a)
    assert p.rid == b and p.state() == "recording"
    v = p.view()
    assert v["name"] == f"录制-{b}-123-{BELLA}.flv" and v["state"] == "recording" and v["start"] < v["end"]


def test_api_unprocessed_and_fill(tmp_path, monkeypatch):
    """审核页面：场次下拉框里同一场是一条、写着几个文件没处理；「处理这几个」把没处理的排进处理录播，还在录的跳过。"""
    from fastapi.testclient import TestClient

    from asoul_cut import media, pipeline
    from asoul_cut.review import server

    monkeypatch.setattr(stream, "SCAN_TTL", 0)
    cfg = _cfg(tmp_path)
    ids = [_raw(tmp_path, h, 600, day="20261101") for h in ("200000", "201000", "202000", "203000")]
    for i in (0, 2):
        _make(tmp_path, ids[i], 600, BELLA)
    late = _raw(tmp_path, "204000", 0, day="20261101", recording=True)  # 录播姬还在写的
    client = TestClient(server.create_app(cfg))

    [row] = client.get("/api/recs").json()
    assert row["id"] == ids[0] and row["files"] == 2 and row["unprocessed"] == 2  # ids[1]、ids[3]；还在录的不算
    d = client.get(f"/api/streams/{ids[2]}").json()
    assert [(x["rid"], x["state"], x["offset"]) for x in d["unprocessed"]] == [
        (ids[1], "raw", 600), (ids[3], "raw", 1800), (late, "recording", 2400)]

    seen = []
    monkeypatch.setattr(media, "probe", lambda cfg, src: {"duration": 600.0, "width": 1920, "height": 1080})
    monkeypatch.setattr(pipeline, "prepare", lambda r, log=print, style=None, clip=False: seen.append((r.id, style)))
    monkeypatch.setattr("asoul_cut.modules.missing", lambda cfg, cmd: [])
    j = client.post(f"/api/streams/{ids[0]}/fill", json={"dry_run": True}).json()
    assert j["queued"] == [] and len(j["todo"]) == 2 and [x["why"][:6] for x in j["skipped"]] == ["录播姬还在写"]
    assert not (tmp_path / "work" / ids[1]).exists()  # 只是看看：没建工作目录
    j = client.post(f"/api/streams/{ids[0]}/fill", json={}).json()
    assert len(j["queued"]) == 2
    for _ in range(100):
        if len(seen) == 2:
            break
        time.sleep(0.05)
    from asoul_cut import styles

    # 和这场处理过的用同一个风格（这里是设置里的默认）
    assert sorted(seen) == [(ids[1], styles.default_ref(cfg)), (ids[3], styles.default_ref(cfg))]
    assert client.post(f"/api/streams/{ids[0]}/fill", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
