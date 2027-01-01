"""LLM / VLM 客户端：本地 Ollama 和 OpenAI 兼容的云端接口（阿里百炼、阶跃、DeepSeek 等），用法一样（check / chat_json）。

各环节用哪个模型在配置里选（llm.highlight / title / cover / check / correct / topics / proof，填 [models] 里的名字），统一用 make_llm(cfg, 环节) 创建；
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from pathlib import Path

import httpx

from . import outage, usage
from .config import bypass_proxy, secret_section

# qwen-asr 等依赖会打开全局 INFO 日志，压掉 httpx 的逐请求输出
logging.getLogger("httpx").setLevel(logging.WARNING)

# 阿里百炼国际站（新加坡）的 OpenAI 兼容地址；secrets 里配了工作空间地址时优先用那个
ALIYUN_COMPAT = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"


class LLMError(RuntimeError):
    """kind：云端服务出问题时的分类（outage.KINDS：money 没钱 / key 不对或没开通 / temp 连不上、服务出错），
    别的错（输出不合格、没配 key 之类）是空的；provider、model 是哪家服务、哪个模型。"""

    def __init__(self, msg: str = "", kind: str = "", provider: str = "", model: str = "", rejected: str = ""):
        super().__init__(msg)
        self.kind, self.provider, self.model = kind, provider, model
        self.rejected = rejected  # 内容审核没过时是服务的原话（见 REJECT_MARKS），别的错是空的


# 内容审核没过：请求本身被拒，过一会儿再问、换个时间重问都一样。各家 OpenAI 兼容接口的错误码 / 原话里认这些：百炼 data_inspection_failed、OpenAI / Azure / Moonshot content_filter、
# OpenAI content_policy_violation、DeepSeek 官方 Content Exists Risk、智谱「不安全或敏感内容」
REJECT_MARKS = ("data_inspection_failed", "content_filter", "content_policy_violation", "content exists risk",
                "inappropriate content", "不安全或敏感内容")


def _is_reject(status: int, code: str, msg: str) -> bool:
    text = f"{code} {msg}".lower()
    return status == 400 and any(m in text for m in REJECT_MARKS)


def rejected(e: BaseException | None) -> str:
    """异常（连同 __cause__ / __context__ 链）是不是内容审核没过：是就返回服务的原话（截短），不是返回 ""。"""
    seen: set[int] = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        why = getattr(e, "rejected", "")
        if why:
            return str(why)
        e = e.__cause__ or e.__context__
    return ""


def _error_of(r: httpx.Response) -> tuple[str, str]:
    """返回体里的错误码和原话（OpenAI 兼容的 {"error": {code, message}}，百炼原生的 {code, message}）。"""
    try:
        j = r.json()
    except ValueError:
        return "", r.text[:300]
    e = j.get("error") if isinstance(j, dict) else None
    if isinstance(e, dict):
        return str(e.get("code") or e.get("type") or ""), str(e.get("message") or "")
    if isinstance(j, dict):
        return str(j.get("code") or ""), str(j.get("message") or "")
    return "", r.text[:300]


class Ollama:
    concurrency = 1  # 本地一张显卡，一次只跑一个

    def __init__(self, cfg: dict, model: str | None = None, name: str = "local"):
        c = cfg["llm"]
        self.host = c["host"].rstrip("/")
        self.model = model or c["model"]
        self.num_ctx = c["num_ctx"]
        self.temperature = c["temperature"]
        self.client = httpx.Client(timeout=c["timeout"], trust_env=not bypass_proxy(self.host))  # 本机的不走系统代理
        self.name = name
        self.label = f"{name}（Ollama {self.model}）"
        self.meter: usage.Meter | None = None  # make_llm 挂上：每调一次记用量（本地，费用 0）

    def check(self) -> None:
        try:
            tags = self.client.get(f"{self.host}/api/tags").json()
        except httpx.HTTPError as e:
            raise LLMError(f"连不上 Ollama（{self.host}），先启动 Ollama，或者换云端模型（--llm deepseek）：{e}") from e
        except ValueError as e:  # 有东西回了话、但不是 Ollama（端口被别的程序占了，或者走了代理）
            raise LLMError(f"{self.host} 回的不是 Ollama 的应答：确认 Ollama 开着、地址（llm.host）没填错") from e
        names = {m["name"] for m in (tags.get("models") or [] if isinstance(tags, dict) else [])}
        if self.model not in names and f"{self.model}:latest" not in names:
            raise LLMError(f"Ollama 里没有模型 {self.model}，先执行：ollama pull {self.model}")

    def unload_others(self, keep: tuple[str, ...] = ()) -> list[str]:
        """把 Ollama 里常驻的其他模型踢出显存（和 ASR 抢显存时，Windows 会溢出到共享内存，慢几十倍）。

        只是顺手腾显存：Ollama 没开、回的不是 JSON（端口被别的程序占了、代理回了 502）都当没有模型，不报错，
        不然跟直播、转写一开头就崩。"""
        try:
            r = self.client.get(f"{self.host}/api/ps")
            d = r.json() if r.status_code == 200 else {}
            running = [m["name"] for m in (d.get("models") or [] if isinstance(d, dict) else [])
                       if isinstance(m, dict) and m.get("name")]
        except (httpx.HTTPError, ValueError):
            return []
        out = []
        for name in running:
            if name in keep:
                continue
            try:
                self.client.post(f"{self.host}/api/generate", json={"model": name, "keep_alive": 0})
            except httpx.HTTPError:
                continue
            out.append(name)
        return out

    def chat_json(self, system: str, user: str, schema: dict, images: list[Path] | None = None,
                  temperature: float | None = None, keep_alive: str | int = "15m") -> dict:
        msg: dict = {"role": "user", "content": user}
        if images:
            msg["images"] = [base64.b64encode(Path(p).read_bytes()).decode() for p in images]
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, msg],
            "format": schema,
            "think": False,
            "stream": False,
            "keep_alive": keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
                "num_predict": 4096,  # 防止个别模型停不下来
                "temperature": self.temperature if temperature is None else temperature,
            },
        }
        last_err = None
        for _ in range(2):
            r = self.client.post(f"{self.host}/api/chat", json=body)
            if r.status_code != 200:
                raise LLMError(f"Ollama 返回 {r.status_code}: {r.text[:300]}")
            d = r.json()
            if self.meter:
                self.meter.llm(d.get("prompt_eval_count") or 0, d.get("eval_count") or 0)
            content = d["message"]["content"]
            try:
                return json.loads(content)
            except json.JSONDecodeError as e:
                last_err = e
        raise LLMError(f"模型输出不是合法 JSON: {last_err}")


def validate(obj, schema: dict, path: str = "$") -> list[str]:
    """按 JSON Schema 检查模型输出（只覆盖项目里用到的：type / required / properties / items / enum /
    minimum / maximum / minItems / maxItems）。云端 json_object 模式只保证是 JSON，字段对不对要自己查。"""
    errs: list[str] = []
    t = schema.get("type")
    if t == "object":
        if not isinstance(obj, dict):
            return [f"{path} 不是对象"]
        errs += [f"{path}.{k} 缺失" for k in schema.get("required", []) if k not in obj]
        for k, sub in schema.get("properties", {}).items():
            if k in obj:
                errs += validate(obj[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(obj, list):
            return [f"{path} 不是数组"]
        if len(obj) < schema.get("minItems", 0):
            errs.append(f"{path} 至少要 {schema['minItems']} 个，只有 {len(obj)} 个")
        if "maxItems" in schema and len(obj) > schema["maxItems"]:
            errs.append(f"{path} 最多 {schema['maxItems']} 个，给了 {len(obj)} 个")
        for i, x in enumerate(obj):
            errs += validate(x, schema.get("items", {}), f"{path}[{i}]")
    elif t == "integer":
        if isinstance(obj, bool) or not isinstance(obj, int):
            return [f"{path} 不是整数：{obj!r}"]
        if "minimum" in schema and obj < schema["minimum"]:
            errs.append(f"{path} 小于 {schema['minimum']}")
        if "maximum" in schema and obj > schema["maximum"]:
            errs.append(f"{path} 大于 {schema['maximum']}")
    elif t == "string":
        if not isinstance(obj, str):
            return [f"{path} 不是字符串：{obj!r}"]
    elif t == "boolean":
        if not isinstance(obj, bool):
            return [f"{path} 不是 true / false"]
    if "enum" in schema and obj not in schema["enum"]:
        errs.append(f"{path} 不在可选值里：{obj!r}")
    return errs


def parse_json(text: str | None):
    """模型输出转 JSON：去掉 ```json 围栏；前后有多余文字时取最外层的 {...}。"""
    if not text:
        raise ValueError("空输出")
    t = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", text.strip()))
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            return json.loads(m.group(0))
        raise


class OpenAICompat:
    """OpenAI 兼容的 /chat/completions。结构化输出先用 json_schema，服务端不认（400）就退回 json_object；
    内容按 schema 校验，不合格把错误发回去让模型重来（最多 max_attempts 次）；429 / 5xx / 超时指数退避。"""

    def __init__(self, spec: dict, name: str, base_url: str, api_key: str, key_source: str, timeout: float = 300):
        self.spec = spec
        self.name = name
        self.model = spec["model"]
        self.base = base_url.rstrip("/")
        self._key = api_key
        self.key_source = key_source
        self.mode = spec.get("response_format", "json_schema")
        self.max_tokens = spec.get("max_tokens", 4096)
        self.max_attempts = spec.get("max_attempts", 3)
        self.extra = spec.get("extra", {})
        self.concurrency = spec.get("concurrency", 4)
        self.client = httpx.Client(timeout=timeout, trust_env=not bypass_proxy(self.base))  # base_url 配成本机的（LM Studio 等）不走系统代理
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self._lock = threading.Lock()
        self.meter: usage.Meter | None = None  # make_llm 挂上：每次请求成功按返回的 usage 记账（重试的那几次也收费，也记）
        src = {"local": "本机 key"}.get(key_source, "没有 key")
        self.label = f"{name}（{self.model}，{src}）"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._key}"}

    def _need_key(self) -> None:
        if not self._key:
            raise LLMError(f"模型 {self.name} 要 {self.spec['provider']} 的 API key：写进 secrets.toml 的 "
                           f"[{self.spec['secret']}] api_key；也可以 --llm local 用本地 Ollama")

    def check(self) -> None:
        self._need_key()
        try:
            r = self.client.get(f"{self.base}/models", headers=self._headers())
        except httpx.HTTPError as e:
            raise self._fail(f"连不上 {self.base}：{e}", "temp") from e
        if r.status_code in (401, 403):
            raise self._fail(f"{self.spec['provider']} 的 API key 无效（HTTP {r.status_code}，来自{self.label}）", "key")

    def unload_others(self, keep: tuple[str, ...] = ()) -> list[str]:
        return []

    def _fail(self, msg: str, kind: str) -> LLMError:
        """服务出问题的错（带 outage 的分类，跟直播、出片任务据此停下来等人点「继续」）。"""
        return LLMError(msg, kind=kind, provider=self.spec.get("provider", ""), model=self.name)

    def _post(self, body: dict) -> dict:
        self._need_key()  # 没填 key 马上说：空的 key 发不出去，原来当成连不上重试一分钟（封面挑图白等）
        delay = 2.0
        for i in range(6):
            try:
                r = self.client.post(f"{self.base}/chat/completions", json=body, headers=self._headers())
            except httpx.HTTPError as e:
                if i == 5:
                    raise self._fail(f"请求 {self.base} 失败（重试了 5 次）：{e}", "temp") from e
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 200:
                return r.json()
            code, msg = _error_of(r)
            kind = outage.classify(r.status_code, code, msg)
            if kind == "money":  # 欠费、免费额度用完：重试也没用
                raise self._fail(f"{self.label}：{outage.KINDS['money']}（HTTP {r.status_code}，{code}）：{msg[:200]}", "money")
            if r.status_code in (429, 500, 502, 503, 504) and i < 5:
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code in (401, 403):
                hint = ("；阿里的 key 和 base_url 要是同一个站：国内百炼的 key 要在 [aliyun] 填 base_url = "
                        '"https://dashscope.aliyuncs.com/api/v1"，留空是国际站（新加坡）') if self.spec.get("provider") == "aliyun" else ""
                raise self._fail(f"{self.label} 的 API key 不对或没权限（HTTP {r.status_code}，地址 {self.base}）{hint}", "key")
            if r.status_code == 404 or (r.status_code == 400 and "model" in r.text[:300].lower()):
                raise self._fail(f"{self.label} 调不通（HTTP {r.status_code}）：多半是这个站没有这个模型或者没开通，"
                                 f"去控制台开通，或者 [llm] 换一个模型（asoul-cut models 看可选的）。原文：{r.text[:200]}", "key")
            if kind == "temp":
                raise self._fail(f"{self.name} 返回 HTTP {r.status_code}（重试了 5 次）：{r.text[:300]}", "temp")
            # 请求本身的问题（比如内容审核没过：带上 rejected，选片那边认它跳过这一段，见 rejected()）
            raise LLMError(f"{self.name} 返回 HTTP {r.status_code}：{r.text[:300]}", provider=self.spec.get("provider", ""), model=self.name,
                           rejected=(msg or code)[:200] if _is_reject(r.status_code, code, msg) else "")
        raise self._fail("重试次数用完", "temp")

    def _format(self, schema: dict) -> dict:
        if self.mode == "json_schema":
            return {"type": "json_schema", "json_schema": {"name": "output", "schema": schema, "strict": False}}
        return {"type": "json_object"}

    def chat_json(self, system: str, user: str, schema: dict, images: list[Path] | None = None,
                  temperature: float | None = None, keep_alive: str | int | None = None) -> dict:
        if images:
            umsg: dict = {"role": "user", "content": [{"type": "text", "text": user}] + [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(Path(p).read_bytes()).decode()}}
                for p in images]}
        else:
            umsg = {"role": "user", "content": user}
        body: dict = {"model": self.model, "messages": [{"role": "system", "content": system}, umsg],
                      "max_tokens": self.max_tokens, **self.extra}
        if self.spec.get("send_temperature", True):
            body["temperature"] = self.spec.get("temperature", 0.3) if temperature is None else temperature
        last_obj, last_err = None, None
        for _ in range(self.max_attempts):
            body["response_format"] = self._format(schema)
            try:
                j = self._post(body)
            except LLMError as e:
                # 服务端不认 json_schema（如 deepseek）：以后都用 json_object，这次不算一次尝试
                if body["response_format"]["type"] == "json_schema" and "HTTP 400" in str(e) \
                        and re.search(r"response_format|json_schema|schema", str(e), re.I):
                    self.mode = "json_object"
                    body["response_format"] = self._format(schema)
                    j = self._post(body)
                else:
                    raise
            u = j.get("usage") or {}
            with self._lock:
                self.usage["calls"] += 1
                self.usage["prompt_tokens"] += u.get("prompt_tokens") or 0
                self.usage["completion_tokens"] += u.get("completion_tokens") or 0
            if self.meter:
                self.meter.llm(u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0,
                               (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            ch = j["choices"][0]
            content = ch["message"].get("content")
            try:
                obj = parse_json(content)
            except (ValueError, json.JSONDecodeError) as e:
                last_err = f"{e}（finish_reason={ch.get('finish_reason')}，开头：{str(content)[:80]!r}）"
                continue
            if isinstance(obj, list) and len(obj) == 1 and isinstance(obj[0], dict):
                obj = obj[0]  # 看图模型偶尔把对象包进数组：[{"best": 3, ...}]
            errs = validate(obj, schema)
            if not errs:
                return obj
            if isinstance(obj, dict):  # 外层都不是对象的不留着当兜底
                last_obj = obj
            last_err = "；".join(errs[:5])
            body["messages"] = [body["messages"][0], umsg, {"role": "assistant", "content": content},
                                {"role": "user", "content": f"上面的 JSON 不符合要求：{last_err}。请按要求的格式重新完整输出 JSON。"}]
        if last_obj is not None:  # 重试完还是有字段不合格：照样返回，调用处本来就有容错
            return last_obj
        raise LLMError(f"{self.name} 的输出不是合法 JSON：{last_err}")


def model_spec(cfg: dict, name: str) -> dict:
    """[models] 里的一项，补上默认值：backend、Ollama 的模型名、provider 的 base_url / secret / extra。"""
    if name not in cfg["models"]:
        raise LLMError(f"没有叫 {name} 的模型，可选：{'、'.join(cfg['models'])}")
    spec = dict(cfg["models"][name])
    spec.setdefault("backend", "openai" if spec.get("provider") else "ollama")
    if spec["backend"] == "ollama":
        spec["model"] = spec.get("model") or (cfg["cover"]["vlm_model"] if spec.get("vision") else cfg["llm"]["model"])
        return spec
    prov = cfg["providers"].get(spec.get("provider", ""))
    if prov is None:
        raise LLMError(f"模型 {name} 的 provider {spec.get('provider')!r} 不在 [providers] 里")
    spec["secret"] = prov.get("secret", spec["provider"])
    spec["extra"] = {**prov.get("extra", {}), **spec.get("extra", {})}
    spec["base_url"] = prov.get("base_url", "")
    return spec


def provider_url(spec: dict, sec: dict) -> str:
    if spec["base_url"]:
        return spec["base_url"]
    if spec["provider"] == "aliyun":
        # secrets 里是 DashScope 原生地址（工作空间的 .../api/v1），换成同一域名下的 compatible-mode
        b = (sec.get("base_url") or "").rstrip("/")
        return re.sub(r"/api/v1$", "", b) + "/compatible-mode/v1" if b else ALIYUN_COMPAT
    raise LLMError(f"provider {spec['provider']} 没有配置 base_url")


def make_llm(cfg: dict, task: str, name: str | None = None):
    """task：config.LLM_TASKS 里的环节。name 给定时临时换模型（审核界面的下拉框）。
    挂上计量器（usage.Meter）：每次调用记用量和估算费用，记成建客户端时所在的那场录播 / 那条候选。"""
    name = name or cfg["llm"].get(task) or "local"
    spec = model_spec(cfg, name)
    if spec["backend"] == "ollama":
        c = Ollama(cfg, model=spec["model"], name=name)
        c.meter = usage.Meter(cfg, task, "ollama", c.model, local=True)
        return c
    sec, source = secret_section(cfg, spec["secret"])
    url = provider_url(spec, sec)
    c = OpenAICompat(spec, name, url, sec.get("api_key", ""), source, timeout=cfg["llm"]["timeout"])
    region = usage.region_of(cfg, url) if spec["provider"] == "aliyun" else ""
    c.meter = usage.Meter(cfg, task, spec["provider"], spec["model"], region=region)
    return c


def choices(cfg: dict, vision: bool = False) -> list[dict]:
    """审核界面下拉框用：可选模型、说明、key 从哪来（本地 Ollama 是 "ollama"，没有 key 是 ""）。"""
    out = []
    for name in cfg["models"]:
        spec = model_spec(cfg, name)
        if vision and not spec.get("vision"):
            continue
        source = "ollama" if spec["backend"] == "ollama" else secret_section(cfg, spec["secret"])[1]
        out.append({"name": name, "model": spec["model"], "desc": spec.get("desc", ""), "source": source})
    return out


def ollama_models(cfg: dict) -> list[str]:
    """各环节用到的 Ollama 模型（launcher 决定要不要开 Ollama、follow 释放显存时保留哪些）。"""
    tasks = (["highlight", "title"] + (["cover"] if cfg["cover"]["use_vlm"] else [])
             + (["check"] if cfg["title"].get("check") else []) + (["correct"] if cfg["correct"]["enabled"] else [])
             + (["proof"] if cfg["llm"].get("proof") in cfg["models"] else []))  # AI 校对没选模型（或者选的没了）就不用管
    out = []
    for t in tasks:
        spec = model_spec(cfg, cfg["llm"][t])
        if spec["backend"] == "ollama" and spec["model"] not in out:
            out.append(spec["model"])
    return out
