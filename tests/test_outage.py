"""云端服务没钱 / 失败：分类、记录（受影响的部分、只通知一次、temp 类自己恢复）、火山和百炼的报错带上分类、
跟直播停在断点（live.json blocked）和接着跟、接收端「等恢复」、审核页面「已充值，继续」补做。服务、模型、音频都是假的。"""

import copy
import sys
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from asoul_cut import notify, outage
from asoul_cut.config import DEFAULTS


def _cfg(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    return cfg


def _until(cond, sec=10.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---------- 分类 ----------

@pytest.mark.parametrize("status,code,msg,want", [
    (400, "Arrearage", "Access denied, please make sure your account is in good standing.", "money"),
    (403, "AllocationQuota.FreeTierOnly", "The free tier of the model has been exhausted.", "money"),
    (429, "insufficient_quota", "You exceeded your current quota", "money"),
    (200, "45000050", "账户余额不足，请充值", "money"),
    (429, "Throttling.RateQuota", "Requests rate limit exceeded", "temp"),
    (401, "InvalidApiKey", "Invalid API-key provided.", "key"),
    (403, "", "", "key"),
    (400, "45000030", "resource not granted / 未开通", "key"),
    (503, "", "Service Unavailable", "temp"),
    (None, "", "ConnectError", "temp"),
    (400, "DataInspectionFailed", "Input data may contain inappropriate content.", ""),  # 内容审核没过：不是服务的问题
    (400, "InvalidParameter", "bad request", ""),
])
def test_classify(status, code, msg, want):
    assert outage.classify(status, code, msg) == want


def test_of_exc_walks_chain():
    from asoul_cut.llm import LLMError

    try:
        try:
            raise LLMError("百炼欠费", kind="money", provider="aliyun", model="deepseek")
        except LLMError as e:
            raise RuntimeError("出片失败") from e
    except RuntimeError as e:
        hit = outage.of_exc(e)
    assert hit == {"provider": "aliyun", "kind": "money", "message": "百炼欠费", "model": "deepseek"}
    assert outage.of_exc(RuntimeError("别的错")) is None
    assert outage.of_exc(LLMError("输出不是合法 JSON")) is None  # 没有分类的不算服务出问题


# ---------- 记录 ----------

def test_report_resolve_clear(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    sent = []
    monkeypatch.setattr(notify, "send", lambda cfg, ev, text, log=None: sent.append((ev, text)) or True)
    logs = []
    outage.report(cfg, "volcengine", "temp", "连不上", affected={"key": "follow/a", "type": "follow", "work": "a", "what": "跟直播 a"},
                  log=logs.append)
    outage.report(cfg, "volcengine", "temp", "还是连不上", log=logs.append)  # 同一类：不再通知
    assert len(sent) == 1 and sent[0][0] == "api" and "火山" in sent[0][1] and len(logs) == 1
    rec = outage.get(cfg, "volcengine")
    assert rec["count"] == 2 and rec["message"] == "还是连不上" and [a["key"] for a in rec["affected"]] == ["follow/a"]
    assert not outage.blocked(cfg, "volcengine")  # temp 类不挡着
    outage.resolve(cfg, "volcengine", "follow/a")  # 自己恢复了：temp 类、没别的受影响的 → 整条去掉
    assert outage.get(cfg, "volcengine") is None

    outage.report(cfg, "aliyun", "money", "欠费", affected={"key": "r/c1", "type": "finish", "what": "出片 c1", "redo": {"type": "finish"}})
    outage.report(cfg, "aliyun", "money", "欠费", affected={"key": "r/c1", "type": "finish", "what": "出片 c1（又一次）"})
    assert len(sent) == 2 and outage.blocked(cfg, "aliyun")
    a = outage.active(cfg)
    assert a[0]["provider"] == "aliyun" and a[0]["button"] == "已充值，继续" and "充值" in a[0]["help"]
    assert [x["what"] for x in a[0]["affected"]] == ["出片 c1（又一次）"]  # 同一个 key 只留最新的
    outage.resolve(cfg, "aliyun", "r/c1")  # 没钱的：受影响的都没了也不自己去掉，要人点「继续」
    assert outage.get(cfg, "aliyun") is not None
    assert outage.clear(cfg, "aliyun")["kind"] == "money" and outage.active(cfg) == []


# ---------- 火山、百炼的报错带上分类 ----------

class _Resp:
    def __init__(self, status=200, code="20000000", msg="", body=None):
        self.status_code, self.headers, self._body = status, {"X-Api-Status-Code": code, "X-Api-Message": msg}, body or {}
        self.text = str(self._body)

    def json(self):
        return self._body


@pytest.mark.parametrize("resp,kind,tries", [
    (_Resp(403, "45000050", "account balance is insufficient"), "money", 1),
    (_Resp(400, "45000010", "invalid api key"), "key", 1),
    (_Resp(400, "45000001", "invalid params"), "", 1),  # 请求本身的问题，不算服务出问题
    (_Resp(503, "55000031", "server busy"), "temp", 3),
])
def test_volcengine_kinds(tmp_path, monkeypatch, resp, kind, tries):
    from asoul_cut.asr import volcengine as v

    cfg = _cfg(tmp_path)
    cfg["asr"]["volcengine"]["retries"] = 2
    c = object.__new__(v.Client)
    c.key, c.v, c.log, c.context = "k", cfg["asr"]["volcengine"], lambda s: None, ""
    calls = []
    monkeypatch.setattr(c, "_post", lambda req, headers: calls.append(1) or resp, raising=False)
    monkeypatch.setattr(v.time, "sleep", lambda s: None)
    with pytest.raises(v.ApiError) as e:
        c.recognize(b"ogg", 1.0, [])
    assert e.value.kind == kind and len(calls) == tries


def _compat(responses):
    from asoul_cut.llm import OpenAICompat

    m = OpenAICompat({"model": "deepseek-v4.1-flash", "provider": "aliyun"}, "deepseek", "https://x/compatible-mode/v1", "k", "local")
    it = iter(responses)
    m.client = type("C", (), {"post": lambda self, *a, **k: next(it)})()
    return m


class _HResp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


@pytest.mark.parametrize("responses,kind", [
    ([_HResp(400, {"error": {"code": "Arrearage", "message": "Access denied, please make sure your account is in good standing."}})], "money"),
    ([_HResp(403, {"error": {"code": "AllocationQuota.FreeTierOnly", "message": "The free tier of the model has been exhausted."}})], "money"),
    ([_HResp(401, {"error": {"code": "InvalidApiKey", "message": "Invalid API-key provided."}})], "key"),
    ([_HResp(429, {"error": {"code": "Throttling.RateQuota", "message": "rate limit"}})] * 6, "temp"),
    ([_HResp(400, {"error": {"code": "DataInspectionFailed", "message": "inappropriate content"}})], ""),
])
def test_llm_kinds(monkeypatch, responses, kind):
    from asoul_cut import llm

    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    m = _compat(responses)
    with pytest.raises(llm.LLMError) as e:
        m._post({"model": "x", "messages": []})
    assert e.value.kind == kind and (e.value.provider == "aliyun" if kind else True)


# ---------- 跟直播：停在断点、接着跟 ----------

def _follow_env(tmp_path, monkeypatch, tr, hl):
    """4 块、每块 60 秒的假直播（续跑时按 skip 跳过已转写的），假转写 tr、假选片模型 hl；不分话题。"""
    from asoul_cut import follow, highlight, llm, media, render
    from asoul_cut.session import Recording, save_json

    cfg = _cfg(tmp_path)
    cfg["asr"].update(backend="qwen3", chunk_sec=60)
    cfg["highlight"].update(window_sec=120, overlap_sec=30, merge=False)
    cfg["topics"]["enabled"] = False
    src = tmp_path / "a.flv"
    src.write_bytes(b"")
    rec = Recording(src=src, work=tmp_path / "w", cfg=cfg)
    rec.work.mkdir(exist_ok=True)
    save_json(rec.p("meta.json"), {"duration": 0.0, "source": str(src)})

    class Audio:
        def __init__(self, cfg, src, wav, idle, skip=0):
            left = 240 * SR - skip
            self.chunks = [np.zeros(60 * SR, np.float32) for _ in range(left // (60 * SR))]
            self.buf, self.ended, self.last_data = b"", not self.chunks, 0

        def take(self):
            out = self.chunks.pop(0) if self.chunks else np.zeros(0, np.float32)
            self.ended = not self.chunks
            return out

        def stop(self):
            pass

    from asoul_cut.follow import SR

    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: hl)
    monkeypatch.setattr(follow, "LiveAudio", Audio)
    monkeypatch.setattr(follow, "load_transcriber", lambda cfg, log, live=False: tr)
    monkeypatch.setattr(follow, "quiet_cut", lambda a, search_sec=5.0: len(a))
    monkeypatch.setattr(follow, "merge_across", lambda rec, log=print: 0)
    monkeypatch.setattr(llm, "Ollama", type("O", (), {"__init__": lambda s, c: None, "unload_others": lambda s, keep=(): None}))
    monkeypatch.setattr(media, "probe", lambda cfg, p: {"duration": 240.0})
    monkeypatch.setattr(render, "render_preview", lambda rec, c, force=False: None)
    monkeypatch.setattr(notify, "send", lambda *a, **k: True)
    monkeypatch.setattr(follow, "TEMP_RETRY_SEC", 0)
    return cfg, rec


class _Tr:
    """每 20 秒一句；fail(t0) 返回要抛的异常（None = 正常）。"""
    uses_hotwords = False

    def __init__(self, fail=lambda t0: None):
        self.fail, self.calls = fail, []

    def __call__(self, block, t0):
        self.calls.append(t0)
        e = self.fail(t0)
        if e:
            raise e
        return [{"s": t0 + k, "e": t0 + k + 4, "t": f"第{int(t0 + k)}秒"} for k in range(0, int(len(block) / 16000), 20)]

    def trim(self):
        pass

    def close(self):
        pass


class _Hl:
    """假选片模型；down 为真时抛「百炼欠费」。"""
    label, concurrency, spec = "假模型", 1, {"provider": "aliyun"}

    def __init__(self):
        self.down, self.asked = False, 0

    def check(self):
        pass

    def chat_json(self, system, prompt, schema, **kw):
        import re

        from asoul_cut.llm import LLMError

        if self.down:
            raise LLMError("百炼：余额不足 / 欠费（HTTP 400，Arrearage）", kind="money", provider="aliyun", model="假模型")
        m = re.search(r"行号范围 (\d+)–(\d+)", prompt)
        if not m:
            return {"ranks": []}
        self.asked += 1
        lo, hi = int(m[1]), int(m[2])
        return {"highlights": [{"start_line": lo, "end_line": hi, "title": f"第{lo}句起", "summary": "", "reason": "",
                                "category": "杂谈", "score": 7}]}


def test_follow_blocks_on_asr_money_and_resumes(tmp_path, monkeypatch):
    from asoul_cut import follow
    from asoul_cut.asr.volcengine import ApiError
    from asoul_cut.session import load_json

    broke = {"on": True}
    tr = _Tr(lambda t0: ApiError("火山识别失败（余额不足 / 欠费，不重试）", kind="money") if broke["on"] and t0 >= 60 else None)
    cfg, rec = _follow_env(tmp_path, monkeypatch, tr, _Hl())
    with pytest.raises(follow.FollowBlocked) as e:
        follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)
    assert "余额不足" in str(e.value) and "已充值，继续" in str(e.value)
    live, t = load_json(rec.p("live.json")), load_json(rec.p("transcript.json"))
    assert live["status"] == "blocked" and live["blocked"]["provider"] == "volcengine" and live["blocked"]["kind"] == "money"
    assert t["covered"] == 60.0 and "转写停在 00:01:00" in live["blocked"]["where"]  # 第一块转完了，断点在 60 秒
    rec_ = outage.get(cfg, "volcengine")
    assert rec_["kind"] == "money" and rec_["affected"][0]["type"] == "follow" and rec_["affected"][0]["work"] == rec.id

    broke["on"] = False  # 充值了：接着跟，从 60 秒开始，不重转第一块
    tr.calls.clear()
    follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)
    assert tr.calls == [60.0, 120.0, 180.0] and load_json(rec.p("live.json"))["status"] == "done"


def test_follow_temp_asr_retries_in_place(tmp_path, monkeypatch):
    from asoul_cut import follow
    from asoul_cut.asr.volcengine import ApiError

    n = {"fail": 2}

    def fail(t0):
        if t0 == 60 and n["fail"]:
            n["fail"] -= 1
            return ApiError("火山识别失败（重试 3 次）：HTTP 503", kind="temp")
        return None

    tr = _Tr(fail)
    cfg, rec = _follow_env(tmp_path, monkeypatch, tr, _Hl())
    follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)
    assert tr.calls == [0.0, 60.0, 60.0, 60.0, 120.0, 180.0]
    assert outage.get(cfg, "volcengine") is None  # 自己恢复了：提醒自动去掉


def test_follow_backlog_sent_in_chunks(tmp_path, monkeypatch):
    """积压很多（录完才放进来的文件一下子读出 240 秒）：按块（60 秒左右）一块块送，不一次送完。"""
    from asoul_cut import follow
    from asoul_cut.follow import SR
    from asoul_cut.session import load_json

    tr = _Tr()
    cfg, rec = _follow_env(tmp_path, monkeypatch, tr, _Hl())

    class Backlog:
        def __init__(self, cfg, src, wav, idle, skip=0):
            self.left, self.buf, self.ended, self.last_data = np.zeros(240 * SR - skip, np.float32), b"", False, 0

        def take(self):
            out, self.left = self.left, np.zeros(0, np.float32)
            self.ended = True
            return out

        def stop(self):
            pass

    monkeypatch.setattr(follow, "LiveAudio", Backlog)
    follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)
    assert len(tr.calls) >= 3 and tr.calls[0] == 0.0  # 假的 quiet_cut 切在找的那一截末尾：每块 70 秒
    assert load_json(rec.p("transcript.json"))["covered"] == 240.0


def test_follow_holds_windows_when_llm_out_of_money(tmp_path, monkeypatch):
    """百炼没钱：转写照常做完，选片停着；下播了选片没做完就不定稿、停下；去掉提醒（点了继续）以后补问窗口、定稿。"""
    from asoul_cut import follow
    from asoul_cut.session import load_json

    hl = _Hl()
    hl.down = True
    tr = _Tr()
    cfg, rec = _follow_env(tmp_path, monkeypatch, tr, hl)
    with pytest.raises(follow.FollowBlocked) as e:
        follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)
    assert "下播了" in str(e.value)
    live, t = load_json(rec.p("live.json")), load_json(rec.p("transcript.json"))
    assert live["status"] == "blocked" and live["done_windows"] == [] and t["covered"] == 240.0  # 转写做完了
    assert tr.calls == [0.0, 60.0, 120.0, 180.0] and outage.blocked(cfg, "aliyun")

    hl.down = False
    outage.clear(cfg, "aliyun")  # 运行状态页「已充值，继续」：试通了去掉提醒
    tr.calls.clear()
    follow._follow(rec, idle_sec=1, force=False, log=lambda s: None)
    assert tr.calls == []  # 转写不重做
    assert load_json(rec.p("live.json"))["status"] == "done" and hl.asked >= 2 and rec.has("candidates.json")


# ---------- 接收端：等恢复、继续 ----------

FAKE_BLOCKED = r"""
import json, pathlib, sys
w = pathlib.Path(sys.argv[1])
w.mkdir(parents=True, exist_ok=True)
(w / "live.json").write_text(json.dumps({"status": "blocked", "blocked": {"provider": "volcengine", "kind": "money",
    "message": "余额不足", "where": "转写停在 00:01:00"}}), encoding="utf-8")
print("停下了")
sys.exit(75)
"""


def test_runner_blocked_and_resume(tmp_path):
    from asoul_cut.hook import Runner
    from asoul_cut.session import save_json, work_dir_for

    cfg = _cfg(tmp_path)
    logs = []
    r = Runner(cfg, None, logs.append)
    src = tmp_path / "rec" / "录制-1-20261105-210000-乃琳.flv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"\0" * (300 * 1024))
    work = work_dir_for(cfg, src)
    r.command = lambda s: [sys.executable, "-c", FAKE_BLOCKED, str(work)]
    job = r.submit(src, "测试")
    assert _until(lambda: job["state"] == "blocked")
    assert "余额不足" in job["error"] and "已充值，继续" in job["error"] and job["blocked"]["provider"] == "volcengine"
    assert r.busy() == 0  # 等恢复的不占位子
    assert "继续" in r.act(work.name, "resume") and job["state"] in ("queued", "waiting", "running", "blocked")
    assert _until(lambda: job["state"] == "blocked")
    assert r.resume_blocked("aliyun") == [] and r.resume_blocked("volcengine") == [src.name]

    # 程序重启：live.json 是 blocked 的不自动接着跟，列成「等恢复」
    r2 = Runner(cfg, None, logs.append)
    r2.command = r.command
    save_json(work / "live.json", {"src": str(src), "status": "blocked", "blocked": {"provider": "aliyun", "kind": "money"}})
    r2.resume_unfinished()
    j2 = r2.jobs[str(src)]
    assert j2["state"] == "blocked" and "百炼" in j2["error"] and r2.q.items == []


# ---------- 审核页面：任务出错记进去，「已充值，继续」补做 ----------
