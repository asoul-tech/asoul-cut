"""弹幕刷问号：认问号弹幕、找刷问号的地方、窗口提示词里标出来、打分加一点、没被候选盖住的单独再问一次。"""

from test_cut import _cfg, _finder

from asoul_cut import highlight
from asoul_cut.danmaku import Danmaku, is_question


def _dm(t: float, x: str) -> dict:
    return {"t": t, "k": "dm", "x": x, "u": "观众"}


def _events(flood_at: float = 600.0, n: int = 30) -> list[dict]:
    """整场每 2 秒一条普通弹幕（偶尔一个问号），flood_at 后 6 秒里刷 n 条问号。"""
    ev = [_dm(float(t), "哈哈哈" if t % 4 else "好可爱") for t in range(0, 1800, 2)]
    ev += [_dm(float(t) + 1, "？") for t in range(0, 1800, 97)]  # 平常零星的问号
    ev += [_dm(flood_at + i * 6 / n, ["？", "？？？", "啊？", "?"][i % 4]) for i in range(n)]
    return sorted(ev, key=lambda e: e["t"])


def test_is_question():
    for t in ("？", "？？？", "??", "啊？", "你是？", "哈？？！", "？ ？", "嗯？。"):
        assert is_question(t), t
    for t in ("这对吗？", "什么动静？", "哈哈哈", "666", "", "[2025嘉然的表情]", "？你为什么不开双"):
        assert not is_question(t), t


def test_floods_and_window(tmp_path):
    cfg = _cfg(tmp_path)
    dm = Danmaku(_events(), 1800, cfg)
    fl = dm.question_floods()
    assert len(fl) == 1
    f = fl[0]
    delay = cfg["danmaku"]["delay_sec"]
    assert 600 - delay - 10 <= f["t"] <= 606 - delay + 10 and f["n"] >= cfg["danmaku"]["question_min"]
    w = dm.window(f["t"] - 20, f["t"] + 20)
    assert w["q_flood"] and w["q_peak"] == f["n"] and w["question"] >= 30
    w2 = dm.window(100, 200)  # 平常的地方：零星问号不算刷
    assert not w2["q_flood"] and w2["question"] <= 2
    assert dm.question_floods(0, 300) == []
    # 问号少于门槛、或者只占这几秒弹幕的一小部分，都不算
    assert Danmaku(_events(n=6), 1800, cfg).question_floods() == []
    busy = _events() + [_dm(600 + i * 0.05, "好可爱好可爱") for i in range(120)]
    assert Danmaku(sorted(busy, key=lambda e: e["t"]), 1800, cfg).question_floods() == []


def test_heat_lines_and_note(tmp_path):
    cfg = _cfg(tmp_path)
    dm = Danmaku(_events(), 1800, cfg)
    t = dm.question_floods()[0]["t"]
    txt = highlight._fmt_heat(dm, t - 60, t + 60)
    assert "刷问号" in txt and highlight._q_note(dm, t - 60, t + 60).startswith("\n「刷问号」")
    # 没有刷问号的窗口：和原来一样，不多一个字
    assert "刷问号" not in highlight._fmt_heat(dm, 0, 300) and highlight._q_note(dm, 0, 300) == ""


def test_score_bonus(tmp_path):
    cfg = _cfg(tmp_path)
    dm = Danmaku(_events(), 1800, cfg)
    t = dm.question_floods()[0]["t"]
    h = cfg["highlight"]
    a = highlight.score_with(dm, h, {"start": t - 20, "end": t + 20, "llm_score": 6})
    b = highlight.score_with(dm, h, {"start": 100, "end": 140, "llm_score": 6})
    assert a["signals"]["q_peak"] >= 10 and "q_peak" not in b["signals"]
    # 加分 = question 权重 × (最多那 10 秒的条数 / 门槛的两倍，封顶 1)；热度那一项另算
    h0 = {**h, "weights": {**h["weights"], "question": 0.0}}
    a0 = highlight.score_with(dm, h0, {"start": t - 20, "end": t + 20, "llm_score": 6})
    want = h["weights"]["question"] * min(a["signals"]["q_peak"] / (2 * cfg["danmaku"]["question_min"]), 1.0)
    assert abs((a["score"] - a0["score"]) - want) < 1e-3


def test_finalize_asks_uncovered_floods(tmp_path):
    f = _finder(tmp_path, None)
    f.dm = Danmaku(_events(), 1800, f.cfg)
    f.duration = 1800
    t = f.dm.question_floods()[0]["t"]
    asked = []

    def ask(t0, t1, max_n, focus=""):
        asked.append((t0, t1, focus))
        return [{"start": t - 30, "end": t + 10, "start_line": None, "end_line": None, "title": "整懵了", "summary": "",
                 "reason": "", "category": "搞笑", "llm_score": 7, "source": "llm"}]

    f.ask = ask
    got = f._question_asks([], log=lambda s: None)
    assert len(asked) == 1 and "刷了一大堆问号" in asked[0][2] and asked[0][0] <= t <= asked[0][1]
    assert len(got) == 1 and got[0]["source"] == "question"
    # 已经被候选盖住的不问；关掉（question_per_hour = 0）也不问
    asked.clear()
    assert f._question_asks([{"start": t - 5, "end": t + 5}], log=lambda s: None) == [] and asked == []
    f.h = {**f.h, "question_per_hour": 0}
    assert f._question_asks([], log=lambda s: None) == [] and asked == []


def test_short_recording_does_not_crash(tmp_path):
    """operands could not be broadcast together with shapes (10,) (6,)（np.convolve 的核比数组长，返回核的长度）。"""
    cfg = _cfg(tmp_path)
    for dur in (0, 0.5, 4, 9, 12, 14):
        dm = Danmaku([_dm(1, "？"), _dm(2, "哈哈哈")], dur, cfg)
        n = int(dur) + 2
        assert len(dm.q_win) == len(dm.q_flood) == len(dm.heat) == n
        assert dm.question_floods() == []
        dm.peaks()
