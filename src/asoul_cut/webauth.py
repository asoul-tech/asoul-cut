"""网络访问和访问密码。

config.toml 的 [web] listen = "0.0.0.0" 让三个都听局域网
听了网络以后，谁能用：
- 这台电脑自己（来的地址是本机、Host 也是本机的名字）：照旧不用输密码。[web] trust_local = false 时也要输
  （放到服务器上、前面挡着反向代理时，所有请求都从 127.0.0.1 来，不能当成本机）。

  [web] session_days 天内这个浏览器不用再输。
  改了访问密码（或者 `asoul-cut web clear`）钥匙跟着换，输过的设备都要重输。
- 没设访问密码：别的设备一律挡掉，只能在这台电脑上用（听了网络也不会谁都能开）。

Host 不是本机名字的本机请求按别的设备算：挡 DNS 重绑定（恶意网页把自己的域名解析到 127.0.0.1，借这台电脑的浏览器来读页面）。

写成纯 ASGI 的（`Guard` / `gate`）：看直播、播原片是长时间的流，@app.middleware 那种包着流，浏览器断开时不好及时停（见 watch/service.py）。
"""

from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from .config import resolve_path

LOCAL_CLIENTS = ("127.0.0.1", "::1", "localhost", "testclient")  # 本机来的（testclient 是测试里的 TestClient）
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "testserver")    # 本机的名字（testserver 是 TestClient 默认的 Host）
LOOPBACK = ("127.0.0.1", "localhost", "::1", "")
COOKIE = "asoul_web"
KEY = "asoul_web"      # scope 里记这次请求算谁："local" 这台电脑自己 / "auth" 输过访问密码的
LOGIN, LOGOUT = "/login", "/logout"
PUBLIC = ("/ui/theme.css", "/ui/theme.js", "/ui/icon.svg", "/favicon.ico")  # 登录页自己要用的，不输密码也给
ITER = 240_000         # pbkdf2 轮数：验一次一两百毫秒，挡猜密码
MIN_LEN = 6
FAIL_MAX, FAIL_WIN = 5, 600  # 同一个地址 10 分钟里输错 5 次，先别试了
DENY = ("没设访问密码，只能在这台电脑上打开：要从别的电脑 / 手机打开，先在这台电脑上运行 asoul-cut web password 设一个访问密码")

_cache: dict[str, tuple[tuple, dict | None]] = {}
_fails: dict[str, list[float]] = {}
_lock = threading.Lock()


def _web(cfg: dict) -> dict:
    return cfg.get("web") or {}


def auth_file(cfg: dict) -> Path:
    return resolve_path(_web(cfg).get("auth_file") or "data/web_auth.json")


def _load(cfg: dict) -> dict | None:
    """访问密码文件（按修改时间缓存：命令行改了密码，开着的三个服务不用重启就认新的）；没设 / 读不出来 = None。"""
    f = auth_file(cfg)
    try:
        st = f.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(str(f))
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        d = d if isinstance(d, dict) and d.get("hash") and d.get("salt") and d.get("secret") else None
    except (OSError, ValueError):
        d = None
    _cache[str(f)] = (stamp, d)
    return d


def has_password(cfg: dict) -> bool:
    return _load(cfg) is not None


def _hash(pw: str, salt: bytes, n: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, n).hex()


def set_password(cfg: dict, pw: str) -> None:
    """设 / 改访问密码：新的盐、新的签名钥匙（输过的设备都要重输）。"""
    if len(pw) < MIN_LEN:
        raise ValueError(f"访问密码至少 {MIN_LEN} 位")
    salt = os.urandom(16)
    d = {"algo": "pbkdf2_sha256", "iter": ITER, "salt": salt.hex(), "hash": _hash(pw, salt, ITER),
         "secret": secrets.token_hex(32), "set_at": int(time.time())}
    f = auth_file(cfg)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    os.replace(tmp, f)
    _cache.pop(str(f), None)


def clear_password(cfg: dict) -> bool:
    """去掉访问密码（别的设备都打不开了）；原来有的返回 True。"""
    f = auth_file(cfg)
    had = f.exists()
    f.unlink(missing_ok=True)
    _cache.pop(str(f), None)
    return had


def verify(cfg: dict, pw: str) -> bool:
    d = _load(cfg)
    if not d:
        return False
    try:
        got = _hash(pw, bytes.fromhex(d["salt"]), int(d.get("iter") or ITER))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, str(d["hash"]))


def _sign(d: dict, body: str) -> str:
    return hmac.new(bytes.fromhex(d["secret"]), body.encode("ascii"), hashlib.sha256).hexdigest()[:40]


def session_days(cfg: dict) -> float:
    try:
        return max(float(_web(cfg).get("session_days") or 30), 0.01)
    except (TypeError, ValueError):
        return 30.0


def make_session(cfg: dict) -> str:
    d = _load(cfg)
    if not d:
        raise ValueError("还没设访问密码")
    body = f"{int(time.time() + session_days(cfg) * 86400)}.{secrets.token_hex(8)}"
    return f"{body}.{_sign(d, body)}"


def check_session(cfg: dict, token: str | None) -> bool:
    d = _load(cfg)
    if not d or not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    try:
        ok = hmac.compare_digest(_sign(d, f"{parts[0]}.{parts[1]}"), parts[2])
        return ok and int(parts[0]) > time.time()
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- 一次请求算谁

def _headers(scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}


def _cookie(hdr: dict, name: str = COOKIE) -> str | None:
    for part in hdr.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


def _hostname(hdr: dict) -> str:
    try:
        return (urlparse("//" + hdr.get("host", "")).hostname or "").lower()
    except ValueError:
        return ""


def _client(scope) -> str:
    return (scope.get("client") or ("",))[0]


def classify(cfg: dict, scope) -> str:
    """这次请求算谁：local 这台电脑自己 / auth 输过访问密码的 / login 要先输访问密码 / deny 没设访问密码，别的设备一律不让开。"""
    hdr = _headers(scope)
    if _client(scope) in LOCAL_CLIENTS and _hostname(hdr) in LOCAL_HOSTS and _web(cfg).get("trust_local", True):
        return "local"
    if check_session(cfg, _cookie(hdr)):
        return "auth"
    return "login" if has_password(cfg) else "deny"


def trusted(scope) -> bool:
    """「只许本机」的接口用：这台电脑自己，或者输过访问密码的（Guard 记在 scope 里）；没经过 Guard 的照原来只认本机地址。"""
    who = scope.get(KEY)
    if who is not None:
        return who in ("local", "auth")
    return _client(scope) in LOCAL_CLIENTS


def sibling(scope, port: int, local_url: str) -> str:
    """同一台电脑上另一个服务（录制 / 看直播 / 审核页面）的地址。这台电脑自己打开的照旧给 local_url（127.0.0.1）；
    别的设备打开的照这次请求用的主机名换个端口（不然跳到 127.0.0.1 去，是那台设备自己）。"""
    if scope.get(KEY) != "auth":
        return local_url
    host = _hostname(_headers(scope))
    if not host:
        return local_url
    h = f"[{host}]" if ":" in host else host
    return f"{scope.get('scheme') or 'http'}://{h}:{port}"


# ---------------------------------------------------------------- ASGI：挡一道 + 登录页

async def _send(send, status: int, body: bytes, headers: list | None = None) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers or []})
    await send({"type": "http.response.body", "body": body})


async def _json(send, status: int, data: dict, headers: list | None = None) -> None:
    await _send(send, status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                [(b"content-type", b"application/json; charset=utf-8"), (b"cache-control", b"no-store"), *(headers or [])])


def _set_cookie(scope, value: str, max_age: int) -> tuple[bytes, bytes]:
    v = f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
    if scope.get("scheme") == "https":
        v += "; Secure"
    return b"set-cookie", v.encode("latin-1")


def _safe_next(nxt: str) -> str:
    """登录后回哪：只认本站的路径（挡「登录后跳到别的网站」）。"""
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


async def _body(receive, limit: int = 4096) -> bytes:
    out = b""
    while True:
        m = await receive()
        if m["type"] == "http.disconnect":
            return b""
        out += m.get("body", b"")
        if len(out) > limit:
            return b""
        if not m.get("more_body"):
            return out


def _blocked(ip: str) -> bool:
    now = time.time()
    with _lock:
        xs = [t for t in _fails.get(ip, []) if now - t < FAIL_WIN]
        _fails[ip] = xs
        return len(xs) >= FAIL_MAX


def _failed(ip: str) -> None:
    with _lock:
        _fails.setdefault(ip, []).append(time.time())


def _page(name: str, has_pw: bool) -> str:
    form = ("""<form id="f"><input type="password" id="pw" autocomplete="current-password" autofocus required placeholder="访问密码">
<button class="primary" type="submit">进入</button></form><p id="msg" class="dim"></p>""" if has_pw else
            '<p class="bad-text">这台电脑还没设访问密码，别的设备打不开。在它上面运行 <code>asoul-cut web password</code> 设一个再来。</p>')
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>输入访问密码 · {name}</title>
<script src="/ui/theme.js"></script><link rel="stylesheet" href="/ui/theme.css"><style>
body {{ display: flex; min-height: 100vh; margin: 0; padding: 16px; box-sizing: border-box; align-items: center; justify-content: center; }}
.card {{ width: 100%; max-width: 380px; padding: 24px; box-sizing: border-box; line-height: 1.7; }}
.card h2 {{ margin: 0 0 8px; }} #f {{ display: flex; gap: 8px; margin-top: 16px; }} #pw {{ flex: 1; min-width: 0; }}
</style></head><body><div class="card"><h2>{name}</h2>
<p class="dim">不是在切片工具那台电脑上打开的，先输访问密码（在那台电脑上运行 <code>asoul-cut web password</code> 设的）。
输对了这个浏览器一段时间内不用再输。</p>{form}</div>
<script>
const f = document.getElementById('f');
if (f) f.onsubmit = async e => {{
  e.preventDefault();
  const m = document.getElementById('msg'), pw = document.getElementById('pw');
  m.textContent = '核对中…';
  try {{
    const r = await fetch('{LOGIN}', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
                                     body: JSON.stringify({{ password: pw.value }}) }});
    const d = await r.json().catch(() => ({{}}));
    if (r.ok) {{ location.href = new URLSearchParams(location.search).get('next') || '/'; return; }}
    m.textContent = d.detail || `出错了（HTTP ${{r.status}}）`; pw.select();
  }} catch (err) {{ m.textContent = `连不上：${{err.message}}`; }}
}};
</script></body></html>"""


async def _login(cfg: dict, scope, receive, send, who: str, name: str) -> None:
    import anyio

    if scope["path"] == LOGOUT:
        await _send(send, 303, b"", [(b"location", LOGIN.encode()), _set_cookie(scope, "", 0)])
        return
    if scope["method"] in ("GET", "HEAD"):
        q = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        nxt = _safe_next((q.get("next") or ["/"])[0])
        if who in ("local", "auth"):
            await _send(send, 303, b"", [(b"location", nxt.encode("utf-8"))])
            return
        await _send(send, 200, _page(name, has_password(cfg)).encode("utf-8"),
                    [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store")])
        return
    if scope["method"] != "POST":
        await _json(send, 405, {"detail": "登录只能 POST"})
        return
    hdr = _headers(scope)
    origin = hdr.get("origin")
    if (origin is not None and urlparse(origin).netloc != hdr.get("host")) \
            or hdr.get("sec-fetch-site") in ("cross-site", "same-site"):
        await _json(send, 403, {"detail": "只能在切片工具自己的登录页上输"})
        return
    try:
        pw = str((json.loads(await _body(receive) or b"{}") or {}).get("password") or "")
    except (ValueError, AttributeError):
        pw = ""
    ip = _client(scope)
    if not has_password(cfg):
        await _json(send, 403, {"detail": DENY})
        return
    if _blocked(ip):
        await _json(send, 429, {"detail": f"访问密码输错太多次了，{FAIL_WIN // 60} 分钟后再试"})
        return
    if not await anyio.to_thread.run_sync(verify, cfg, pw):
        _failed(ip)
        await anyio.sleep(0.5)
        await _json(send, 401, {"detail": "访问密码不对"})
        return
    with _lock:
        _fails.pop(ip, None)
    await _json(send, 200, {"ok": True}, [_set_cookie(scope, make_session(cfg), int(session_days(cfg) * 86400))])


async def gate(cfg: dict, scope, receive, send, name: str = "切片工具") -> bool:
    """挡在 ASGI 应用前面：放行返回 True（scope[KEY] 记上算谁）；挡下了、或者是登录页 / 登录 / 退出登录，自己回完返回 False。"""
    typ = scope.get("type")
    if typ not in ("http", "websocket"):
        return True
    who = classify(cfg, scope)
    scope[KEY] = who
    path = scope.get("path") or "/"
    if typ == "http" and path in (LOGIN, LOGOUT):
        await _login(cfg, scope, receive, send, who, name)
        return False
    if who in ("local", "auth"):
        return True
    if typ == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return False
    if path in PUBLIC and scope.get("method") in ("GET", "HEAD"):
        return True
    if who == "login":
        if scope.get("method") in ("GET", "HEAD") and "text/html" in _headers(scope).get("accept", ""):
            qs = (scope.get("query_string") or b"").decode("latin-1")
            nxt = quote(path + (f"?{qs}" if qs else ""), safe="")
            await _send(send, 303, b"", [(b"location", f"{LOGIN}?next={nxt}".encode("latin-1"))])
        else:
            await _json(send, 401, {"detail": "要先输访问密码", "login": LOGIN})
        return False
    await _json(send, 403, {"detail": DENY})
    return False


class Guard:
    """FastAPI / Starlette 的 add_middleware 用：app.add_middleware(Guard, cfg=cfg, name="切片工具")。"""

    def __init__(self, app, cfg, name: str = "切片工具"):
        self.app, self.cfg, self.name = app, cfg, name

    async def __call__(self, scope, receive, send) -> None:
        cfg = self.cfg() if callable(self.cfg) else self.cfg
        if await gate(cfg, scope, receive, send, self.name):
            await self.app(scope, receive, send)


# ---------------------------------------------------------------- 命令行窗口里的提示、asoul-cut web

def is_network(host: str) -> bool:
    return (host or "").strip().lower() not in LOOPBACK


def primary_ip() -> str:
    """这台电脑在局域网里的地址（走默认路由的那块网卡；UDP connect 不发包）；拿不到返回空。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
    except OSError:
        ip = ""
    finally:
        s.close()
    return "" if ip.startswith(("127.", "0.")) else ip


def hint(cfg: dict, host: str, port: int) -> str | None:
    """听的是网络（不是只听本机）时给命令行窗口的一行：别的设备用什么地址打开、要不要输密码。"""
    if not is_network(host):
        return None
    ip = host if host not in ("0.0.0.0", "::") else (primary_ip() or "<这台电脑的局域网地址>")
    tail = ("要输访问密码" if has_password(cfg)
            else "还没设访问密码，别的设备打不开：先运行 asoul-cut web password")
    return f"别的电脑 / 手机打开：http://{ip}:{port}/（{tail}）"


def cli(cfg: dict, action: str = "status") -> int:
    """asoul-cut web [status | password | clear]。"""
    if action == "password":
        pw = getpass.getpass(f"新的访问密码（至少 {MIN_LEN} 位，输的时候不显示）：")
        if getpass.getpass("再输一遍：") != pw:
            print("两次不一样，没改")
            return 1
        try:
            set_password(cfg, pw)
        except ValueError as e:
            print(e)
            return 1
        print("访问密码设好了：别的电脑 / 手机打开时输它；之前输过的设备都要重新输。开着的切片工具不用重启。")
        if not is_network(cfg["review"]["host"]):
            print('注意：现在还只听这台电脑（127.0.0.1）。要让别的设备打开，在 config.toml 加 [web] listen = "0.0.0.0"，再重新启动')
        return 0
    if action == "clear":
        print("访问密码去掉了：别的设备都打不开了（这台电脑自己照常用）" if clear_password(cfg) else "本来就没设访问密码")
        return 0
    w = _web(cfg)
    print("访问密码：" + ("设了" if has_password(cfg) else "没设（别的设备一律打不开）")
          + f"；这台电脑自己打开{'不用输' if w.get('trust_local', True) else '也要输'}；输过一次 {session_days(cfg):g} 天内不用再输")
    for key, label in (("review", "审核页面"), ("watch", "看直播")):
        h, p = cfg[key].get("host") or "127.0.0.1", cfg[key]["port"]
        print(f"  {label}：听 {h}:{p}" + (f"；{hint(cfg, h, p)}" if is_network(h) else "（只有这台电脑能开）"))
    if not is_network(cfg["review"]["host"]):
        print('要让别的电脑 / 手机打开：config.toml 加 [web] listen = "0.0.0.0"，再运行 asoul-cut web password 设访问密码')
    return 0
