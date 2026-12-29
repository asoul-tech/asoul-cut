"""网络访问和访问密码：没设访问密码时别的设备一律挡掉（听了局域网也一样）、这台电脑自己照旧；
输错几次先别试；
Host 不是本机名字的本机请求按别的设备算（DNS 重绑定）；trust_local = false 时本机也要输；
录制 / 看直播 / 回切片工具的链接跟着这次请求用的主机名走；[web] listen 改三个服务的 host。不联网，访问密码文件都在临时目录。

再加一层本地密码这样输入才能访问比较好"。"""

import copy
import types

import pytest
from fastapi.testclient import TestClient
from test_styles import _app_cfg
from test_watch import svc  # noqa: F401 — 看直播的夹具（录播目录里两个文件）

from asoul_cut import webauth
from asoul_cut.config import DEFAULTS, load_config

LAN = ("192.168.0.20", 50000)       # 别的电脑来的
BASE = "http://192.168.0.88:8765"  # 它打开的地址（那台电脑的局域网地址）
PW = "asoul-测试-123"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """pbkdf2 轮数调小（不然每次设 / 验密码一两百毫秒），输错以后的半秒等待去掉。"""
    import anyio

    async def no_sleep(*a, **k):
        return None

    monkeypatch.setattr(webauth, "ITER", 1000)
    monkeypatch.setattr(anyio, "sleep", no_sleep)


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["web"]["auth_file"] = str(tmp_path / "web_auth.json")
    return cfg


def _review(tmp_path):
    from asoul_cut.review import server

    cfg = _app_cfg(tmp_path)
    cfg["web"]["auth_file"] = str(tmp_path / "web_auth.json")
    return cfg, server.create_app(cfg)


def test_password_and_session(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert not webauth.has_password(cfg) and not webauth.verify(cfg, PW)
    with pytest.raises(ValueError):
        webauth.make_session(cfg)
    with pytest.raises(ValueError, match="至少"):
        webauth.set_password(cfg, "12345")
    webauth.set_password(cfg, PW)
    assert PW not in (tmp_path / "web_auth.json").read_text(encoding="utf-8")  # 只存加盐的哈希
    assert webauth.verify(cfg, PW) and not webauth.verify(cfg, PW + "x") and not webauth.verify(cfg, "")
    tok = webauth.make_session(cfg)
    assert webauth.check_session(cfg, tok)
    exp, nonce, sig = tok.split(".")
    assert not webauth.check_session(cfg, f"{int(exp) + 999}.{nonce}.{sig}")  # 改了到期时间，签名就对不上
    assert not webauth.check_session(cfg, f"{exp}.{nonce}.{'0' * len(sig)}")
    assert not webauth.check_session(cfg, "乱写的") and not webauth.check_session(cfg, None)
    # 到期了不认（默认 30 天）
    t0 = webauth.time.time()
    monkeypatch.setattr(webauth, "time", types.SimpleNamespace(time=lambda: t0 + 31 * 86400))
    assert not webauth.check_session(cfg, tok)
    monkeypatch.undo()
    # 改密码：签名的钥匙跟着换，之前发的都作废
    webauth.set_password(cfg, PW)
    assert not webauth.check_session(cfg, tok)
    assert webauth.clear_password(cfg) and not webauth.has_password(cfg) and not webauth.clear_password(cfg)


def test_no_password_blocks_other_devices(tmp_path):
    """没设访问密码：别的设备什么都打不开（网页、接口、登录都不行），这台电脑自己照旧。"""
    cfg, app = _review(tmp_path)
    lan = TestClient(app, client=LAN, base_url=BASE)
    r = lan.get("/api/styles")
    assert r.status_code == 403 and "这台电脑" in r.json()["detail"] and "asoul-cut web password" in r.json()["detail"]
    assert lan.get("/", headers={"Accept": "text/html"}, follow_redirects=False).status_code == 403
    assert lan.post("/login", json={"password": PW}).status_code == 403
    assert "还没设访问密码" in lan.get("/login").text
    assert lan.get("/ui/theme.css").status_code == 200  # 登录页自己用的样式不输密码也给
    assert TestClient(app).get("/api/styles").status_code == 200


def test_too_many_wrong(tmp_path):
    cfg, app = _review(tmp_path)
    webauth.set_password(cfg, PW)
    lan = TestClient(app, client=LAN, base_url=BASE)
    for _ in range(webauth.FAIL_MAX):
        assert lan.post("/login", json={"password": "x"}).status_code == 401
    r = lan.post("/login", json={"password": PW})
    assert r.status_code == 429 and "分钟后再试" in r.json()["detail"]  # 输对了也先别试
    assert TestClient(app, client=("192.168.0.30", 50000), base_url=BASE).post("/login", json={"password": PW}).status_code == 200


def test_local_host_and_trust_local(tmp_path):
    cfg, app = _review(tmp_path)
    # 本机来的、但 Host 不是本机的名字（恶意网页把自己的域名解析到 127.0.0.1）：按别的设备算
    assert TestClient(app, base_url="http://evil.example").get("/api/styles").status_code == 403
    webauth.set_password(cfg, PW)
    assert TestClient(app, base_url="http://evil.example").get("/api/styles").status_code == 401
    assert TestClient(app, base_url="http://127.0.0.1:8765").get("/api/styles").status_code == 200
    assert TestClient(app, base_url="http://localhost:8765").get("/api/styles").status_code == 200
    # 放服务器、前面有反向代理：本机来的也要输
    cfg["web"]["trust_local"] = False
    c = TestClient(app)
    assert c.get("/api/styles").status_code == 401
    assert c.post("/login", json={"password": PW}).status_code == 200 and c.get("/api/styles").status_code == 200


def test_links_follow_host(tmp_path, monkeypatch):
    """左边导航「看直播」：这台电脑上打开的照旧跳 127.0.0.1，别的设备上打开的跳同一个主机名的端口。"""
    from asoul_cut import watch

    cfg, app = _review(tmp_path)
    webauth.set_password(cfg, PW)
    monkeypatch.setattr(watch, "probe", lambda cfg, ttl=3.0, timeout=0.8: {})
    local = TestClient(app)
    assert local.get("/watch", follow_redirects=False).headers["location"] == "http://127.0.0.1:8772/"
    lan = TestClient(app, client=LAN, base_url=BASE)
    lan.post("/login", json={"password": PW})
    assert lan.get("/watch", follow_redirects=False).headers["location"] == "http://192.168.0.88:8772/"


def test_watch_app(svc):  # noqa: F811
    from asoul_cut.watch.service import create_app

    app = create_app(svc["w"])
    lan = TestClient(app, client=LAN, base_url="http://192.168.0.88:8772")
    assert lan.get("/api/rooms").status_code == 403
    webauth.set_password(svc["cfg"], PW)
    assert lan.get("/api/rooms").status_code == 401
    assert lan.post("/login", json={"password": PW}).status_code == 200
    d = lan.get("/api/rooms").json()
    assert d["review"] == "http://192.168.0.88:8765" and d["rooms"]
    assert TestClient(app).get("/api/rooms").json()["review"] == "http://127.0.0.1:8765"


def test_cli(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    answers = iter([PW, PW, PW, "两次不一样"])
    monkeypatch.setattr(webauth.getpass, "getpass", lambda prompt="": next(answers))
    assert webauth.cli(cfg, "password") == 0 and webauth.verify(cfg, PW)
    assert "只听这台电脑" in capsys.readouterr().out  # 还没开 [web] listen 的提醒
    assert webauth.cli(cfg, "password") == 1
    assert webauth.cli(cfg, "status") == 0 and "访问密码：设了" in capsys.readouterr().out
    assert webauth.cli(cfg, "clear") == 0 and not webauth.has_password(cfg)
