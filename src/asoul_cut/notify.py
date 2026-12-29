"""推送通知和磁盘空间。

通知发到飞书 / 企业微信 / 钉钉的群机器人（自定义机器人的 Webhook 地址，[notify] webhooks，可以几个），配了才发，发不出去只记一行日志：
- live_done：跟直播收尾了，这场出了几个候选
- disk：录播姬目录、工作目录所在的盘剩不到 min_free_gb（每 30 分钟看一次，一直不够的话 6 小时提醒一次）
机器人开了「签名校验」的（飞书、钉钉）填 [notify] secret；企业微信的地址里自带 key，不用签名。
地址等于群机器人的钥匙：只存这台电脑的 config.toml，日志、页面上只显示开头和最后几位。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import shutil
import threading
import time
import urllib.parse
from pathlib import Path

from .config import resolve_path

EVENTS = {"live_done": "跟直播收尾（出了几个候选）", "disk": "磁盘快满", "api": "火山 / 百炼没钱或失败"}
DISK_EVERY = 1800  # 秒：多久看一次磁盘
DISK_REPEAT = 6 * 3600  # 一直不够时隔多久再提醒
PREFIX = "【切片工具】"  # 每条通知的开头

_last: dict[str, float] = {}
_threads: list[threading.Thread] = []  # 后台在发的（flush 等它们发完）


def flush(timeout: float = 5.0) -> None:
    """等后台的通知发完（跟直播的子进程要退出前用：不然进程一退，通知线程跟着没了）。"""
    end = time.time() + timeout
    for t in list(_threads):
        t.join(max(0.0, end - time.time()))


def kind(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    if "feishu" in host or "larksuite" in host:
        return "feishu"
    if "qyapi.weixin" in host:
        return "wecom"
    if "dingtalk" in host:
        return "dingtalk"
    return "other"


KIND_NAME = {"feishu": "飞书", "wecom": "企业微信", "dingtalk": "钉钉", "other": "其他"}


def mask(url: str) -> str:
    """页面、日志上显示的地址：只留开头的网站和最后 4 位。"""
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}/…{url[-4:]}" if p.netloc else "…"


def _request(url: str, secret: str, text: str) -> tuple[str, dict]:
    """各家机器人的地址和消息体（文字消息）；有 secret 时按各家的规矩签名。"""
    k = kind(url)
    if k == "feishu":
        body: dict = {"msg_type": "text", "content": {"text": text}}
        if secret:  # 飞书：timestamp + "\n" + secret 当 key，对空串做 HmacSHA256
            ts = str(int(time.time()))
            sign = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode(), b"", hashlib.sha256).digest()).decode()
            body.update(timestamp=ts, sign=sign)
        return url, body
    if k == "dingtalk":
        if secret:  # 钉钉：secret 当 key，对 timestamp(毫秒) + "\n" + secret 做 HmacSHA256，放进地址
            ts = str(int(time.time() * 1000))
            sign = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()).decode()
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"timestamp": ts, "sign": sign})
        return url, {"msgtype": "text", "text": {"content": text}}
    if k == "wecom":
        return url, {"msgtype": "text", "text": {"content": text}}
    return url, {"text": text, "content": text}


def _post(url: str, body: dict) -> str:
    """发一条，返回空串 = 成功，不然是出错原因（各家都是 HTTP 200 + JSON 里的错误码）。"""
    import httpx

    try:
        r = httpx.post(url, json=body, timeout=10)
    except httpx.HTTPError as e:
        return f"连不上：{type(e).__name__}"
    if r.status_code >= 400:
        return f"HTTP {r.status_code}"
    try:
        d = r.json()
    except ValueError:
        return ""
    code = d.get("code", d.get("errcode", d.get("StatusCode", 0)))
    return "" if code in (0, None) else f"错误码 {code}：{d.get('msg') or d.get('errmsg') or ''}".strip()


def hooks(cfg: dict) -> list[str]:
    return [u.strip() for u in (cfg.get("notify", {}).get("webhooks") or []) if isinstance(u, str) and u.strip()]


def enabled(cfg: dict, event: str) -> bool:
    n = cfg.get("notify", {})
    return event in EVENTS and bool(hooks(cfg)) and event in (n.get("events") or list(EVENTS))


def send_now(cfg: dict, text: str, urls: list[str] | None = None, secret: str | None = None) -> list[dict]:
    """马上发（设置页「发一条试试」用）：返回每个地址的结果 [{url（遮住的）, kind, error}]。"""
    secret = cfg.get("notify", {}).get("secret", "") if secret is None else secret
    out = []
    for u in urls if urls is not None else hooks(cfg):
        url, body = _request(u, secret, text)
        out.append({"url": mask(u), "kind": KIND_NAME[kind(u)], "error": _post(url, body)})
    return out


def send(cfg: dict, event: str, text: str, log=None) -> bool:
    """后台发一条通知（这个事件开着、配了地址才发）；不等、不抛异常，发不出去记一行日志。返回发没发。"""
    if not enabled(cfg, event):
        return False
    text = f"{PREFIX}{text}"

    def run():
        for r in send_now(cfg, text):
            if r["error"]:
                say = log
                if say is None:
                    from . import runtime

                    def say(s, runtime=runtime):
                        runtime.emit(s, "系统", "warn")
                say(f"通知没发出去（{r['kind']} {r['url']}）：{r['error']}")

    t = threading.Thread(target=run, daemon=True, name="notify")
    _threads[:] = [x for x in _threads if x.is_alive()] + [t]
    t.start()
    return True


# ---------- 磁盘空间 ----------

def disks(cfg: dict) -> list[dict]:
    """录播姬目录、工作目录所在的盘还剩多少（同一个盘只算一次）：[{name, path, free_gb, total_gb, low}]。"""
    want = float(cfg.get("notify", {}).get("min_free_gb", 20) or 0)
    out, seen = [], set()
    for name, p in (("录播姬目录", cfg["hook"].get("recorder_dir") or ""), ("工作目录", cfg["paths"]["work_dir"])):
        if not p:
            continue
        path = resolve_path(p)
        probe = path
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            u = shutil.disk_usage(probe)
        except OSError:
            continue
        dev = Path(probe.anchor or probe).resolve().drive or str(probe.anchor)
        if dev in seen:
            continue
        seen.add(dev)
        free = u.free / 1024 ** 3
        out.append({"name": name, "path": str(path), "drive": dev, "free_gb": round(free, 1), "total_gb": round(u.total / 1024 ** 3, 1),
                    "low": want > 0 and free < want})
    return out


def disk_text(d: dict) -> str:
    return f"{d['name']}所在的 {d['drive'] or d['path']} 只剩 {d['free_gb']:g} GB（共 {d['total_gb']:g} GB）"


def check_disks(cfg: dict, log=None, now: float | None = None) -> list[dict]:
    """看一次磁盘；不够的写一行日志、发通知（一直不够的话 DISK_REPEAT 秒提醒一次）。返回不够的那些。"""
    now = time.time() if now is None else now
    low = [d for d in disks(cfg) if d["low"]]
    if not low:
        _last.pop("disk", None)
        return []
    last = _last.get("disk")
    if last is None or now - last >= DISK_REPEAT:
        _last["disk"] = now
        msg = "磁盘快满了：" + "；".join(disk_text(d) for d in low) + "。录播写满了会断，删掉不要的录播或换个盘"
        if log:
            log(msg)
        send(cfg, "disk", msg, log=log)
    return low


def start(cfg: dict, log=None, delay: float = 5.0) -> threading.Event:
    """后台线程：delay 秒后看一次磁盘，之后每 DISK_EVERY 秒一次。返回 Event，set() 就停。"""
    from . import runtime

    stop = threading.Event()
    say = log or (lambda s: runtime.emit(s, "系统", "warn"))

    def loop():
        runtime.set_source("系统")
        if stop.wait(delay):
            return
        while not stop.is_set():
            try:
                check_disks(cfg, log=say)
            except Exception as e:  # noqa: BLE001 — 看磁盘出错不能影响干活
                say(f"看磁盘空间出错（下次再看）：{e}")
            stop.wait(DISK_EVERY)

    threading.Thread(target=loop, daemon=True, name="disk-check").start()
    return stop
