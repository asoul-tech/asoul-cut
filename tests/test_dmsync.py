
from __future__ import annotations

import copy
import json
import random
from datetime import datetime, timedelta, timezone

import pytest
from test_watch import AHDR, VHDR, mk

from asoul_cut import dmsync, dmtime
from asoul_cut.cli import main
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, load_json, save_json

START = 1_800_000_000.0
TZ = timezone(timedelta(hours=8))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _rec(tmp_path, rid, segs, events=None, dur=3000.0, start=START) -> Recording:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    src = tmp_path / f"录制-{rid.split('-')[0]}-{rid.split('-', 1)[1]}-000-测试.flv"
    src.write_bytes(b"")
    work = tmp_path / "work" / rid
    work.mkdir(parents=True)
    rec = Recording(src=src, work=work, cfg=cfg)
    save_json(rec.p("meta.json"), {"duration": dur, "source": str(src),
                                   "record_info": {"roomid": rid.split("-")[0], "start_time": datetime.fromtimestamp(start, TZ).isoformat(),
                                                   "title": "测试", "name": "测试"}})
    save_json(rec.p("transcript.json"), {"segments": segs})
    save_json(rec.p("danmaku.json"), events or [])
    return rec


def test_dm_steps_override(tmp_path):
    """存了 dm_steps.json 就只用它（没有 .txt 也行）；删了回到原来；lost 也按它。"""
    rec = _rec(tmp_path, "22637261-20261212-200406", [])
    assert dmtime.get(rec) is None
    save_json(rec.p(dmtime.STEPS), {"how": "联动对齐", "pieces": [{"v0": 0, "v1": 600, "lag": 0}, {"v0": 600, "v1": None, "lag": 48.0}]})
    m = dmtime.get(rec)
    assert m is not None and m.lag_at(100) == 0 and m.lag_at(700) == 48.0
    assert dmtime.lost(rec, 700)[0] == 48.0
    evs = dmtime.fix_events(rec, [{"t": 100.0, "k": "dm", "x": "a"}, {"t": 700.0, "k": "dm", "x": "b"}, {"t": 620.0, "k": "dm", "x": "缺的"}])
    assert [(e["x"], e["t"]) for e in evs] == [("a", 100.0), ("b", 652.0)]  # 缺的那 48 秒里发的普通弹幕不要
    assert dmsync.clear(rec) and dmtime.get(rec) is None


def test_steps_and_base():
    """找台阶：零星对错的点不算台阶；开头正常拿开头当零点，开头就已经缺了按正常水平算。"""
    rnd = random.Random(1)
    pts = [(v, (0.0 if v < 600 else 48.0 if v < 1500 else 96.0) + rnd.uniform(-1, 1)) for v in range(0, 2400, 7)]
    pts += [(333.0, 400.0), (1777.0, -50.0)]  # 对错的
    st = dmsync._finish(dmsync.steps(pts, 5, 4, "x"))
    assert [round(p["lag"]) for p in st] == [0, 48, 96]
    assert abs(st[1]["v0"] - 600) < 8 and abs(st[2]["v0"] - 1500) < 8 and st[0]["v1"] == st[1]["v0"] and st[-1]["v1"] is None
    shifted = [(v, d + 30) for v, d in pts]  # 开头就已经晚了 30 秒：零点按正常（0），不拿开头
    assert [round(p["lag"]) for p in dmsync._finish(dmsync.steps(shifted, 5, 4, "x"))] == [30, 78, 126]
    near = [(v, d + 8) for v, d in pts]  # 开头 8 秒（在正常范围里）：开头算 0
    assert [round(p["lag"]) for p in dmsync._finish(dmsync.steps(near, 5, 4, "x"))] == [0, 48, 96]
    assert dmsync.steps(pts[:2], 5, 4, "x") == []


def _wall(v, cuts):
    """画面第 v 秒是开录后真实时间第几秒：cuts = [(画面时间, 缺了几秒)]。"""
    return v + sum(g for at, g in cuts if v >= at)


def test_ref_points(tmp_path):
    """联动：同一句话两边都有，这边 600、1500 秒处各缺了 48 秒；对出来的台阶和缺的一样（别人那边自己 .txt 记过断点的先挪回来）。"""
    cuts = [(600.0, 48.0), (1500.0, 48.0)]
    lines = [f"这是第{i}句一起说的长句子" for i in range(400)]
    mine = [{"s": float(v), "e": v + 3.0, "t": lines[i]} for i, v in enumerate(range(0, 2400, 6))]
    other = [{"s": _wall(float(v), cuts), "e": _wall(float(v), cuts) + 3.0, "t": lines[i]} for i, v in enumerate(range(0, 2400, 6))]
    me = _rec(tmp_path, "22637261-20261212-200406", mine)
    ref = _rec(tmp_path, "22625027-20261212-200406", other)
    pieces, how, n = dmsync.measure(me, [ref])
    assert how == "联动对齐" and n == 400
    assert [round(p["lag"]) for p in pieces] == [0, 48, 96]
    assert abs(pieces[1]["v0"] - 600) <= 6 and abs(pieces[2]["v0"] - 1500) <= 6


def test_vocab(tmp_path):
    """单播：每句台词有个少见的词，观众 5 秒后在弹幕里说到它（按真实时间记），另有一堆「哈哈」；画面 1500 秒处缺了 60 秒。
    量出来两段、差 60 秒，台阶细找到 1500 秒附近。"""
    rnd = random.Random(7)
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3000)]
    cuts = [(1500.0, 60.0)]
    segs, evs = [], []
    for v in range(0, 3000, 5):
        w = "".join(rnd.sample(pool, 4))
        segs.append({"s": float(v), "e": v + 3.0, "t": f"我们来看{w}这个"})
        for k in range(2):
            evs.append({"t": _wall(v, cuts) + 5.0 + rnd.uniform(0, 4), "k": "dm", "x": f"{w[k * 2:k * 2 + 2]}！", "u": "a"})
    evs += [{"t": float(t), "k": "dm", "x": "哈哈哈", "u": "b"} for t in range(0, 3060, 1)]
    evs.sort(key=lambda e: e["t"])
    rec = _rec(tmp_path, "22637261-20261127-115110", segs, evs)
    pieces, how, n = dmsync.measure(rec)
    assert how == "台词和弹幕对词" and n > 10
    assert [round(p["lag"] / 5) * 5 for p in pieces] == [0, 60]
    assert abs(pieces[1]["v0"] - 1500) <= 20


def test_cli(tmp_path, capsys):
    """asoul-cut dmsync：先列出来不存，--save 存进 dm_steps.json，--clear 删掉。"""
    cuts = [(600.0, 48.0)]
    lines = [f"这是第{i}句一起说的长句子" for i in range(200)]
    me = _rec(tmp_path, "22637261-20261212-200406", [{"s": float(v), "e": v + 3.0, "t": lines[i]} for i, v in enumerate(range(0, 1200, 6))])
    _rec(tmp_path, "22625027-20261212-200406",
         [{"s": _wall(float(v), cuts), "e": _wall(float(v), cuts) + 3.0, "t": lines[i]} for i, v in enumerate(range(0, 1200, 6))])
    cfgp = tmp_path / "cfg.toml"
    cfgp.write_text(f'[paths]\nwork_dir = "{(tmp_path / "work").as_posix()}"\n', encoding="utf-8")
    base = ["--config", str(cfgp), "dmsync", me.id, "--ref", "22625027-20261212-200406"]
    main(base)
    out = capsys.readouterr().out
    assert "联动对齐" in out and "+48.0 秒" in out and "--save" in out and not me.has(dmtime.STEPS)
    main([*base, "--save"])
    d = load_json(me.p(dmtime.STEPS))
    assert d["how"] == "联动对齐" and d["refs"] == ["22625027-20261212-200406"] and [round(p["lag"]) for p in d["pieces"]] == [0, 48]
    main(["--config", str(cfgp), "dmsync", me.id, "--clear"])
    assert not me.has(dmtime.STEPS)
    with pytest.raises(SystemExit):
        main(["--config", str(cfgp), "dmsync", "没有这个"])
