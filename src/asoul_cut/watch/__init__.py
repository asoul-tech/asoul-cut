"""看直播服务（asoul-cut watch，默认端口 8772）：在切片工具里看正在录的直播，能选最近录的文件往回看。

关掉它 = 停止看直播（双击 start_watch.cmd 一样），页面上也能停。
- 不从 B 站再拉一份流（2K 原画约 27 Mbps，再拉一份带宽翻倍、可能拖累录制），追着读录播目录里正在写的文件（flvtail.py）；
只问一下它的状态接口拿主播名、画质，
  正在写哪个文件按录播目录扫出来（录播姬录的也能看）；
- 最近录的文件一个个列出来、人自己选看哪个，放到正在写的那个的最后就接着追。

这个文件只放主服务要用的几个小函数（审核页面「看直播」跳转、启动）；服务本身在 service.py。
"""

from __future__ import annotations

import time

_cache: dict[str, tuple[float, dict | None]] = {}
SERVICE = "asoul-cut-watch"


def url(cfg: dict) -> str:
    from ..runtime import _url

    w = cfg["watch"]
    return _url(w.get("host") or "127.0.0.1", w["port"])


def probe(cfg: dict, ttl: float = 3.0, timeout: float = 0.8) -> dict | None:
    """看直播服务的 /api/ping（短超时、缓存几秒）；None = 没在跑。"""
    key = url(cfg)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    import httpx

    from ..config import bypass_proxy

    try:
        r = httpx.get(f"{key}/api/ping", timeout=timeout, trust_env=not bypass_proxy(key))
        d = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        d = None
    d = d if isinstance(d, dict) and d.get("service") == SERVICE else None
    _cache[key] = (time.time(), d)
    return d


def launch(cfg: dict, config_path: str | None = None, wait: float = 15.0) -> str:
    """把看直播服务拉起来：单独一个命令行窗口（标题 asoul-cut watch，关掉它 = 停止看直播；
    等它能连上再返回（页面马上跳过去）。已经在跑就不再开。"""
    if probe(cfg, ttl=0) is not None:
        return "看直播服务已经在运行了"
    from ..launcher import _new_window

    _new_window("asoul-cut watch", ["watch", "--no-browser"], config_path or cfg.get("_config_path") or None)
    deadline = time.time() + wait
    while time.time() < deadline:
        if probe(cfg, ttl=0) is not None:
            return "看直播服务起来了（单独一个命令行窗口，关掉它 = 停止看直播）"
        time.sleep(0.4)
    raise RuntimeError(f"等了 {wait:.0f} 秒还没起来，看一下「asoul-cut watch」那个命令行窗口里的报错")
