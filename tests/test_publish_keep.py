"""跟直播重算候选（follow.publish）时候选不被别的片段覆盖、不被扔掉。

乃琳影之刃零场：人在直播中切的 c10被 AI 窗口挑的「66天」（24:12–24:48）顶掉——
原来「和审核过的候选重叠超过较短那条一半就算同一条」，AI 那条接过了 c10 的编号和审核结果、标题来源换成 AI 的；
"""

from test_cut import _cfg, _rec

from asoul_cut import follow, store

MARK = {"at": 1794112000.0, "edge": 1581.58, "back": 120}
C10 = {"id": "c10", "start": 1466.84, "end": 1581.58, "title": "直播中切的 12:26", "status": "approved", "source": "manual",
       "live_cut": MARK, "chosen_title": "【乃琳】小狗琳堂堂登场！裤装好帅啊 可以继续播户外了",
       "titles": {"titles": ["【乃琳】堂堂归来！"]}, "cover": {"file": "clips/c10/cover.jpg"},
       "outputs": [{"id": "o1", "n": 1, "version": "sub", "file": "clips/c10/clip.mp4"}], "out_seq": 1}
X = {"start": 1452.81, "end": 1488.47, "title": "乃琳念观众66天模式惨死20次", "category": "回应SC", "source": "llm", "llm_score": 6}


def _ids(rec):
    return {c["id"]: c for c in store.load(rec)["candidates"]}


def test_ai_overlap_never_takes_manual(tmp_path):
    """AI 候选和人切的重叠（这里超过 AI 那条的一半）也另算一条；人切的改回待定以后照样留着。"""
    rec = _rec(tmp_path, _cfg(tmp_path), cands=[dict(C10)])
    follow.publish(rec, [dict(X)], partial=True)
    got = _ids(rec)
    assert set(got) == {"c10", "c11"}
    c10 = got["c10"]
    assert (c10["source"], c10["title"], c10["status"], c10["start"], c10["end"]) == ("manual", "直播中切的 12:26", "approved", 1466.84, 1581.58)
    assert c10["chosen_title"] == C10["chosen_title"] and c10["outputs"] == C10["outputs"]
    assert got["c11"]["title"] == X["title"] and got["c11"]["status"] == "pending"

    # 人在页面上点了「待定」：下一次重算 c10 还在，AI 那条还是 c11
    store.update(rec, "c10", lambda c: c.update(status="pending"))
    follow.publish(rec, [dict(X)], partial=True)
    got = _ids(rec)
    assert set(got) == {"c10", "c11"} and got["c10"]["outputs"] == C10["outputs"] and got["c11"]["title"] == X["title"]

    # 定稿时 AI 这条落选了（不在名单里）：没人动过的它走了，人切的照旧
    follow.publish(rec, [], partial=False)
    assert set(_ids(rec)) == {"c10"}


def test_already_taken_over_still_counts_as_manual(tmp_path):
    """AI 再挑中那段不再认成它；改回待定也不扔。"""
    taken = dict(C10, source="llm", title=X["title"], status="pending")
    rec = _rec(tmp_path, _cfg(tmp_path), cands=[taken])
    follow.publish(rec, [dict(X)], partial=True)
    got = _ids(rec)
    assert set(got) == {"c10", "c11"} and got["c10"]["live_cut"] == MARK and got["c11"]["status"] == "pending"


def test_touched_pending_kept_untouched_dropped(tmp_path):
    """没再出现的待定 AI 候选：人在上面起过标题 / 出过片的留着，没人动过的随着 AI 重算消失（原来的行为）。"""
    rec = _rec(tmp_path, _cfg(tmp_path), cands=[
        {"id": "c01", "start": 100.0, "end": 140.0, "title": "起过标题的", "status": "pending", "source": "llm", "chosen_title": "人写的标题"},
        {"id": "c02", "start": 300.0, "end": 340.0, "title": "只有预览的", "status": "pending", "source": "llm",
         "preview": {"file": "previews/c02.mp4"}},
        {"id": "c03", "start": 500.0, "end": 540.0, "title": "出过片的", "status": "pending", "source": "llm",
         "outputs": [{"id": "o1", "n": 1, "version": "sub", "file": "clips/c03/clip.mp4"}]},
        {"id": "c04", "start": 600.0, "end": 640.0, "title": "封面字删光的", "status": "pending", "source": "llm", "cover_text": ""}])
    follow.publish(rec, [{"start": 700.0, "end": 740.0, "title": "新的", "source": "llm"}], partial=True)
    got = {c["title"]: c for c in store.load(rec)["candidates"]}
    assert set(got) == {"起过标题的", "出过片的", "封面字删光的", "新的"}
    assert got["起过标题的"]["id"] == "c01" and got["出过片的"]["id"] == "c03" and got["新的"]["id"] == "c05"
    assert got["封面字删光的"]["cover_text"] == ""  # 空的也是人改的：封面上不带字


def test_ai_shift_inherits_partial_overlap_does_not(tmp_path):
    """审核过的 AI 候选，AI 范围挪了一点（话题分界变了往前补）还认得回来；只和它重叠一部分的另一段不算同一条。"""
    rec = _rec(tmp_path, _cfg(tmp_path), cands=[
        {"id": "c01", "start": 100.0, "end": 140.0, "title": "甲", "status": "approved", "source": "llm"},
        {"id": "c02", "start": 300.0, "end": 400.0, "title": "乙", "status": "approved", "source": "llm", "ai_range": [320.0, 380.0]}])
    follow.publish(rec, [{"start": 95.0, "end": 140.0, "title": "甲（往前补了 5 秒）", "source": "llm"},
                         {"start": 360.0, "end": 400.0, "title": "丙", "source": "llm"}], partial=True)
    got = _ids(rec)
    assert set(got) == {"c01", "c02", "c03"}
    assert got["c01"]["status"] == "approved" and (got["c01"]["start"], got["c01"]["end"]) == (100.0, 140.0)  # 人定的起止不变
    assert got["c02"]["title"] == "乙" and got["c02"]["status"] == "approved"
    assert got["c03"]["title"] == "丙" and got["c03"]["status"] == "pending"


def test_pick_most_similar(tmp_path):
    """两条审核过的 AI 候选都像：认最像的那条（原来按顺序认第一条）。"""
    rec = _rec(tmp_path, _cfg(tmp_path), cands=[
        {"id": "c01", "start": 100.0, "end": 200.0, "title": "长的", "status": "approved", "source": "llm"},
        {"id": "c02", "start": 110.0, "end": 200.0, "title": "短的", "status": "rejected", "source": "llm"}])
    follow.publish(rec, [{"start": 112.0, "end": 200.0, "title": "重算的", "source": "llm"}], partial=True)
    got = _ids(rec)
    assert set(got) == {"c01", "c02"} and got["c02"]["title"] == "重算的" and got["c02"]["status"] == "rejected"
    assert got["c01"]["title"] == "长的" and got["c01"]["status"] == "approved"
