"""选片评测（asoul-cut eval）：IoU 一对一配对、召回 / 精确 / 边界误差、漏掉的、没标完的只数审过的。"""

import copy

import pytest
from test_cut import R2, _cfg, _rec

from asoul_cut import evaluate, store, stream
from asoul_cut.cli import main
from asoul_cut.session import save_json


def test_match_one_to_one():
    P = [(0, 10), (2, 12), (50, 60)]
    T = [(1, 11), (100, 110)]
    m = evaluate.match(P, T, 0.3)
    assert len(m) == 1 and m[0][:2] in ((0, 0), (1, 0))   # 一个好片段只配一个 AI 候选
    assert evaluate.iou((0, 10), (5, 15)) == pytest.approx(5 / 15)
    assert evaluate.match([(0, 10)], [(9, 30)], 0.3) == []  # 只沾一点不算


CANDS = [
    # AI 挑的、人通过了、把开头往前提了 4 秒（ai_range 是 AI 给的）
    {"id": "c01", "start": 96.0, "end": 160.0, "ai_range": [100.0, 160.0], "status": "approved", "source": "llm", "score": 0.9, "title": "好的"},
    # AI 挑的、驳回（不精彩）：挑错了
    {"id": "c02", "start": 300.0, "end": 330.0, "status": "rejected", "reject_reason": "dull", "source": "llm", "score": 0.8},
    # AI 挑的、驳回（重复）：不算挑错，也不算进精确率
    {"id": "c03", "start": 400.0, "end": 430.0, "status": "rejected", "reject_reason": "dup", "source": "llm", "score": 0.7},
    # AI 挑的、没审（标完的场次里 = 不是好片段）
    {"id": "c04", "start": 600.0, "end": 640.0, "status": "pending", "source": "dmread", "score": 0.2},
    # 人工新建（AI 漏掉的好片段）
    {"id": "c05", "start": 900.0, "end": 960.0, "status": "pending", "source": "manual", "title": "漏掉的名场面"},
]


def test_session_metrics(tmp_path):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=copy.deepcopy(CANDS))
    g = stream.group_of(cfg, rec.id)
    r = evaluate.session(g)
    assert not r["labeled"] and "recall" not in r                       # 没标完：只数审过的
    assert r["by_source"]["llm"] == {"n": 3, "approved": 1, "rejected": 2, "negative": 1, "pending": 0}
    assert r["reasons"] == {"dull": 1, "dup": 1}
    store.set_labeled(rec, True)
    r = evaluate.session(stream.group_of(cfg, rec.id))
    assert r["labeled"] and (r["truths"], r["preds"], r["matched"]) == (2, 3, 1)  # c03 不算进 AI 候选
    assert r["recall"] == 0.5 and r["precision"] == pytest.approx(1 / 3, abs=0.001)
    assert (r["start_err"], r["end_err"]) == (4.0, 0.0)                         # AI 的开头晚了 4 秒
    assert [x["title"] for x in r["missed"]] == ["漏掉的名场面"] and r["missed"][0]["manual"]
    assert r["recall@3"] == 0.5
    text = evaluate.report([r])
    assert "召回 50%" in text and "漏了" in text and "精确 33%" in text


def test_pred_file_and_cli(tmp_path, capsys):
    """改了提示词以后在副本上重跑的选片（--pred）：拿它对同一份审核结果。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=copy.deepcopy(CANDS))
    store.set_labeled(rec, True)
    other = tmp_path / "other.json"
    save_json(other, {"candidates": [{"id": "c01", "start": 98.0, "end": 158.0, "source": "llm", "score": 1},
                                     {"id": "c02", "start": 905.0, "end": 955.0, "source": "llm", "score": 0.5}]})
    pred = [{"start": 98.0, "end": 158.0, "source": "llm", "score": 1}, {"start": 905.0, "end": 955.0, "source": "llm", "score": 0.5}]
    r = evaluate.session(stream.group_of(cfg, rec.id), pred=pred)
    assert r["recall"] == 1.0 and r["precision"] == 1.0 and not r["missed"]
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text(f'[paths]\nwork_dir = "{(tmp_path / "work").as_posix()}"\n', encoding="utf-8")
    main(["--config", str(cfg_path), "eval", R2, "--pred", str(other), "--holdout", R2])
    out = capsys.readouterr().out
    assert "召回 100%" in out and "留出的" in out
