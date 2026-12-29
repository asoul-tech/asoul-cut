"""不联网（httpx.MockTransport 模拟接口）。"""

import copy
import json

import httpx
import pytest

from asoul_cut import config, llm, rules
from asoul_cut.config import DEFAULTS, apply_overrides, secret_section

SCHEMA = {"type": "object", "properties": {
    "items": {"type": "array", "minItems": 2, "items": {"type": "object", "properties": {
        "cat": {"type": "string", "enum": ["搞笑", "唱歌"]}, "score": {"type": "integer", "minimum": 1, "maximum": 10}},
        "required": ["cat", "score"]}}}, "required": ["items"]}
GOOD = {"items": [{"cat": "搞笑", "score": 8}, {"cat": "唱歌", "score": 5}]}


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["title"]["samples_file"] = str(tmp_path / "samples.txt")
    return cfg


def _client(spec_name: str, cfg: dict, handler, monkeypatch) -> llm.OpenAICompat:
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    c = llm.OpenAICompat(llm.model_spec(cfg, spec_name), spec_name, "https://x/v1", "k", "local")
    c.client = httpx.Client(transport=httpx.MockTransport(handler))
    return c


def _reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 10, "completion_tokens": 5}})


def test_schema_fallback_and_fence(tmp_path, monkeypatch):
    """服务端不认 json_schema（deepseek 报 400）就退回 json_object；带 ```json 围栏的输出也能解析。"""
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body["response_format"]["type"])
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": {"message": "This response_format type is unavailable now"}})
        return _reply("```json\n" + json.dumps(GOOD, ensure_ascii=False) + "\n```")

    c = _client("qwen-flash", _cfg(tmp_path), handler, monkeypatch)
    assert c.chat_json("s", "u", SCHEMA) == GOOD
    assert seen == ["json_schema", "json_object"] and c.mode == "json_object"
    assert c.chat_json("s", "u", SCHEMA) == GOOD and seen[-1] == "json_object"  # 之后直接用 json_object
    assert c.usage["calls"] == 2


def test_invalid_output_retries_with_error(tmp_path, monkeypatch):
    """json_object 只保证是 JSON：字段不合 schema（enum 外、数组太短、标题是数字）把错误发回去重来。"""
    outs = iter([{"items": [{"cat": "名场面", "score": 8}]}, GOOD])
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return _reply(json.dumps(next(outs), ensure_ascii=False))

    c = _client("deepseek", _cfg(tmp_path), handler, monkeypatch)
    assert c.chat_json("s", "u", SCHEMA) == GOOD
    fix = bodies[1]["messages"][-1]["content"]
    assert "不在可选值里" in fix and "至少要 2 个" in fix
    assert llm.validate({"titles": [1.0, "a"]}, {"type": "object", "properties": {
        "titles": {"type": "array", "items": {"type": "string"}}}}) == ["$.titles[0] 不是字符串：1.0"]

    # 看图模型把对象包进数组：拆出来；外层一直不是对象就报错，不把数组当结果交出去（cover.py 会按字典取）
    outs = iter(["[" + json.dumps(GOOD) + "]", "[1, 2]", "[1, 2]", "[1, 2]"])
    c = _client("qwen-flash", _cfg(tmp_path), lambda req: _reply(next(outs)), monkeypatch)
    assert c.chat_json("s", "u", SCHEMA) == GOOD
    with pytest.raises(llm.LLMError):
        c.chat_json("s", "u", SCHEMA)


def test_rate_limit_backoff_and_no_temperature(tmp_path, monkeypatch):
    """429 退避重试；kimi 不接受自定义温度，请求里不带；百炼的 enable_thinking=false 并进请求体。"""
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) < 3:
            return httpx.Response(429, json={"error": "Throttling"})
        return _reply(json.dumps(GOOD, ensure_ascii=False))

    c = _client("kimi", _cfg(tmp_path), handler, monkeypatch)
    assert c.chat_json("s", "u", SCHEMA, temperature=0.8) == GOOD
    assert len(calls) == 3
    assert "temperature" not in calls[-1] and calls[-1]["enable_thinking"] is False
    assert calls[-1]["response_format"]["type"] == "json_object"


def test_make_llm_and_overrides(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(config, "_local_secrets", lambda path=None: {
        "aliyun": {"api_key": "local-k", "base_url": "https://ws-1.ap-southeast-1.maas.aliyuncs.com/api/v1"}})
    m = llm.make_llm(cfg, "highlight")
    assert isinstance(m, llm.OpenAICompat) and m.model == "deepseek-v4.1-flash"
    assert m.base == "https://ws-1.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1" and m.key_source == "local"
    apply_overrides(cfg, "title=glm,local")  # 不写环节 = 定位和标题都换
    assert (cfg["llm"]["highlight"], cfg["llm"]["title"]) == ("local", "local")
    o = llm.make_llm(cfg, "highlight")
    assert isinstance(o, llm.Ollama) and o.model == cfg["llm"]["model"]
    assert llm.make_llm(cfg, "cover").model == "qwen3.8-flash"
    assert llm.ollama_models(cfg) == [cfg["llm"]["model"]]
    with pytest.raises(SystemExit):
        apply_overrides(cfg, "封面=glm")
    with pytest.raises(SystemExit):
        apply_overrides(cfg, "nosuch")


def test_bypass_proxy():
    """本机、局域网、没有点的机器名不走系统代理；线上的照旧。"""
    for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:8766", "http://192.168.1.5:11434",
                "http://10.0.0.2", "http://desktop-abc:11434", "127.0.0.1:8770"):
        assert config.bypass_proxy(url), url
    for url in ("https://api.example.com", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "http://8.8.8.8"):
        assert not config.bypass_proxy(url), url


def test_ollama_unload_others_tolerates_bad_reply(tmp_path, monkeypatch):
    """Ollama 没开、系统代理替它回了个空的 502：当没有模型，不让跟直播崩掉。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    o = llm.Ollama(_cfg(tmp_path))
    assert o.client.trust_env is False  # 127.0.0.1 不绕到代理
    for resp in (httpx.Response(502, content=b""), httpx.Response(200, content=b"<html>"),
                 httpx.Response(200, json=["不是字典"]), httpx.Response(200, json={"models": None})):
        o.client = httpx.Client(transport=httpx.MockTransport(lambda req, r=resp: r))
        assert o.unload_others() == []
        with pytest.raises(llm.LLMError):
            o.check()

    # 正常的：踢掉不用的，留下要用的；踢的时候出错也只是跳过
    posted = []

    def handler(req):
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "a"}, {"name": "b"}, {"name": "c"}]})
        name = json.loads(req.content)["model"]
        posted.append(name)
        if name == "c":
            raise httpx.ConnectError("断了")
        return httpx.Response(200, json={})

    o.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert o.unload_others(keep=("a",)) == ["b"] and posted == ["b", "c"]


def test_env_key_fills_blank_in_secrets_file(tmp_path, monkeypatch):
    """密钥文件照模板留空的 api_key 不挡环境变量；填了的以文件为准。"""
    from asoul_cut import config
    f = tmp_path / "secrets.toml"
    f.write_text('[aliyun]\napi_key = ""\nbase_url = "https://x"\n[volcengine]\napi_key = "文件里的"\n', encoding="utf-8")
    monkeypatch.setenv("ALIYUN_API_KEY", "环境里的")
    monkeypatch.setenv("VOLCENGINE_API_KEY", "环境里的")
    sec = config.load_secrets(f)
    assert sec["aliyun"] == {"api_key": "环境里的", "base_url": "https://x"} and sec["volcengine"]["api_key"] == "文件里的"
