"""加急转写：直播中切的片段不等转写攒满一块，点「现在转写这段」让跟直播马上切一块送去识别。

- asr_rush.json：记请求、同一个文件再点取晚的、转到了 / 过期了删掉
- follow：录到要的地方再多 TAIL_SEC 秒就切（不等攒满 chunk）；点了 WAIT_SEC 还没录到，录到多少先转多少（每次请求一次）
- 审核接口 POST /api/recs/{rid}/cands/{cid}/rush：片段里还没转写到的、在跟直播的文件各请一次；场次信息、/live 带 rush
"""

import time

import numpy as np
from fastapi.testclient import TestClient
from test_cut import R2
from test_live_cut import _live

from asoul_cut import rush
from asoul_cut.follow import SR, rush_cut
from asoul_cut.review.server import create_app
from asoul_cut.session import load_json, save_json


class Clock:
    """follow 里的 time：sleep 不真睡、只把时间往后拨（从现在开始）。"""

    def __init__(self):
        self.t = time.time()

    def __getattr__(self, k):
        return getattr(time, k)

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _audio(schedule):
    """假的 LiveAudio：每次 take 给 schedule 里的那么多秒（0 = 这一秒没新数据），给完了算录完。"""
    class Audio:
        def __init__(self, cfg, src, wav, idle, skip=0):
            self.left, self.buf, self.last_data = list(schedule), b"", 0
            self.ended = not self.left

        def take(self):
            n = self.left.pop(0) if self.left else 0
            self.ended = not self.left
            return np.zeros(int(n * SR), np.float32)

        def stop(self):
            pass

    return Audio


# ---------- asr_rush.json ----------

def test_rush_cut():
    done = 10 * SR  # 已经转写到第 10 秒
    loud = np.ones(30 * SR, np.float32) * 0.5
    loud[int(16.5 * SR):int(16.7 * SR)] = 0  # 第 26.5 秒那里安静
    now = 1000.0
    # 还没录到「结尾 25 秒 + 3 秒」：不切
    assert rush_cut(loud[:17 * SR], done, 25.0, now, False, now) == 0
    # 录到了：在 [25, 28) 秒里找最安静的地方切
    cut = rush_cut(loud, done, 25.0, now, False, now)
    assert abs(cut / SR - 16.6) < 0.1
    # 要的地方已经转写过了
    assert rush_cut(loud, done, 9.0, now, False, now) == 0
    # 点了 WAIT_SEC 还没录到：有多少切多少；这次请求已经这样切过一回（waited）就等录到了再说
    assert rush_cut(loud[:5 * SR], done, 25.0, now - rush.WAIT_SEC, False, now) == 5 * SR
    assert rush_cut(loud[:5 * SR], done, 25.0, now - rush.WAIT_SEC, True, now) == 0
    assert rush_cut(loud[:SR // 2], done, 25.0, now - rush.WAIT_SEC, False, now) == 0  # 不到 1 秒不切


# ---------- 跟直播 ----------

# ---------- 审核接口 ----------

def _cands():
    return [{"id": "c02", "start": 100.0, "end": 200.0, "title": "早的", "status": "pending"},
            {"id": "c03", "start": 3500.0, "end": 3600.0, "title": "刚切的", "status": "pending"}]


def test_api_rush_self(tmp_path, monkeypatch):
    cfg, rec = _live(tmp_path, monkeypatch, cands=_cands())
    client = TestClient(create_app(cfg))
    r = client.post(f"/api/recs/{R2}/cands/c03/rush").json()
    assert r["done"] is False and len(r["files"]) == 1
    f = r["files"][0]
    assert (f["rid"], f["upto"], f["covered"]) == (R2, 3600.0, 3300.0)
    got = load_json(rec.p(rush.FILE))
    assert got["upto"] == 3600.0
    # 场次信息、/live 带上在等的加急（页面显示「加急转写中」）
    assert client.get(f"/api/recs/{R2}/live").json()["rush"]["upto"] == 3600.0
    assert client.get(f"/api/streams/{R2}").json()["parts"][0]["rush"]["upto"] == 3600.0
    # 都转写过的那条：不用加急
    assert client.post(f"/api/recs/{R2}/cands/c02/rush").json() == {"done": True, "files": []}
    # 转写跟上了：请求不算了（follow 会删文件；文件还在也不显示）
    time.sleep(0.02)
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 3600.0, "segments": []})
    assert client.get(f"/api/recs/{R2}/live").json()["rush"] is None
    # 跟直播停着等恢复：说清楚先去点继续
    time.sleep(0.02)
    save_json(rec.p("transcript.json"), {"partial": True, "covered": 3300.0, "segments": []})
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "blocked"})
    r = client.post(f"/api/recs/{R2}/cands/c03/rush")
    assert r.status_code == 409 and "继续" in r.json()["detail"]
    # 下播了（跟完了）：整个文件都转写过
    save_json(rec.p("live.json"), {"src": str(rec.src), "status": "done"})
    assert client.post(f"/api/recs/{R2}/cands/c03/rush").json()["done"] is True
    assert client.post(f"/api/recs/{R2}/cands/c99/rush").status_code == 404

