"""云端服务没钱 / 失败时提醒人、停在哪记下来、人点「继续」后接着做。

- classify：按 HTTP 状态码、服务给的错误码和原话分三类：money 余额不足 / 欠费 / 免费额度用完，key key 不对 / 没开通，
都不是返回 ""（多半是请求本身的问题，比如内容审核没过，不算服务出问题）。
- 火山（asr/volcengine.ApiError）、大模型（llm.LLMError）报错时带上 kind、provider，调用的地方用 of_exc 认出来。
- 记在 data/api_outages.json：每家服务一条（几个进程都写：跟直播的子进程、审核页面，所以带文件锁），
  带受影响的部分 affected：跟直播（哪个录播、停在哪，type = follow）、出片 / 起标题 / 处理录播（再做一次要的参数 redo）。
  这家服务第一次出问题（或者换了一类问题）时写一行错误日志、发群通知（notify 的 api 事件）。
- 恢复：运行状态页「已充值，继续」→ probe 试一下（火山送 1 秒静音、大模型问一个字，几乎不花钱）→ 通了 clear，
  审核页面把 affected 补做（server.py）。temp 类的跟直播自己会接着重试，成了就 resolve 掉自己那一条，
  这家没别的受影响的了就整条去掉。
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from .config import resolve_path

FILE = "data/api_outages.json"
BLOCKED_EXIT = 75  # 跟直播因为云端服务没钱 / 失败停下来的退出码（接收端认它，标成「等恢复」）

KINDS = {"money": "余额不足 / 欠费", "key": "key 不对或者没开通", "temp": "连不上 / 服务出错"}
BUTTON = {"money": "已充值，继续", "key": "已换好 key，继续", "temp": "现在重试"}
SERVICES = {"volcengine": "火山引擎（转写）", "aliyun": "阿里百炼（选片、标题、封面）"}
_HELP_MONEY = {
    "volcengine": "去火山引擎控制台的「费用中心」充值（豆包录音文件识别是按量付费的）",
    "aliyun": "去阿里云控制台的「费用与成本」充值（看你的 key 是国内站还是国际站）；"
              "百炼开着「仅使用免费额度」时，免费额度用完也是这样，到百炼控制台关掉它",
}
_HELP = {"key": "到左边「设置」第 1 步换 key、点「测试」；也可能是控制台里还没开通这项服务",
         "temp": "多半是网络或者服务那边一时出错，等一会儿再试"}

_RATE = re.compile(r"rate.?quota|rate.?limit|throttl|qps|concurren|frequen|too many requests|频率|并发|限流", re.I)
_MONEY = re.compile(r"arrear|overdue|insufficient|balance|quota|recharge|payment|billing|FreeTierOnly|"
                    r"欠费|余额|额度|充值|停服|账户.{0,4}(冻结|异常)", re.I)
_KEY = re.compile(r"invalid.{0,12}(api.?key|token|key|credential)|unauthori[sz]ed|access.?denied|forbidden|"
                  r"not.{0,12}(activated|opened|purchased|subscribed)|Unpurchased|未开通|未授权|鉴权|无权限|没有权限", re.I)
_TEMP = re.compile(r"timeout|timed out|temporar|unavailable|busy|overload|繁忙|超时|稍后", re.I)


def classify(status: int | None, code: str = "", message: str = "") -> str:
    """服务出了什么问题：money / key / temp；看不出是服务的问题返回 ""。status 是 HTTP 状态码（连不上 = None / 0）。"""
    text = f"{code} {message}"
    rate = bool(_RATE.search(text))
    if _MONEY.search(text) and not rate:
        return "money"
    if status in (401, 403) or _KEY.search(text):
        return "key"
    if not status or status in (408, 409, 425, 429) or status >= 500 or rate or _TEMP.search(text):
        return "temp"
    return ""


def of_exc(e: BaseException | None) -> dict | None:
    """异常（连同它的 __cause__ / __context__ 链）里有没有服务出问题的分类：{provider, kind, message, model}，没有返回 None。"""
    seen: set[int] = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        kind = getattr(e, "kind", "")
        if kind in KINDS:
            return {"provider": getattr(e, "provider", "") or "", "kind": kind, "message": str(e),
                    "model": getattr(e, "model", "") or ""}
        e = e.__cause__ or e.__context__
    return None


def service(provider: str) -> str:
    return SERVICES.get(provider, provider or "云端服务")


def help_text(kind: str, provider: str) -> str:
    if kind == "money":
        return _HELP_MONEY.get(provider, "去这家服务的控制台充值")
    return _HELP.get(kind, "")


def path(cfg: dict) -> Path:
    return resolve_path(cfg.get("paths", {}).get("outages") or FILE)


@contextmanager
def _locked(p: Path):
    """几个进程（跟直播的子进程、审核页面）都会改这个文件：旁边一个 .lock 文件加锁；5 秒拿不到也照样做（不能为这个卡住流水线）。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p.with_suffix(".lock"), "a+")
    got = False
    try:
        if os.name == "nt":
            import msvcrt

            for _ in range(200):
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    got = True
                    break
                except OSError:
                    time.sleep(0.025)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)
            got = True
        yield
    finally:
        if got and os.name == "nt":
            import msvcrt

            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        f.close()


def _load(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(p: Path, d: dict) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _clip(s: str, n: int = 400) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n] + "…"


def _say(text: str, log) -> None:
    if log is not None:
        log(text)
        return
    from . import runtime

    runtime.emit(text, "系统", "err")


def report(cfg: dict, provider: str, kind: str, message: str, *, model: str = "", affected: dict | None = None,
           note: str = "", log=None) -> dict:
    """记一次失败。affected：受影响的部分 {key, type, what, work?, redo?}，同一个 key 只留最新的。
    这家服务第一次出问题（或者换了一类问题）时写一行错误日志、发群通知。返回这家服务的记录。"""
    provider = provider or "unknown"
    now = time.time()
    p = path(cfg)
    with _locked(p):
        d = _load(p)
        rec = d.get(provider)
        fresh = not isinstance(rec, dict) or rec.get("kind") != kind
        if fresh:
            rec = {"provider": provider, "kind": kind, "since": now, "count": 0, "affected": []}
        rec.update(message=_clip(message), last=now, count=int(rec.get("count", 0)) + 1)
        if model:
            rec["model"] = model
        if note:
            rec["note"] = note
        if affected:
            rec["affected"] = [a for a in rec.get("affected", []) if a.get("key") != affected.get("key")]
            rec["affected"].append({**affected, "at": now})
        d[provider] = rec
        _save(p, d)
    if fresh:
        text = f"{service(provider)}{KINDS.get(kind, kind)}：{_clip(message, 160)}"
        _say(f"API 出问题了：{text}。{help_text(kind, provider)}，弄好后在「运行状态」点「{BUTTON.get(kind, '继续')}」", log)
        try:
            from . import notify

            what = f"（{affected['what']}）" if affected and affected.get("what") else ""
            notify.send(cfg, "api", f"API 出问题了：{text}{what}。{help_text(kind, provider)}，"
                                    f"弄好后在切片工具「运行状态」点「{BUTTON.get(kind, '继续')}」")
        except Exception:  # noqa: BLE001 — 通知发不出去不能挡流水线
            pass
    return rec


def resolve(cfg: dict, provider: str, key: str) -> None:
    """受影响的某一项自己恢复了（temp 类自动重试成了）：去掉它；这家服务没别的受影响的、又是 temp 类，整条去掉。"""
    p = path(cfg)
    if not p.exists():
        return
    with _locked(p):
        d = _load(p)
        rec = d.get(provider)
        if not isinstance(rec, dict):
            return
        left = [a for a in rec.get("affected", []) if a.get("key") != key]
        if len(left) == len(rec.get("affected", [])):
            return
        rec["affected"] = left
        if not left and rec.get("kind") == "temp":
            d.pop(provider, None)
        _save(p, d)


def get(cfg: dict, provider: str) -> dict | None:
    rec = _load(path(cfg)).get(provider)
    return rec if isinstance(rec, dict) else None


def blocked(cfg: dict, provider: str) -> bool:
    """这家服务现在是没钱 / key 不对（重试也没用，要等人弄好点「继续」）。"""
    rec = get(cfg, provider)
    return bool(rec and rec.get("kind") in ("money", "key"))


def clear(cfg: dict, provider: str) -> dict | None:
    """去掉这家服务的记录，返回原来的（里面的 affected 是要补做的）。"""
    p = path(cfg)
    if not p.exists():
        return None
    with _locked(p):
        d = _load(p)
        rec = d.pop(provider, None)
        if rec is not None:
            _save(p, d)
    return rec if isinstance(rec, dict) else None


def active(cfg: dict) -> list[dict]:
    """页面上显示的：每家出问题的服务一条，带上中文的说法、怎么办、按钮上写什么。"""
    out = []
    for prov, rec in sorted(_load(path(cfg)).items(), key=lambda x: x[1].get("since", 0) if isinstance(x[1], dict) else 0):
        if not isinstance(rec, dict):
            continue
        kind = rec.get("kind", "")
        out.append({**rec, "provider": prov, "service": service(prov), "kind_label": KINDS.get(kind, kind),
                    "help": help_text(kind, prov), "button": BUTTON.get(kind, "继续")})
    return out


def probe(cfg: dict, provider: str) -> str:
    """恢复前先试一下这家服务（几乎不花钱）：通了返回一句话；不通抛 RuntimeError，说哪里还不行。"""
    if provider == "volcengine":
        from . import setup

        return setup.test_key(cfg, "volcengine")
    from .llm import LLMError, make_llm, model_spec

    for task in ("highlight", "title", "topics", "check", "correct", "cover"):
        name = cfg.get("llm", {}).get(task)
        try:
            spec = model_spec(cfg, name)
        except Exception:  # noqa: BLE001 — 这个环节没配好，看下一个
            continue
        if spec.get("provider") != provider or spec.get("backend") == "ollama":
            continue
        m = make_llm(cfg, task)
        body = {"model": m.model, "messages": [{"role": "user", "content": "1"}], "max_tokens": 1, **getattr(m, "extra", {})}
        try:
            m._post(body)  # 不用 chat_json：不要 JSON、不校验，只看服务通不通
        except LLMError as e:
            raise RuntimeError(str(e)) from None
        return f"{service(provider)}能用了（{m.name} 问了一个字试的）"
    raise RuntimeError(f"没找到用 {provider} 的环节，没法试；在「设置」里点「测试」看看")
