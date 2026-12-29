
import copy

from fastapi.testclient import TestClient
from test_cut import R2, _cfg, _rec

from asoul_cut import feedback, follow, store
from asoul_cut.review.server import create_app

CANDS = [{"id": "c01", "start": 10.0, "end": 40.0, "title": "牛奶", "summary": "讲牛奶", "reason": "好笑", "status": "pending",
          "source": "llm", "category": "搞笑", "llm_score": 8, "score": 0.7, "signals": {"peak_heat": 3.2, "dm_count": 120}},
         {"id": "c02", "start": 100.0, "end": 130.0, "title": "游戏", "status": "pending", "source": "dmread", "llm_score": 5}]


def test_labels():
    assert feedback.label({"status": "approved"}) == 1
    assert feedback.label({"status": "rejected"}) == 0                              # 没写原因 = 不好
    assert feedback.label({"status": "rejected", "reject_reason": "dull"}) == 0
    assert feedback.label({"status": "rejected", "reject_reason": "late"}) is None  # 边界问题不算 AI 挑错
    assert feedback.label({"status": "rejected", "reject_reason": "dup"}) is None
    assert feedback.label({"status": "pending"}) is None                            # 没审 ≠ 不好

