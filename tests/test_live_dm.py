"""直播中的弹幕：正在写的 XML 只读新增的、不每次从头解析；整场热度几秒里只算一遍。

几个请求占满浏览器的连接，审核页面一直停在「加载原片…」。"""

import threading
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient
from test_danmaku_render import _d as _el
from test_danmaku_render import _setup

from asoul_cut import danmaku, danmaku_render
from asoul_cut.danmaku import live_events, parse_xml, unfinished
from asoul_cut.review.server import create_app
from asoul_cut.session import save_json

CAND = {"id": "c01", "start": 10.0, "end": 40.0, "status": "pending", "dm_opts": {"offset": 0, "scroll_sec": 8}}


def _d(t, x):
    return ET.tostring(_el(t, x), encoding="unicode").strip()


def _open(rec, els):
    """把录播的弹幕换成还在写的样子（没有结尾的 </i>）。"""
    x = rec.src.with_suffix(".xml")
    x.write_text('<?xml version="1.0" encoding="utf-8"?>\n<i>\n' + "\n".join(els) + "\n", encoding="utf-8")
    rec.p("danmaku.json").unlink(missing_ok=True)
    return x


def _add(x, *els):
    with open(x, "a", encoding="utf-8") as f:
        f.write("".join(e + "\n" for e in els))


def test_live_events_reads_only_new(tmp_path, monkeypatch):
    cfg, rec = _setup(tmp_path, [], [CAND])
    x = _open(rec, [_d(3.0, "三"), _d(1.0, "一")])
    n = []
    real = danmaku.event_from
    monkeypatch.setattr(danmaku, "event_from", lambda el: n.append(1) or real(el))
    a = live_events(x)
    assert [e["x"] for e in a[0]] == ["一", "三"] and a[1] == [1.0, 3.0] and len(n) == 2
    assert live_events(x) is a and len(n) == 2  # 没有新的：同一份，不重读
    _add(x, _d(2.0, "二"))
    b = live_events(x)
    assert [e["x"] for e in b[0]] == ["一", "二", "三"] and b[1] == [1.0, 2.0, 3.0] and len(n) == 3  # 只解析新来的那条
    assert [e["x"] for e in a[0]] == ["一", "三"]  # 之前给出去的不变（别的请求可能正在用）
    with open(x, "a", encoding="utf-8") as f:
        f.write(_d(4.0, "四")[:20])  # 一行写到一半：先不算，写完了再算
    assert live_events(x) is b
    with open(x, "a", encoding="utf-8") as f:
        f.write(_d(4.0, "四")[20:] + "\n")
    assert [e["x"] for e in live_events(x)[0]] == ["一", "二", "三", "四"]
    _open(rec, [_d(9.0, "换了一份")])  # 变短了：从头读
    assert [e["x"] for e in live_events(x)[0]] == ["换了一份"]
    assert live_events(tmp_path / "没有.xml") == ([], [])


def test_live_events_together(tmp_path, monkeypatch):
    """几个请求一起来：只从头读一遍。"""
    cfg, rec = _setup(tmp_path, [], [CAND])
    x = _open(rec, [_d(float(i), str(i)) for i in range(300)])
    n = []
    real = danmaku.event_from
    monkeypatch.setattr(danmaku, "event_from", lambda el: n.append(1) or real(el))
    out = []
    ts = [threading.Thread(target=lambda: out.append(danmaku_render.xml_events(x))) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(n) == 300 and all(o is out[0] for o in out) and len(out[0][0]) == 300


def test_xml_events_live_then_done(tmp_path, monkeypatch):
    """还在写的不整份解析；写完了（有结尾）整份读一遍、之后用缓存，内容一样。"""
    cfg, rec = _setup(tmp_path, [], [CAND])
    x = _open(rec, [_d(12.0, "好好好"), _d(15.0, "哈哈")])
    n = []
    monkeypatch.setattr(danmaku_render, "parse_xml", lambda p, log=print: n.append(1) or parse_xml(p, log))
    assert unfinished(x)
    for i in range(3):
        _add(x, _d(20.0 + i, f"新{i}"))
        assert len(danmaku_render.events(rec)[0]) == 3 + i
    live = danmaku_render.xml_events(x)
    assert not n
    _add(x, "</i>")
    assert not unfinished(x)
    done = [danmaku_render.xml_events(x) for _ in range(3)]
    assert len(n) == 1 and done[0] == live and done[1] is done[0]


def test_review_live_danmaku(tmp_path, monkeypatch):
    """审核页面：直播中叠弹幕（dm_overlay）不整份解析、新弹幕马上有；热度几个请求只算一遍，录完有 danmaku.json 了用它的。"""
    cfg, rec = _setup(tmp_path, [], [CAND])
    x = _open(rec, [_d(12.0, "好好好"), _d(15.0, "哈哈")])
    monkeypatch.setattr(danmaku_render, "parse_xml", lambda *a, **k: (_ for _ in ()).throw(AssertionError("直播中整份解析了")))
    made = []
    real = danmaku.Danmaku.__post_init__
    monkeypatch.setattr(danmaku.Danmaku, "__post_init__", lambda self: made.append(1) or real(self))
    api = TestClient(create_app(cfg))
    url = f"/api/recs/{rec.id}"
    assert [i["text"] for i in api.get(f"{url}/cands/c01/dm_overlay").json()["items"]] == ["好好好", "哈哈"]
    _add(x, _d(16.0, "刚发的"))
    assert [i["text"] for i in api.get(f"{url}/cands/c01/dm_overlay").json()["items"]] == ["好好好", "哈哈", "刚发的"]
    assert not made
    for a in (0, 1, 2):
        assert sum(api.get(f"{url}/heat?t0={a}&t1=40").json()["count"]) == 3
        _add(x, _d(17.0 + a, "又来"))
    assert len(made) == 1
    save_json(rec.p("danmaku.json"), [{"t": 12.0, "k": "dm", "x": "定稿的", "u": "", "v": 0}])
    assert sum(api.get(f"{url}/heat?t0=0&t1=40").json()["count"]) == 1


def test_review_heat_without_xml(tmp_path):
    """没有弹幕文件的录播：和原来一样报错，不当成「一条弹幕都没有」。"""
    cfg, rec = _setup(tmp_path, [], [CAND])
    _open(rec, []).unlink()
    r = TestClient(create_app(cfg), raise_server_exceptions=False).get(f"/api/recs/{rec.id}/heat?t0=0&t1=40")
    assert r.status_code >= 400
