"""推送通知（飞书 / 企业微信 / 钉钉群机器人）和磁盘空间提醒。不联网：发消息换成假的。"""

import base64
import hashlib
import hmac
import time
from collections import namedtuple

from fastapi.testclient import TestClient
from test_cut import _cfg

from asoul_cut import notify
from asoul_cut.review.server import create_app

FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/abcd-1234"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k-5678"
DING = "https://oapi.dingtalk.com/robot/send?access_token=t-9999"


def test_payloads_and_signing():
    url, body = notify._request(FEISHU, "s3cret", "你好")
    assert url == FEISHU and body["msg_type"] == "text" and body["content"]["text"] == "你好"
    want = base64.b64encode(hmac.new(f"{body['timestamp']}\ns3cret".encode(), b"", hashlib.sha256).digest()).decode()
    assert body["sign"] == want
    url, body = notify._request(WECOM, "", "你好")
    assert url == WECOM and body == {"msgtype": "text", "text": {"content": "你好"}}
    url, body = notify._request(DING, "s3cret", "你好")
    assert "&timestamp=" in url and "&sign=" in url and body["text"]["content"] == "你好"
    assert notify.mask(WECOM) == "https://qyapi.weixin.qq.com/…5678"  # 页面、日志上看不到 key


def _sent(monkeypatch):
    got = []

    def fake_post(url, body):
        got.append((url, body))
        return ""

    monkeypatch.setattr(notify, "_post", fake_post)
    return got


def test_send_respects_events(tmp_path, monkeypatch):
    got = _sent(monkeypatch)
    cfg = _cfg(tmp_path)
    assert not notify.send(cfg, "live_done", "x")              # 没填地址：不发
    cfg["notify"]["webhooks"] = [WECOM]
    cfg["notify"]["events"] = ["live_done", "别的"]
    assert not notify.send(cfg, "disk", "x")                   # 没开这一种
    assert not notify.send(cfg, "别的", "x")                    # 不认识的不发
    assert notify.send(cfg, "live_done", "跟完了：12 个候选")
    for _ in range(50):
        if got:
            break
        time.sleep(0.02)
    assert got and got[0][1]["text"]["content"] == "【切片工具】跟完了：12 个候选"


def test_disk_low_and_repeat(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    cfg["notify"]["min_free_gb"] = 20
    U = namedtuple("U", "total used free")
    free = {"v": 5 * 1024 ** 3}
    monkeypatch.setattr(notify.shutil, "disk_usage", lambda p: U(100 * 1024 ** 3, 0, free["v"]))
    ds = notify.disks(cfg)
    assert len(ds) == 1 and ds[0]["low"] and ds[0]["free_gb"] == 5.0  # 两个目录在同一个盘：算一次
    logs, sent = [], []
    monkeypatch.setattr(notify, "send", lambda cfg, ev, text, log=None: sent.append((ev, text)) or True)
    notify._last.clear()
    assert notify.check_disks(cfg, log=logs.append, now=1000.0)
    notify.check_disks(cfg, log=logs.append, now=2000.0)            # 一直不够：6 小时内不重复提醒
    assert len(logs) == 1 and sent[0][0] == "disk" and "只剩 5 GB" in logs[0]
    notify.check_disks(cfg, log=logs.append, now=1000.0 + notify.DISK_REPEAT)
    assert len(logs) == 2
    free["v"] = 50 * 1024 ** 3
    assert notify.check_disks(cfg, log=logs.append, now=1e9) == [] and "disk" not in notify._last


def test_setup_notify_api(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'[paths]\nwork_dir = "{(tmp_path / "work").as_posix()}"\n', encoding="utf-8")
    cfg["_config_path"] = str(cfg_path)
    got = _sent(monkeypatch)
    client = TestClient(create_app(cfg))
    assert client.put("/api/setup/notify", json={"webhooks": ["ftp://x"]}).status_code == 400
    r = client.put("/api/setup/notify", json={"webhooks": [FEISHU, WECOM], "secret": "s", "events": ["live_done", "disk"], "min_free_gb": 30})
    assert r.status_code == 200 and "2 个机器人" in r.json()["message"]
    st = client.get("/api/setup").json()["notify"]
    assert [h["kind"] for h in st["hooks"]] == ["飞书", "企业微信"] and st["secret"] and st["min_free_gb"] == 30
    assert "abcd-1234" not in str(st)                                  # 地址遮住
    assert [k for k, _ in st["all_events"]] == ["live_done", "disk", "api"] and st["events"] == ["live_done", "disk"]
    assert client.put("/api/setup/notify", json={"events": ["upload"]}).status_code == 400
    r = client.post("/api/setup/notify/test").json()
    assert r["ok"] and len(got) == 2
    client.put("/api/setup/notify", json={"webhooks": [], "secret": ""})
    assert client.post("/api/setup/notify/test").status_code == 400
