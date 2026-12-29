"""save_json 遇到 numpy 的数照常写。"""

import json

import numpy as np
import pytest

from asoul_cut.session import load_json, save_json


def test_numpy_scalars_saved_as_plain(tmp_path):
    p = tmp_path / "x.json"
    data = {"candidates": [{"start_line": np.int64(12), "score": np.float32(0.5), "ok": np.bool_(True),
                            "parts": [{"s": np.float64(1.25), "e": 3}]}]}
    save_json(p, data)
    got = load_json(p)
    c = got["candidates"][0]
    assert c == {"start_line": 12, "score": 0.5, "ok": True, "parts": [{"s": 1.25, "e": 3}]}
    assert type(c["start_line"]) is int and type(c["ok"]) is bool
    assert not list(tmp_path.glob("*.tmp"))


def test_other_objects_still_rejected(tmp_path):
    with pytest.raises(TypeError):
        save_json(tmp_path / "y.json", {"x": object()})


def test_plain_data_unchanged(tmp_path):
    """没有 numpy 的照原来的格式写（缩进 1、中文不转义）。"""
    p = tmp_path / "z.json"
    data = {"a": [1, 2.5, "乃琳"], "b": None}
    save_json(p, data)
    assert p.read_text(encoding="utf-8") == json.dumps(data, ensure_ascii=False, indent=1)
