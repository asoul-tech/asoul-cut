"""AI 校对一段（proof.py）：只送指定的句子、他 / 她 / 它 本地把关、建议存成单独的文件、通过 / 不改、接口。"""

import pytest
from test_cut import R2, _rec
from test_cut import _cfg as _base_cfg
from test_title import FakeLLM

from asoul_cut import correct, llm, proof, setup, store
from asoul_cut.session import load_json
from asoul_cut.transcript import load_edited

SEGS = [{"s": 1.0, "e": 2.0, "t": "乃琳今天没来", "member": "嘉然"},
        {"s": 3.0, "e": 4.0, "t": "他去拍杂志了，他说晚点到", "member": "嘉然"},
        {"s": 5.0, "e": 6.0, "t": "我爸也去了，他开的车", "member": "嘉然"},
        {"s": 7.0, "e": 8.0, "t": "这个麦克风坏了", "member": "贝拉"},
        {"s": 9.0, "e": 10.0, "t": "他老是没声音", "member": "贝拉"},
        {"s": 11.0, "e": 12.0, "t": "我们去饭了"},
        {"s": 13.0, "e": 14.0, "t": "好的好的"}]
ITEMS = [{"s": s["s"], "orig": s["t"]} for s in SEGS]


def _cfg(tmp_path) -> dict:
    cfg = _base_cfg(tmp_path)
    cfg["llm"]["proof"] = "kimi"  # 没有默认：要选过模型才能校对
    return cfg


def _fake(monkeypatch, answer):
    fake = FakeLLM(answer)
    monkeypatch.setattr(proof, "make_llm", lambda cfg, task, name=None: fake)
    return fake


def test_pron_fix():
    assert proof.pron_fix("他去拍杂志了，他说晚点到", "她去拍杂志了，她说晚点到") == "她去拍杂志了，她说晚点到"
    # 标点按原句的来；顺手改了别的字、增删了字的整条不要；没换的不算
    assert proof.pron_fix("他去拍杂志了，他说晚点到", "她去拍杂志了。她说晚点到！") == "她去拍杂志了，她说晚点到"
    assert proof.pron_fix("他老是没声音", "它总是没声音") is None
    assert proof.pron_fix("他老是没声音", "它老是没有声音") is None
    assert proof.pron_fix("他老是没声音", "他老是没声音。") is None
    assert proof.diff("他老是没声音", "它老是没有声音") == [["~", "他", "它"], ["=", "老是没"], ["+", "有"], ["=", "声音"]]


def test_scan_pron_only(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    store.set_edit(rec, 13.0, "好的好的", deleted=True)

    def answer(p):
        return {"fixes": [{"line": 1, "text": "她去拍杂志了。她说晚点到"},   # 指乃琳：要，标点按原句
                          {"line": 2, "text": "我爸也去了，他开的车子"},     # 动了别的字：不要
                          {"line": 4, "text": "贝拉：它老是没声音"},          # 指麦克风：要，前面的「贝拉：」去掉
                          {"line": 0, "text": "乃琳今天没来啊"},              # 这句没送去校对（没有这三个字）
                          {"line": 99, "text": "越界"}]}

    fake = _fake(monkeypatch, answer)
    res = proof.scan(rec, "c01", ITEMS, ["pron"], log=lambda s: None)
    assert res == {"lines": 3, "found": 2, "model": "假模型"}
    p = fake.prompts[0]
    assert "嘉然、贝拉、乃琳" in p and "错字" not in p and "词表" not in p
    body = p.split("要校对的句子")[1].split("下文（只用来理解")[0]
    # 只查人称：没有 他 / 她 / 它 的句子不校对，隔得近的还是一批；夹在中间的没有行号、当上下文带着（不然不知道「他」是麦克风）
    assert "#1 " in body and "#2 " in body and "#4 " in body and "#0 " not in body and "#3 " not in body
    assert "\n- [00:00:07] 贝拉：这个麦克风坏了\n#4 " in body and "用「-」开头" in body
    assert "#0 [00:00:01] 嘉然：乃琳今天没来" in p.split("要校对的句子")[0]
    assert "#5 [00:00:11] 我们去饭了" in p.split("下文（只用来理解")[1] and "好的好的" not in p  # 删掉的句子不带
    doc = load_json(rec.p(proof.FILE))
    assert [(x["s"], x["base"], x["t"]) for x in doc["items"]] == [
        (3.0, "他去拍杂志了，他说晚点到", "她去拍杂志了，她说晚点到"), (9.0, "他老是没声音", "它老是没声音")]
    # 转写、字幕都没动：只是建议
    assert [s["t"] for s in load_edited(rec)][1] == "他去拍杂志了，他说晚点到"
    got = proof.attach(rec, [dict(s) for s in load_edited(rec)])
    assert got[1]["ai"] == "她去拍杂志了，她说晚点到" and got[1]["ai_src"] == "proof"
    assert got[1]["ai_ops"] == [["~", "他", "她"], ["=", "去拍杂志了，"], ["~", "他", "她"], ["=", "说晚点到"]]
    assert "ai" not in got[0] and "ai" not in got[2] and got[4]["ai"] == "它老是没声音"
    # 通过 = 和手动改字一样写进 transcript_edits.json，建议不再显示；还原以后又出来
    store.set_edit(rec, 3.0, SEGS[1]["t"], text=got[1]["ai"])
    assert "ai" not in proof.attach(rec, [dict(s) for s in load_edited(rec)])[1]
    store.set_edit(rec, 3.0, SEGS[1]["t"], text=SEGS[1]["t"])
    assert proof.attach(rec, [dict(s) for s in load_edited(rec)])[1]["ai"] == "她去拍杂志了，她说晚点到"
    # 字在校对之后又改了：建议对不上了，不显示
    store.set_edit(rec, 3.0, SEGS[1]["t"], text="他去拍杂志了")
    assert "ai" not in proof.attach(rec, [dict(s) for s in load_edited(rec)])[1]
    store.set_edit(rec, 3.0, SEGS[1]["t"], text=SEGS[1]["t"])
    # 不改：记下来，不再显示，再校对同一条建议也不再提
    proof.dismiss(rec, {"s": 9.0, "orig": "他老是没声音"}, "它老是没声音")
    assert "ai" not in proof.attach(rec, [dict(s) for s in load_edited(rec)])[4]
    res = proof.scan(rec, None, ITEMS, ["pron"], log=lambda s: None)
    assert res["found"] == 1 and [x["s"] for x in load_json(rec.p(proof.FILE))["items"]] == [3.0]


def test_scan_scope_and_cap(tmp_path, monkeypatch):
    """只送指定的那几句；超过上限不调模型；没有要问的句子不调模型。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    fake = _fake(monkeypatch, {"fixes": []})
    proof.scan(rec, None, ITEMS[4:5], ["pron"], log=lambda s: None)
    body = fake.prompts[0].split("要校对的句子")[1].split("下文（只用来理解")[0]
    assert "#4 " in body and "#1 " not in body and "#2 " not in body
    assert proof.scan(rec, None, [ITEMS[0], ITEMS[3]], ["pron"], log=lambda s: None) == {"lines": 0, "found": 0, "model": ""}
    assert len(fake.prompts) == 1
    cfg["correct"]["proof_max_lines"] = 2
    for bad, what in [(ITEMS, ["pron"]), (ITEMS[:1], []), (ITEMS[:1], ["别的"])]:
        try:
            proof.scan(rec, None, bad, what, log=lambda s: None)
        except ValueError:
            pass
        else:
            raise AssertionError((bad, what))
    assert len(fake.prompts) == 1


def test_scan_typo_and_added(tmp_path, monkeypatch):
    """查错字：规则同 AI 修正（读音相近、不删字）；人改过的字按改过的看；补的句子按编号认。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    store.set_edit(rec, 9.0, "他老是没声音", text="他老是没有声音")
    lid = store.add_line(rec, 12.1, 12.9, "他也饿了")["id"]

    def answer(p):
        return {"fixes": [{"line": 5, "text": "我们去吃饭了"},        # 补漏字：要
                          {"line": 3, "text": "这个话筒坏了"},        # 读音差得远：不要
                          {"line": 4, "text": "它老是没有声音！"},    # 人改过的那句：按改过的字比
                          {"line": 6, "text": "她也饿了"}]}           # 人工补的句子

    fake = _fake(monkeypatch, answer)
    items = ITEMS + [{"line": lid}]
    assert proof.scan(rec, None, items, ["pron", "typo"], log=lambda s: None)["found"] == 3
    assert "不删字" in fake.prompts[0] and "这次人称代词也要改" in fake.prompts[0] and "词表" in fake.prompts[0]
    assert "#4 [00:00:09] 贝拉：他老是没有声音" in fake.prompts[0]
    got = {s["s"]: s for s in proof.attach(rec, [dict(s) for s in load_edited(rec)])}
    assert got[11.0]["ai"] == "我们去吃饭了" and got[9.0]["ai"] == "它老是没有声音！" and "ai" not in got[7.0]
    assert got[12.1]["ai"] == "她也饿了" and got[12.1]["added"] == lid
    doc = load_json(rec.p(proof.FILE))
    assert {"line": lid, "base": "他也饿了", "t": "她也饿了"}.items() <= doc["items"][-1].items()
    # 再只查人称：这次没问到 / 没有新建议、上次查得更多的建议留着
    fake.outs = [{"fixes": []}]
    proof.scan(rec, None, items, ["pron"], log=lambda s: None)
    left = [x["t"] for x in load_json(rec.p(proof.FILE))["items"]]
    assert "我们去吃饭了" in left and "它老是没有声音！" in left and "她也饿了" in left
    # 整场 AI 修正的建议也带 diff、也能点「不改」
    seg = {"s": 7.0, "e": 8.0, "t": "这个麦克风坏了", "ai": "这个麦克疯坏了"}
    assert proof.attach(rec, [dict(seg)])[0]["ai_src"] == "all"
    proof.dismiss(rec, {"s": 7.0, "orig": "这个麦克风坏了"}, "这个麦克疯坏了")
    assert "ai" not in proof.attach(rec, [dict(seg)])[0]


def test_proof_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg = _cfg(tmp_path)
    _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 12.5, "title": "t", "status": "pending"}])
    _fake(monkeypatch, {"fixes": [{"line": 1, "text": "她去拍杂志了，她说晚点到"}, {"line": 4, "text": "它老是没声音"}]})
    client = TestClient(create_app(cfg))
    r = client.post(f"/api/recs/{R2}/proof", json={"items": ITEMS, "what": ["pron"], "cid": "c01"})
    assert r.json() == {"lines": 3, "found": 2, "model": "假模型"}
    got = client.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 20}).json()
    assert [s.get("ai") for s in got] == [None, "她去拍杂志了，她说晚点到", None, None, "它老是没声音", None, None]
    assert got[1]["ai_ops"][0] == ["~", "他", "她"] and got[1]["ai_src"] == "proof"
    # 通过：走原来改字的接口
    client.put(f"/api/recs/{R2}/edits", json={"s": 3.0, "orig": SEGS[1]["t"], "text": got[1]["ai"]})
    # 不改
    assert client.post(f"/api/recs/{R2}/proof/no", json={"s": 9.0, "orig": "他老是没声音", "t": "它老是没声音"}).json() == {"ok": True}
    assert client.post(f"/api/recs/{R2}/proof/no", json={"t": "x"}).status_code == 400
    got = client.get(f"/api/recs/{R2}/transcript", params={"t0": 0, "t1": 20}).json()
    assert all("ai" not in s for s in got) and got[1]["t"] == "她去拍杂志了，她说晚点到" and got[1]["edited"]
    assert client.post(f"/api/recs/{R2}/proof", json={"items": ITEMS, "what": []}).status_code == 400

    # 模型出错：说清楚，不当成校对完了
    class Broken:
        label, concurrency = "坏模型", 1

        def chat_json(self, *a, **k):
            raise llm.LLMError("模型没回应")

    monkeypatch.setattr(proof, "make_llm", lambda cfg, task, name=None: Broken())
    r = client.post(f"/api/recs/{R2}/proof", json={"items": ITEMS, "what": ["pron"]})
    assert r.status_code == 502 and "模型没回应" in r.json()["detail"]


def test_context_between(tmp_path, monkeypatch):
    """中间没有要补的句子时提示词和原来一样；夹在中间的热词提示复读不带。"""
    cfg = _cfg(tmp_path)
    cfg["asr"]["context"] = "嘉然 贝拉 乃琳 小明 小红"
    segs = [dict(s) for s in SEGS]
    segs[3]["t"] = "嘉然 贝拉 乃琳 小明 小红"
    assert proof._body(cfg, segs, [1, 2])[1] is False
    text, mid = proof._body(cfg, segs, [2, 4])
    assert not mid and text.count("\n") == 1 and "小明" not in text
    text, mid = proof._body(cfg, SEGS, [0, 2])
    assert mid and text.splitlines()[1] == "- [00:00:03] 嘉然：他去拍杂志了，他说晚点到"


def test_must_choose_model(tmp_path, monkeypatch):
    """没有默认模型：没选、选的模型没有了都不让校对（不调模型、不写建议），提示去设置页选。"""
    from asoul_cut.config import DEFAULTS

    assert DEFAULTS["llm"]["proof"] == ""
    cfg = _base_cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    fake = _fake(monkeypatch, {"fixes": []})
    for name in ("", "没有的模型"):
        cfg["llm"]["proof"] = name
        with pytest.raises(proof.NoModel, match="第 9 步"):
            proof.scan(rec, None, ITEMS, ["pron"], log=lambda s: None)
        got = proof.models(cfg)
        assert got["current"] == "" and "第 9 步" in got["why"]
    assert not fake.prompts and not rec.p(proof.FILE).exists()


def test_model_list(tmp_path):
    """能选的模型：测过的按推荐顺序在前、带成绩；自己加的写没测过；同名换了别的模型不显示原来的成绩；看图的本地模型不列。"""
    cfg = _cfg(tmp_path)
    cfg["models"]["我加的"] = {"provider": "deepseek", "model": "deepseek-chat", "desc": "自己加的"}
    rows = proof.models(cfg)["rows"]
    assert [r["model"] for r in rows[:len(proof.TESTED)]] == [k.split("/", 1)[1] for k in proof.TESTED]
    assert rows[0]["name"] == "kimi" and rows[0]["tested"]["good"]
    by = {r["name"]: r for r in rows}
    assert by["我加的"]["tested"] is None and by["local"]["tested"] is None and "local-vl" not in by
    for t in proof.TESTED.values():
        for ok, need, bad, n in (t["pron"], t["typo"]):
            assert 0 <= ok <= need and 0 <= bad <= n
    cfg["models"]["kimi"] = {**cfg["models"]["kimi"], "model": "kimi-k9"}
    assert {r["name"]: r for r in proof.models(cfg)["rows"]}["kimi"]["tested"] is None


def test_choose_model_api(tmp_path, monkeypatch):
    """设置页第 9 步：选了写进 config.toml 的 [llm] proof，马上能校对；清掉又不能用；乱填的不收。整场 AI 修正的模型不跟着变。"""
    from fastapi.testclient import TestClient

    from asoul_cut.config import load_config
    from asoul_cut.review.server import create_app

    path = tmp_path / "config.toml"
    work = (tmp_path / "work").as_posix()
    path.write_text(f'[paths]\nwork_dir = "{work}"\n\n[llm]\ntitle = "glm"  # 我的注释\n', encoding="utf-8")
    cfg = load_config(path)
    _rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 12.5, "title": "t", "status": "pending"}])
    _fake(monkeypatch, {"fixes": [{"line": 4, "text": "它老是没声音"}]})
    client = TestClient(create_app(cfg))
    go = {"items": ITEMS, "what": ["pron"]}
    r = client.post(f"/api/recs/{R2}/proof", json=go)
    assert r.status_code == 400 and "第 9 步" in r.json()["detail"]
    assert client.get("/api/proof/models").json()["current"] == ""
    assert client.put("/api/setup/proof", json={"model": "瞎填"}).status_code == 400
    r = client.put("/api/setup/proof", json={"model": "deepseek"})
    assert r.status_code == 200 and "deepseek-v4.1-flash" in r.json()["message"]
    text = path.read_text(encoding="utf-8")
    assert 'proof = "deepseek"' in text and "# 我的注释" in text
    assert client.get("/api/proof/models").json()["current"] == "deepseek" and cfg["llm"]["correct"] == "glm"
    assert client.post(f"/api/recs/{R2}/proof", json=go).json()["found"] == 1
    client.put("/api/setup/proof", json={"model": ""})
    assert "proof" not in path.read_text(encoding="utf-8")
    assert client.post(f"/api/recs/{R2}/proof", json=go).status_code == 400
    assert setup.status(cfg)["proof"]["current"] == ""


def test_correct_untouched(tmp_path, monkeypatch):
    """整场 AI 修正照旧：提示词里还是「他/她/它不用改」，不读也不写 transcript_proof.json。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=SEGS)
    fake = FakeLLM({"fixes": []})
    monkeypatch.setattr(correct, "make_llm", lambda cfg, task, name=None: fake)
    correct.run_correct(rec, log=lambda s: None)
    assert "他/她/它" in fake.prompts[0] and "这次人称代词也要改" not in fake.prompts[0]
    assert not rec.p(proof.FILE).exists()
