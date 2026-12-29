"""说话占比：一段里各成员说了几秒。谁说的照字幕的规则（人工标 > 整批标 > 声纹，
待定 / 人工标成其他 = 其他，没认过人 = 未认出、本场只标了一位时算她）；剪掉的段不算、跨文件的段按那个文件的转写；
/api/streams 每条候选带 speech，人工标了说话人以后跟着变。"""

from fastapi.testclient import TestClient
from test_cut import R1, R2, _cfg, _rec

from asoul_cut import speech, store
from asoul_cut.review.server import create_app

MEMBERS = {"乃琳", "贝拉", "嘉然"}
SEGS = [{"s": 10.0, "e": 14.0, "t": "贝拉你学一下狗叫", "spk": "0:1", "member": "乃琳"},
        {"s": 14.5, "e": 16.0, "t": "汪汪", "spk": "0:2", "member": "贝拉"},
        {"s": 16.0, "e": 18.0, "t": "傻傻的", "spk": "0:1", "member": "乃琳"},
        {"s": 18.0, "e": 19.0, "t": "（游戏里的人）", "spk": "0:3", "member": "待定"},
        {"s": 19.0, "e": 21.0, "t": "没认过的", "spk": "0:4"},
        {"s": 21.0, "e": 22.0, "t": "删掉的", "spk": "0:1", "member": "乃琳", "deleted": True},
        {"s": 22.0, "e": 23.0, "t": "  ", "spk": "0:1", "member": "乃琳"}]


def test_who():
    assert speech.who({"member": "乃琳"}, MEMBERS) == "乃琳"
    assert speech.who({"member": "待定"}, MEMBERS) == "其他"
    assert speech.who({"member_src": "句"}, MEMBERS) == "其他"  # 人工标成其他
    assert speech.who({"spk": "0:1"}, MEMBERS) == speech.UNKNOWN
    assert speech.who({"spk": "0:1"}, MEMBERS, solo="贝拉") == "贝拉"  # 本场只有她：没认过的算她（字幕也是她的配色）
    assert speech.who({"member": "待定"}, MEMBERS, solo="贝拉") == "其他"


def test_share_parts():
    ix = speech.Index(SEGS, MEMBERS)
    # 整段：删掉的、空字的不算；按说得多的排
    got = speech.share(lambda rid: ix, [{"rid": "a", "s": 0, "e": 30}])
    assert got == {"sec": 10.5, "by": {"乃琳": 6.0, speech.UNKNOWN: 2.0, "贝拉": 1.5, "其他": 1.0}}
    # 截在句子中间：只算段里的；剪掉一段（两段）不算中间的
    assert speech.share(lambda rid: ix, [{"rid": "a", "s": 12, "e": 15}])["by"] == {"乃琳": 2.0, "贝拉": 0.5}
    assert speech.share(lambda rid: ix, [{"rid": "a", "s": 10, "e": 14}, {"rid": "a", "s": 16, "e": 18}]) == {"sec": 6.0, "by": {"乃琳": 6.0}}
    # 没有转写的文件跳过；什么都没有 = 0 秒
    assert speech.share(lambda rid: None, [{"rid": "a", "s": 0, "e": 30}]) == {"sec": 0, "by": {}}
    assert speech.parts_of({"start": 1, "end": 2}, "r") == [{"rid": "r", "s": 1, "e": 2}]
    assert speech.parts_of({"start": 1, "end": 9, "parts": [{"s": 1, "e": 2}, {"rid": "x", "s": 0, "e": 3}]}, "r") == [
        {"rid": "r", "s": 1, "e": 2}, {"rid": "x", "s": 0, "e": 3}]


def test_stream_api(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["colors"] = {"通用": "#292929", "乃琳": "#576690", "贝拉": "#BD7D74", "嘉然": "#E799B0"}
    # 两个文件一场：c01 跨文件（第二段在 R2 里），c02 在 R2 里
    _rec(tmp_path, cfg, rid=R1, dur=708.6, segs=SEGS,
         cands=[{"id": "c01", "start": 10, "end": 30, "status": "pending", "title": "狗叫",
                 "parts": [{"s": 10, "e": 30}, {"rid": R2, "s": 0, "e": 5}]}])
    r2 = _rec(tmp_path, cfg, rid=R2, segs=[{"s": 1.0, "e": 4.0, "t": "嘉然说的", "spk": "0:1", "member": "嘉然"},
                                           {"s": 50.0, "e": 52.0, "t": "贝拉说的", "spk": "0:2"}],
              cands=[{"id": "c02", "start": 49, "end": 60, "status": "pending", "title": "后面"}])
    client = TestClient(create_app(cfg))
    d = client.get(f"/api/streams/{R1}").json()
    by = {c["id"]: c["speech"] for c in d["candidates"]}
    assert by["c01"]["by"] == {"乃琳": 6.0, "嘉然": 3.0, speech.UNKNOWN: 2.0, "贝拉": 1.5, "其他": 1.0}
    assert by["c02"] == {"sec": 2.0, "by": {speech.UNKNOWN: 2.0}}
    # 单句标成贝拉：再拿一次就变了（按 transcript_edits.json 的修改时间重算）
    client.put(f"/api/recs/{R2}/labels", json={"items": [{"s": 50.0, "orig": "贝拉说的"}], "member": "贝拉"})
    d = client.get(f"/api/streams/{R1}").json()
    assert {c["id"]: c["speech"] for c in d["candidates"]}["c02"] == {"sec": 2.0, "by": {"贝拉": 2.0}}
    # 本场成员只标了嘉然一位：没认过的算她
    store.set_lineup(r2, ["嘉然"])
    d = client.get(f"/api/streams/{R1}").json()
    by = {c["id"]: c["speech"] for c in d["candidates"]}
    assert d["lineup"] == ["嘉然"]
    # 声纹认的乃琳、贝拉不在本场成员里 → 待定（其他）；人工标的贝拉不受限制
    assert by["c01"]["by"] == {"其他": 8.5, "嘉然": 5.0} and by["c02"]["by"] == {"贝拉": 2.0}
