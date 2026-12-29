"""转写时间变了以后候选、念 SC / 弹幕的位置跟着挪。"""

import copy
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from asoul_cut import retime, store
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, load_json, save_json

START = 1_800_000_000.0
SID = 2


def _by_id(rec):
    return {c["id"]: c for c in store.load(rec)["candidates"]}


def test_shift_at():
    sh = retime.Shift([(0, 4, 0.0), (10, 14, 0.0), (300, 304, 20.0), (310, 314, 20.0)])
    assert sh.at(2) == 0 and sh.at(7) == 0 and sh.at(9) == 0  # 两句中间看离得近的
    assert sh.at(302) == 20 and sh.at(299) == 20 and sh.at(100) == 0 and sh.at(200) == 20 and sh.at(1000) == 20 and sh.at(-5) == 0
    assert retime.Shift([]).at(5) == 0 and retime.Shift([(0, 1, 0.0)]).empty


def test_by_text():
    """整份重转过：一样的原话对上，量出各处挪了多少；对错一两句不跟着跳；差不到半秒算没挪。"""
    before = [{"s": float(t), "e": t + 3.0, "t": f"第{t}句话。"} for t in range(0, 400, 10)]
    after = [{"s": t + (0.2 if t < 200 else 38.0), "e": t + 3.0, "t": f"第{t}句话"} for t in range(0, 400, 10)]
    after.append({"s": 5.0, "e": 6.0, "t": "第300句话"})  # 对错的一句
    sh = retime.Shift.by_text(before, after)
    assert sh.at(50) == 0.0 and sh.at(250) == 38.0 and sh.at(300) == 38.0


def test_shift_raw():
    raw = [{"start": 300.0, "end": 330.0, "start_line": 1, "end_line": 3, "sc": [{"read": 305.0, "read_end": 306.0, "t": 290.0}]}]
    retime.shift_raw(raw, retime.Shift([(300, 330, 20.0)]), "r1")
    assert (raw[0]["start"], raw[0]["end"], raw[0]["sc"][0]["read"], raw[0]["sc"][0]["t"]) == (320.0, 350.0, 325.0, 290.0)

