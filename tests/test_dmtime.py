"""弹幕时间 → 画面时间。"""

import copy
from datetime import datetime, timedelta, timezone

from asoul_cut import dmtime, sc
from asoul_cut.config import DEFAULTS
from asoul_cut.danmaku import Danmaku
from asoul_cut.session import Recording, save_json

START = 1_800_000_000.0
TZ = timezone(timedelta(hours=8))


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, TZ).isoformat()


def _txt(records) -> str:
    """录播姬 .txt：records = [(视频时间秒, 记录时间 epoch)]。"""
    out = ["﻿此文件内记录了对应的视频文件中可能存在的问题", "mikufans录播姬 2.20.0", ""]
    for v, w in records:
        h, m, s = int(v // 3600), int(v % 3600 // 60), v % 60
        out += ["-----记录开始-----", f"记录时间: {_iso(w)}", f"视频时间: {h:02d}:{m:02d}:{s:06.3f}", "文件位置: 1 字节",
                "收到直播服务器发送的 onMetaData 数据，请检查此位置是否有重复的直播片段或缺少数据。", "-----记录结束-----"]
    return "\n".join(out) + "\n"


def _rec(tmp_path, records, events, segs, dur=3000.0) -> Recording:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    tmp_path.mkdir(parents=True, exist_ok=True)
    src = tmp_path / "录制-22625027-20261115-172217-042-测试.flv"
    src.write_bytes(b"")
    src.with_suffix(".txt").write_text(_txt(records), encoding="utf-8")
    work = tmp_path / "work" / "22625027-20261115-172217"
    work.mkdir(parents=True)
    rec = Recording(src=src, work=work, cfg=cfg)
    save_json(rec.p("meta.json"), {"duration": dur, "source": str(src),
                                   "record_info": {"roomid": "22625027", "start_time": _iso(START), "title": "测试", "name": "乃琳Queen"}})
    save_json(rec.p("danmaku.json"), events)
    save_json(rec.p("transcript.json"), {"segments": segs})
    return rec


def _world(gaps):
    """造一场：画面 1000 秒、2000 秒处各缺了 gaps[i] 秒（真实时间里过去了、画面里没有）。每 10 秒主播说一句「第N句台词啊」，
    观众 8 秒后复读（按真实时间记进 XML）；另外每秒一条普通弹幕。返回 (.txt 记录, 弹幕, 转写)。"""
    def wall_of(v):  # 画面第 v 秒是开录后真实时间第几秒
        return v + sum(g for b, g in zip((1000.0, 2000.0), gaps) if v >= b)
    segs = [{"s": float(v), "e": v + 3.0, "t": f"第{v}句台词啊"} for v in range(0, 3000, 10)]
    evs = [{"t": wall_of(v) + 8.0, "k": "dm", "x": f"第{v}句台词啊", "u": f"u{v}"} for v in range(0, 3000, 10)]
    total = 3000 + sum(gaps)
    evs += [{"t": float(t) + 0.5, "k": "dm", "x": "哈哈", "u": "x"} for t in range(int(total))]
    evs.append({"t": 1000.0 + gaps[0] / 2, "k": "sc", "x": "缺的那几秒里发的 SC", "u": "老板", "v": 30.0, "uid": "9"})
    evs.sort(key=lambda e: e["t"])
    # 录播姬的记录时间比真的晚几秒（重连那一刻；之后服务器补发缓存又追回一点）
    recs = [(1000.0, START + wall_of(1000.0) + 5.0), (2000.0, START + wall_of(2000.0) + 5.0)]
    return recs, evs, segs


def test_file_lags(tmp_path):
    recs, evs, segs = _world((20.0, 18.0))
    rec = _rec(tmp_path, recs, evs, segs)
    assert dmtime.file_lags(rec.src, START) == [(1000.0, 25.0), (2000.0, 43.0)]
    assert dmtime.file_lags(tmp_path / "没有.flv", START) == []


def test_measured_by_echo(tmp_path):
    """复读够多：每段按复读量（20 / 38 秒），不用 .txt 偏大的 25 / 43。"""
    recs, evs, segs = _world((20.0, 18.0))
    rec = _rec(tmp_path, recs, evs, segs)
    m = dmtime.get(rec)
    assert [(p["v0"], p["lag"], p["how"]) for p in m.pieces] == [(0.0, 0.0, "开头"), (1000.0, 20.0, "复读"), (2000.0, 38.0, "复读")]
    assert m.fix(500.0) == (500.0, False) and m.fix(1525.0) == (1505.0, False) and m.fix(2538.0) == (2500.0, False)
    assert m.fix(1010.0) == (1000.0, True)  # 缺的那 20 秒里发的
    assert m.lag_at(1500) == 20.0 and m.lag_at(10) == 0.0
    assert rec.has(dmtime.CACHE)


def test_txt_when_few_echoes(tmp_path):
    """复读不够（只有前两段有）：最后一段按 .txt 的数减掉量过那段「.txt 比量的大多少」。"""
    recs, evs, segs = _world((20.0, 18.0))
    evs = [e for e in evs if not (e["x"].startswith("第") and e["t"] > 2040)]
    rec = _rec(tmp_path, recs, evs, segs)
    m = dmtime.get(rec)
    assert [(p["lag"], p["how"]) for p in m.pieces][2] == (38.0, "断点记录（按量过的段修）")
    # 一处都量不了：用 .txt 的
    rec2 = _rec(tmp_path / "b", recs, [e for e in evs if not e["x"].startswith("第")], segs)
    assert [p["lag"] for p in dmtime.get(rec2).pieces] == [0.0, 25.0, 43.0]


def test_danmaku_heat_and_tail(tmp_path):
    """Danmaku.load 按画面时间算热度；缺的那几秒里的普通弹幕不算，SC 放在断点；文件末尾不再堆一个假高峰。"""
    recs, evs, segs = _world((20.0, 18.0))
    rec = _rec(tmp_path, recs, evs, segs)
    d = Danmaku.load(rec)
    assert d.dm[-1] <= 2 and d.dm[-3:].sum() <= 4  # 原来缺的 38 秒弹幕全塞进最后一秒
    assert all("t_raw" in e for e in d.events)
    scs = [e for e in d.events if e["k"] == "sc"]
    assert scs[0]["t"] == 1000.0 and scs[0]["t_raw"] == 1010.0
    # SC 的 key 按原时间，换算前后认的是同一条
    assert sc.from_events(d.events)[0]["key"] == sc.from_events(evs)[0]["key"] == "1010.000:9"
    # 没有 .txt 的录播原样不动
    (rec.src.with_suffix(".txt")).unlink()
    dmtime._mem.clear()
    assert dmtime.fix_events(rec, evs) is evs


def test_legacy_dm_offset(tmp_path, monkeypatch):
    """之前对着 XML 原时间单独调的弹幕偏移（c150 −102）：出片时加回这里晚的秒数，出来和原来一样；之后改过的不加。"""
    from asoul_cut import danmaku_render as dr

    recs, evs, segs = _world((20.0, 18.0))
    rec = _rec(tmp_path, recs, evs, segs)
    monkeypatch.setattr(dr, "xml_events", lambda x: None)
    c = {"id": "c01", "start": 2500.0, "end": 2520.0, "dm_opts": {"offset": -38.0}}
    pick = lambda got: [d["t"] for d in got if d["text"] == "第2500句台词啊"]  # noqa: E731
    old = pick(dr.collect(rec, c)[0])
    assert old and abs(old[0] - 8.0) < 0.01  # 台词在成片第 0 秒、复读 8 秒后出现：−38 是当时对着原时间调的，出来和原来一样
    c["dm_tfix"] = 1  # 之后在页面上改的：−38 是在换算之后再挪
    assert pick(dr.collect(rec, c)[0]) == []  # 再提前 38 秒就挪出片段了
