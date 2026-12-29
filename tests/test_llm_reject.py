"""内容审核没过。

被拒的那一段当没有可切的跳过、记一行日志，算问过了（续跑不再问）；没钱这类服务出问题照旧停下来等人。不联网：接口和模型都是假的。"""

import json

import httpx
import pytest
from test_llm import _cfg, _client
from test_outage import _follow_env, _Hl, _Tr

from asoul_cut import llm
from asoul_cut.llm import LLMError

ALI_REJECT = {"error": {"code": "data_inspection_failed", "param": None, "type": "data_inspection_failed",
                        "message": "Input text data may contain inappropriate content."}}


def _err(tmp_path, monkeypatch, status: int, body: dict) -> LLMError:
    c = _client("deepseek", _cfg(tmp_path), lambda req: httpx.Response(status, json=body), monkeypatch)
    with pytest.raises(LLMError) as e:
        c.chat_json("系统", "问题", {"type": "object"})
    return e.value


def test_moderation_reject_is_marked(tmp_path, monkeypatch):
    e = _err(tmp_path, monkeypatch, 400, ALI_REJECT)
    assert "inappropriate content" in llm.rejected(e) and e.kind == ""  # 不算服务出问题（outage）
    wrapped = RuntimeError("外面包了一层")
    wrapped.__cause__ = e
    assert llm.rejected(wrapped)  # 顺着异常链认
    for body in ({"error": {"type": "content_filter", "message": "The request was rejected because it was considered high risk"}},
                 {"error": {"code": "invalid_request_error", "message": "Content Exists Risk"}}):
        assert llm.rejected(_err(tmp_path, monkeypatch, 400, body))


def test_other_errors_not_marked(tmp_path, monkeypatch):
    assert llm.rejected(_err(tmp_path, monkeypatch, 400, {"error": {"code": "invalid_parameter", "message": "max_tokens 太大"}})) == ""
    money = _err(tmp_path, monkeypatch, 400, {"error": {"code": "Arrearage", "message": "Access denied, please make sure your account is in good standing."}})
    assert money.kind == "money" and llm.rejected(money) == ""
    assert llm.rejected(RuntimeError("别的错")) == "" and llm.rejected(None) == ""


class _Picky(_Hl):
    """假选片模型：问到 bad 行号起的那一段、或者定稿补问（带「特别注意」）时，像百炼一样内容审核拒掉。"""

    def __init__(self, bad: int):
        super().__init__()
        self.bad, self.rejects = bad, 0

    def chat_json(self, system, prompt, schema, **kw):
        if not self.down and (f"行号范围 {self.bad}–" in prompt or "特别注意" in prompt):
            self.rejects += 1
            raise LLMError("deepseek 返回 HTTP 400：" + json.dumps(ALI_REJECT), provider="aliyun", model="假模型",
                           rejected="Input text data may contain inappropriate content.")
        return super().chat_json(system, prompt, schema, **kw)


def test_follow_skips_rejected_window_and_finishes(tmp_path, monkeypatch):
    from asoul_cut import follow, store
    from asoul_cut.session import load_json

    hl = _Picky(bad=0)  # 第一个窗口（从第 0 行起）被拒
    cfg, rec = _follow_env(tmp_path, monkeypatch, _Tr(lambda t0: None), hl)
    logs: list[str] = []
    follow._follow(rec, idle_sec=1, force=False, log=logs.append)
    assert load_json(rec.p("live.json"))["status"] == "done"  # 没挂，定稿了
    assert hl.rejects >= 1 and any("内容审核拒了" in s and "手动切" in s for s in logs)
    raw = [json.loads(x) for x in rec.p("highlight_raw.jsonl").read_text(encoding="utf-8").splitlines()]
    bad = [r for r in raw if r.get("rejected")]
    assert bad and all(r["out"] in ({"highlights": []}, {"long": []}) for r in bad)
    assert store.load(rec)["candidates"]  # 别的窗口照常出了候选

    # 重启续跑：被拒的那一段算问过了，不再问
    n = hl.rejects
    follow._follow(rec, idle_sec=1, force=False, log=logs.append)
    assert hl.rejects == n


def test_finder_offline_reject_skips(tmp_path, monkeypatch):
    """处理录播（Finder.ask 直接调）也一样：被拒的返回空、记一条 rejected；没钱照样往外抛。"""
    from asoul_cut import highlight
    from asoul_cut.danmaku import Danmaku

    hl = _Picky(bad=0)
    _cfg_, rec = _follow_env(tmp_path, monkeypatch, _Tr(lambda t0: None), hl)
    segs = [{"s": float(i), "e": i + 0.9, "t": f"第{i}句"} for i in range(30)]
    f = highlight.Finder(rec, segs=segs, dm=Danmaku([], 30.0, rec.cfg), duration=30.0)
    said: list[str] = []
    f.say = said.append
    assert f.ask(0, 30, max_n=2) == [] and said and "内容审核拒了" in said[0]
    hl.down = True
    with pytest.raises(LLMError) as e:
        f.ask(0, 30, max_n=2)
    assert e.value.kind == "money"
