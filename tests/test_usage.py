"""模型调用记账、价格估算、电脑配置和资源占用。不联网、不调付费接口（httpx.MockTransport / 假响应）。"""

import copy
import getpass
import json
import platform
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from asoul_cut import config, llm, sysinfo, usage
from asoul_cut.asr import volcengine as volc
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, save_json

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
BUSY_T = datetime(2026, 11, 1, 2, 0, tzinfo=timezone.utc).timestamp()
IDLE_T = BUSY_T + 13.5 * 3600


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    return cfg


def _rec(tmp_path, cfg, rid="22637261-20261101-200000") -> Recording:
    w = tmp_path / "work" / rid
    w.mkdir(parents=True, exist_ok=True)
    save_json(w / "meta.json", {"duration": 600.0, "source": str(tmp_path / f"{rid}.flv"),
                                "record_info": {"name": "嘉然今天吃什么", "title": "测试直播"}})
    return Recording(src=tmp_path / f"{rid}.flv", work=w, cfg=cfg)


def _calls() -> list[dict]:
    con = sqlite3.connect(str(usage.db_path(None)))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM calls ORDER BY id")]
    finally:
        con.close()


def test_prices_regions_and_idle(tmp_path):
    """标价估算：百炼按地域（北京 / 新加坡）、deepseek 分忙闲时；火山按小时；查不到价的是 None；config 能整条覆盖。"""
    cfg = _cfg(tmp_path)
    assert usage.region_of(cfg, "https://dashscope.aliyuncs.com/compatible-mode/v1") == "cn"
    assert usage.region_of(cfg, "https://ws-1.cn-beijing.maas.aliyuncs.com/compatible-mode/v1") == "cn"
    assert usage.region_of(cfg, llm.ALIYUN_COMPAT) == "intl"  # 没配地址：国际站（新加坡）
    assert usage.region_of(cfg, "https://ws-1.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1") == "intl"
    cfg["usage"]["region"] = "cn"
    assert usage.region_of(cfg, llm.ALIYUN_COMPAT) == "cn"  # 手动指定的优先

    e, note = usage.price_of(cfg, "aliyun", "deepseek-v4.1-flash", "cn")
    assert note == "北京价"
    assert usage.cost_of(e, BUSY_T, 1_000_000, 1_000_000) == (10.0, "忙时")  # 2 + 8
    assert usage.cost_of(e, IDLE_T, 1_000_000, 1_000_000) == (5.0, "闲时")   # 1 + 4
    e, note = usage.price_of(cfg, "aliyun", "kimi-k3", "intl")
    assert note == "新加坡价" and usage.cost_of(e, BUSY_T, 1000, 500)[0] == pytest.approx((1000 * 21.875 + 500 * 109.376) / 1e6)
    e, _ = usage.price_of(cfg, "volcengine", "volc.seedasr.auc")
    assert usage.cost_of(e, BUSY_T, audio_sec=3600 * 2.5)[0] == pytest.approx(2.0)  # 0.8 元 / 小时
    assert usage.price_of(cfg, "volcengine", "volc.seedasr.auc_turbo") == (None, "")  # 官网没单列：价格未知
    cfg["usage"]["prices"] = {"aliyun/kimi-k3": {"in": 1, "out": 2}, "stepfun/step-x": {"in": 3, "out": 4}}
    e, note = usage.price_of(cfg, "aliyun", "kimi-k3", "intl")
    assert e == {"in": 1, "out": 2} and note == "自定价格"
    rows = usage.price_table(cfg)
    assert any(r["model"] == "step-x" and r["custom"] for r in rows)
    assert {r["region"] for r in rows if r["model"] == "glm-5.2"} == {"北京", "新加坡"}


def test_make_llm_records_usage_with_scope(tmp_path, monkeypatch):
    """假的百炼响应带 usage：每次请求成功记一条（重试的也记），费用按标价；线程池里调用也记在建客户端时那场录播 / 那条候选名下。"""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(config, "_local_secrets", lambda path=None: {
        "aliyun": {"api_key": "k-fake", "base_url": "https://dashscope.aliyuncs.com/api/v1"}})
    monkeypatch.setattr(usage, "is_idle", lambda t: False)
    outs = iter(['{"bad": 1}'])

    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": next(outs, '{"ok": true}')}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1000, "completion_tokens": 200,
                                                   "prompt_tokens_details": {"cached_tokens": 300}}})

    rec = _rec(tmp_path, cfg)
    with usage.scope(rec, {"id": "c03"}):
        m = llm.make_llm(cfg, "highlight")
    m.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert m.chat_json("s", "u", SCHEMA) == {"ok": True}  # 第一次字段不对重来：两次请求
    with ThreadPoolExecutor(2) as ex:  # 线程池里 ContextVar 带不过去：用建客户端时记下的
        list(ex.map(lambda _: m.chat_json("s", "u", SCHEMA), range(2)))
    rows = _calls()
    assert len(rows) == 4
    r = rows[0]
    assert (r["stage"], r["provider"], r["model"], r["input_tokens"], r["output_tokens"], r["cached_tokens"]) == \
        ("highlight", "aliyun", "deepseek-v4.1-flash", 1000, 200, 300)
    assert r["cost"] == pytest.approx((1000 * 2 + 200 * 8) / 1e6) and r["note"] == "北京价·忙时"
    assert {(x["rec"], x["cand"], x["rec_label"]) for x in rows} == {(rec.id, "c03", "嘉然今天吃什么 测试直播")}

    # 调用时所在的范围优先（同一个客户端拿去给别的候选用）
    with usage.scope(rec.id, "c09"):
        m.chat_json("s", "u", SCHEMA)
    assert _calls()[-1]["cand"] == "c09"

    # @scoped：第一个参数是录播、第二个是候选；里面再嵌套只给录播的，候选号留着
    @usage.scoped
    def outer(rec, c):
        return inner(rec)

    @usage.scoped
    def inner(rec, segs=None):
        return usage.current()

    assert outer(rec, "c05")["cand"] == "c05" and inner(rec)["cand"] == ""


def test_ollama_and_asr_usage(tmp_path, monkeypatch):
    """本地 Ollama 记 token、费用 0；火山每次识别成功按音频时长记账（补漏段重送的也算）。"""
    cfg = _cfg(tmp_path)
    cfg["llm"]["title"] = "local"
    o = llm.make_llm(cfg, "title")
    o.client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={
        "message": {"content": '{"ok": true}'}, "prompt_eval_count": 321, "eval_count": 45})))
    assert o.chat_json("s", "u", SCHEMA) == {"ok": True}
    r = _calls()[-1]
    assert (r["provider"], r["local"], r["input_tokens"], r["output_tokens"], r["cost"], r["note"]) == \
        ("ollama", 1, 321, 45, 0.0, "本地")

    monkeypatch.setattr(config, "_local_secrets", lambda path=None: {"volcengine": {"api_key": "k-fake"}})
    rec = _rec(tmp_path, cfg)
    with usage.scope(rec):
        client = volc.Client(cfg, print)
    codes = iter([volc.OK, volc.SILENT])

    class Resp:
        status_code = 200

        def __init__(self):
            self.headers = {"X-Api-Status-Code": next(codes)}

        def json(self):
            return {"result": {"utterances": []}}

    monkeypatch.setattr(volc.Client, "_post", lambda self, req, headers: Resp())
    client.recognize(b"ogg", 1800.0, [])
    client.recognize(b"ogg", 900.0, [])  # 静音也算钱
    rows = [x for x in _calls() if x["provider"] == "volcengine"]
    assert [(x["stage"], x["audio_sec"], x["rec"]) for x in rows] == [("transcribe", 1800.0, rec.id), ("transcribe", 900.0, rec.id)]
    assert sum(x["cost"] for x in rows) == pytest.approx(0.6)  # 0.75 小时 × 0.8 元
    assert client.sent_sec == 2700.0
    assert volc.Client(cfg, print, stage="draft").meter.stage == "draft"


def test_summary_and_failure_tolerance(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    now = time.time()
    w = {"rec": "r1", "label": "嘉然 测试", "cand": "c01"}
    usage.record(cfg, "title", "aliyun", "kimi-k3", input_tokens=10_000, output_tokens=1000, region="cn", where=w, t=now)
    usage.record(cfg, "highlight", "aliyun", "deepseek-v4.1-flash", input_tokens=100_000, output_tokens=5000, region="cn",
                 where={"rec": "r1", "label": "嘉然 测试", "cand": ""}, t=now)
    usage.record(cfg, "transcribe", "volcengine", "volc.seedasr.auc_turbo", audio_sec=600, where={}, t=now)  # 价格未知
    usage.record(cfg, "transcribe", "local", "qwen3", audio_sec=600, local=True, where={}, t=now)
    usage.record(cfg, "title", "aliyun", "kimi-k3", input_tokens=10_000, output_tokens=1000, region="cn",
                 where=w, t=now - 40 * 86400)  # 上个月以前的不算进本月
    s = usage.summary(cfg, now=now)
    kimi = 10_000 * 20 / 1e6 + 1000 * 100 / 1e6
    assert s["today"]["calls"] == 4 and s["today"]["unpriced"] == 1
    assert s["today"]["cost"] == pytest.approx(kimi + usage.cost_of(usage.PRICES["aliyun/deepseek-v4.1-flash"]["cn"], now,
                                                                     100_000, 5000)[0], abs=1e-4)
    assert s["month_total"]["calls"] == 4
    by_model = {(x["provider"], x["model"]): x for x in s["by_model"]}
    assert by_model[("volcengine", "volc.seedasr.auc_turbo")]["unpriced"] == 1
    assert by_model[("local", "qwen3")]["cost"] == 0 and by_model[("local", "qwen3")]["unpriced"] == 0
    assert [(x["rec"], x["label"], x["cands"], x["calls"]) for x in s["by_rec"]] == [("r1", "嘉然 测试", 1, 2)]
    assert len(s["by_day"]) == 14 and s["by_day"][-1]["calls"] == 4
    assert s["checked"] == usage.PRICES_CHECKED and "估算" in s["note"]

    # 账本写不了（路径是个文件夹）：只提示一次，不抛异常
    bad = tmp_path / "坏的"
    bad.mkdir()
    monkeypatch.setenv("ASOUL_USAGE_DB", str(bad))
    assert usage.record(cfg, "title", "aliyun", "kimi-k3", input_tokens=1) is None
    assert usage.record(cfg, "title", "aliyun", "kimi-k3", input_tokens=1) is None
    assert capsys.readouterr().out.count("记模型用量失败") == 1
    assert "error" in usage.summary(cfg)


def test_sysinfo_no_personal_info(tmp_path):
    """配置里没有用户名、计算机名；采样有 CPU / 内存；按有没有任务分开算平均和峰值。"""
    sp = sysinfo.specs()
    assert {"cpu", "threads", "memory_gb", "gpus", "os", "version"} <= set(sp)
    text = json.dumps(sysinfo.snapshot(), ensure_ascii=False)
    for secret in {getpass.getuser(), platform.node()} - {""}:
        assert secret not in text
    assert "Users" not in text and "/home/" not in text  # 不带路径
    assert sysinfo.short({"cpu": "AMD Ryzen 7 9800X3D 8-Core Processor", "threads": 16, "memory_gb": 47.1,
                          "gpus": [{"name": "NVIDIA GeForce RTX 5070 Ti", "memory_mb": 16303},
                                   {"name": "AMD Radeon(TM) Graphics", "memory_mb": 512}]}) == \
        "AMD Ryzen 7 9800X3D · 16 线程 · 47.1 GB · RTX 5070 Ti 16 GB · Radeon Graphics 512 MB"

    s = sysinfo.Sampler(every=5)
    busy = [True]
    s.activities.append(lambda: [{"kind": "出片"}] if busy[0] else [])
    s.probe.sample(gpu=False)
    time.sleep(0.3)
    a = s.tick()
    busy[0] = False
    b = s.tick()
    assert a["busy"] and not b["busy"] and a["proc_mem_mb"] and a["sys_cpu"] is not None
    st = s.stats()
    assert st["busy"]["n"] == 1 and st["idle"]["n"] == 1 and st["busy"]["proc_mem_mb"]["max"] >= 1


def test_review_usage_api(tmp_path, monkeypatch):
    from asoul_cut import runtime
    from asoul_cut.review.server import create_app as review_app

    monkeypatch.setattr(runtime, "probe_hook", lambda cfg: None)
    cfg = _cfg(tmp_path)
    usage.record(cfg, "title", "aliyun", "glm-5.2", input_tokens=2000, output_tokens=300, region="intl")
    d = TestClient(review_app(cfg)).get("/api/usage").json()
    assert d["usage"]["today"]["calls"] == 1 and d["usage"]["by_model"][0]["model"] == "glm-5.2"
    assert d["system"]["system"]["cpu"] and d["system"]["short"]


def test_ledger_with_extra_columns(tmp_path):
    """账本里有多出来的列（别的版本写的）：照样能读、能接着记。"""
    cfg = _cfg(tmp_path)
    con = sqlite3.connect(str(usage.db_path(cfg)))
    con.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL NOT NULL, day TEXT NOT NULL, stage TEXT, provider TEXT, "
                "model TEXT, local INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL "
                "DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, audio_sec REAL NOT NULL DEFAULT 0, cost REAL, note TEXT, rec TEXT, "
                "rec_label TEXT, cand TEXT, style TEXT, extra TEXT, more INTEGER NOT NULL DEFAULT 0)")
    now = time.time()
    con.execute("INSERT INTO calls (t, day, stage, provider, model, cost, extra) VALUES (?, ?, 'title', 'aliyun', 'glm-5.2', 0.5, 'x')",
                (now, time.strftime("%Y-%m-%d", time.localtime(now))))
    con.commit()
    con.close()
    usage.record(cfg, "title", "aliyun", "glm-5.2", input_tokens=1000, output_tokens=100, region="cn")
    s = usage.summary(cfg, now=now)
    assert s["today"]["calls"] == 2 and s["today"]["cost"] == pytest.approx(0.5 + 0.0108)


def test_task_recorded(tmp_path):
    """做完一个任务记一条：各步用时、这段时间这条候选花的钱、出错信息里的路径换掉；skip 的不记。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    with usage.task(cfg, "finish", rec, {"id": "c01"}, version="sub") as tk:
        tk.media_sec = 30
        usage.step("起标题")
        usage.record(cfg, "title", "aliyun", "glm-5.2", input_tokens=1000, output_tokens=100, region="cn")
        usage.step("压片")
    with pytest.raises(RuntimeError):
        with usage.task(cfg, "prepare", rec):
            raise RuntimeError(r"打不开 D:\录播\a.flv")
    with usage.task(cfg, "finish", rec, {"id": "c02"}):
        usage.skip()
    bad, ok = usage.summary(cfg)["tasks"]  # 新的在前
    assert (ok["kind_name"], ok["state"], ok["cand"], ok["version"], ok["media_sec"]) == ("出片", "done", "c01", "sub", 30)
    assert [x[0] for x in ok["steps"]] == ["起标题", "压片"] and ok["cost"] == pytest.approx(0.0108)
    assert (bad["kind_name"], bad["state"]) == ("处理录播", "error") and "录播" not in bad["error"] and "<路径>" in bad["error"]
