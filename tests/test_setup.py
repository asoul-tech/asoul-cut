"""设置页面（审核界面 /setup）的后端：改配置文件保留注释、填 key、录播姬目录、字幕配色和自己加说话人、列录播。不联网。"""

import copy
import re

import pytest
from fastapi.testclient import TestClient

from asoul_cut import config
from asoul_cut import setup as setupmod
from asoul_cut.config import DEFAULTS, load_config
from asoul_cut.review.server import create_app


@pytest.fixture
def root(tmp_path, monkeypatch):
    """把项目根目录换成临时目录：config.toml / secrets.toml / data 都写在这里。"""
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(setupmod, "ROOT", tmp_path)
    for k in ("VOLCENGINE_API_KEY", "ALIYUN_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "config.toml").write_text(
        '# 我的配置\n[hook]\nport = 8766   # 接收端端口\n\n[render]\nmax_height = 1080  # 短边上限\n', encoding="utf-8")
    return tmp_path


def test_edit_keeps_comments(root):
    p = root / "config.toml"
    setupmod.edit(p, {"hook": {"recorder_dir": "D:/rec", "idle_sec": None}, "subtitle.colors": {"小 明": "#112233"}})
    text = p.read_text(encoding="utf-8")
    assert "# 我的配置" in text and "# 短边上限" in text and "# 接收端端口" in text
    cfg = load_config()
    assert cfg["hook"]["recorder_dir"] == "D:/rec" and cfg["subtitle"]["colors"]["小 明"] == "#112233"
    setupmod.edit(p, {"hook": {"recorder_dir": None}})
    assert "recorder_dir" not in p.read_text(encoding="utf-8")


def test_edit_concurrent(root):
    """页面上连着点几个「保存」：几个线程同时改，谁的都不丢。"""
    from concurrent.futures import ThreadPoolExecutor

    p = root / "config.toml"
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: setupmod.edit(p, {"subtitle.colors": {f"人{i}": "#112233"}}), range(40)))
    colors = load_config()["subtitle"]["colors"]
    assert all(colors[f"人{i}"] == "#112233" for i in range(40)) and "# 短边上限" in p.read_text(encoding="utf-8")


def test_keys_status_and_reload(root):
    cfg = load_config()
    st = setupmod.status(cfg)
    assert not st["ready"] and st["keys"]["volcengine"]["masked"] == ""
    setupmod.save_keys(cfg, volcengine="volc-key-123456", aliyun="sk-abcdefgh1234", site="cn")
    sec = config._local_secrets()
    assert sec["volcengine"]["api_key"] == "volc-key-123456" and sec["aliyun"]["base_url"] == setupmod.ALIYUN_CN
    st = setupmod.status(cfg)
    assert st["keys"]["volcengine"]["masked"] == "…3456" and st["keys"]["aliyun"]["site"] == "cn"
    assert "sk-abcdefgh1234" not in str(st)  # 只给末 4 位
    # 空着的不改；换成国际站把北京地址去掉
    setupmod.save_keys(cfg, aliyun="", site="intl")
    sec = config._local_secrets()
    assert sec["aliyun"]["api_key"] == "sk-abcdefgh1234" and sec["aliyun"]["base_url"] == ""
    setupmod.save_recorder(cfg, str(root))
    assert cfg["hook"]["recorder_dir"] == str(root).replace("\\", "/")  # reload 把正在用的 cfg 原地换了
    with pytest.raises(RuntimeError, match="不存在"):
        setupmod.save_recorder(cfg, str(root / "没有这个"))
    # 接收端端口：默认 8766，能改；不能和审核页面撞、不能是系统端口；不传就不动
    assert setupmod.status(cfg)["recorder"]["port"] == 8766
    assert "端口改成了" not in setupmod.save_recorder(cfg, str(root), 8766)
    assert "8770" in setupmod.save_recorder(cfg, str(root), 8770) and cfg["hook"]["port"] == 8770
    assert setupmod.status(cfg)["recorder"]["webhook"].endswith(":8770/bililive")
    with pytest.raises(RuntimeError, match="审核页面"):
        setupmod.save_recorder(cfg, str(root), cfg["review"]["port"])
    with pytest.raises(RuntimeError, match="1024"):
        setupmod.save_recorder(cfg, str(root), 80)
    setupmod.save_recorder(cfg, str(root))
    assert cfg["hook"]["port"] == 8770


def test_review_endpoints(root, tmp_path):
    cfg = load_config()
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    c = TestClient(create_app(cfg))
    page = c.get("/setup").text
    assert "设置" in page
    assert [int(x) for x in re.findall(r'<span class="num">(\d+)</span>', page)] == list(range(1, 10))  # 步骤连着编号
    st = c.get("/api/setup").json()
    assert not st["ready"] and st["recorder"]["webhook"].endswith(":8766/bililive")
    assert c.put("/api/setup/keys", json={"volcengine": "v-0000000001"}).status_code == 200
    assert c.get("/api/setup").json()["keys"]["volcengine"]["masked"] == "…0001"


def test_raw_files(root, tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    assert setupmod.raw_files(cfg) == []
    rec = tmp_path / "rec" / "22625027-嘉然"
    rec.mkdir(parents=True)
    (rec / "录制-1.flv").write_bytes(b"x" * 10)
    cfg["hook"]["recorder_dir"] = str(tmp_path / "rec")
    files = setupmod.raw_files(cfg)
    assert [f["name"] for f in files] == ["录制-1.flv"] and files[0]["dir"] == "22625027-嘉然" and not files[0]["done"]


def test_subtitle_colors(root, tmp_path):
    """字幕配色（设置页第 5 步）：每个样式有预设颜色可选，选好的写进 [subtitle.colors]，null 恢复默认。"""
    cfg = load_config()
    items = {x["name"]: x for x in setupmod.colors_status(cfg)["items"]}
    assert list(items) == ["通用", "嘉然", "贝拉", "乃琳"] and not any(x["custom"] for x in items.values())
    assert items["贝拉"]["color"] == "#BD7D74" == items["贝拉"]["default"]
    assert [x["color"] for x in items["贝拉"]["presets"]] == ["#BD7D74", "#DB7D74"]
    msg = setupmod.save_colors(cfg, {"贝拉": "#db7d74", "通用": "#123456"})
    assert "贝拉 #DB7D74" in msg and cfg["subtitle"]["colors"]["贝拉"] == "#DB7D74"  # reload 原地换了正在用的 cfg
    text = (root / "config.toml").read_text(encoding="utf-8")
    assert "# 短边上限" in text and "[subtitle.colors]" in text
    assert load_config()["subtitle"]["colors"]["嘉然"] == "#E799B0"  # 没改的照默认
    setupmod.save_colors(cfg, {"贝拉": None})
    assert cfg["subtitle"]["colors"]["贝拉"] == "#BD7D74" and cfg["subtitle"]["colors"]["通用"] == "#123456"
    for bad, err in (({"贝拉": "红色"}, "#RRGGBB"), ({"没这个人": None}, "没有字幕样式"), ({}, "没有要改的")):
        with pytest.raises(RuntimeError, match=err):
            setupmod.save_colors(cfg, bad)
    # 接口：只许本机、别的网站发来的挡掉；页面状态里带上
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    c = TestClient(create_app(cfg))
    assert c.get("/api/setup").json()["colors"]["items"][0]["name"] == "通用"
    r = c.put("/api/setup/colors", json={"colors": {"乃琳": "#FF0080"}})
    assert r.status_code == 200 and cfg["subtitle"]["colors"]["乃琳"] == "#FF0080"
    assert c.put("/api/setup/colors", json={"colors": {"乃琳": "#zz"}}).status_code == 400
    assert c.put("/api/setup/colors", json={"colors": {"乃琳": None}}, headers={"Origin": "http://evil.example"}).status_code == 403


def test_add_speaker(root):
    """自己加说话人：名字 + 颜色写进 [subtitle.colors]，能改颜色、能删；自带的删不掉（null = 恢复默认）。"""
    cfg = load_config()
    msg = setupmod.save_colors(cfg, {" 小明 ": "#ff8800"})
    assert "添加了说话人「小明」" in msg and cfg["subtitle"]["colors"]["小明"] == "#FF8800"  # 首尾空格去掉
    assert load_config()["subtitle"]["colors"]["小明"] == "#FF8800"
    row = setupmod.colors_status(cfg)["items"][-1]
    assert row == {"name": "小明", "color": "#FF8800", "default": "", "custom": True, "presets": []}
    assert "小明 #112233" in setupmod.save_colors(cfg, {"小明": "#112233"})  # 已经有的就是改颜色
    setupmod.save_colors(cfg, {"十二个字的名字也可以用呀": "#000000"})
    for name, err in (("", "没填"), ("   ", "没填"), ("一二三四五六七八九十甲乙丙", "最多 12"), ("其他", "另有用处"), ("待定", "另有用处"),
                      ("Default", "另有用处"), ("小,红", "符号"), ("小/红", "符号"), ("小\n红", "符号"), (" 小明 ", "已经有"), (" 嘉然", "已经有")):
        with pytest.raises(RuntimeError, match=err):
            setupmod.save_colors(cfg, {name: "#123456"})
    for color in ("#12345", "red", "", 5, "#12345G"):
        with pytest.raises(RuntimeError, match="#RRGGBB"):
            setupmod.save_colors(cfg, {"小红": color})
    assert "通用" in cfg["subtitle"]["colors"] and "小红" not in cfg["subtitle"]["colors"]
    msg = setupmod.save_colors(cfg, {"小明": None, "嘉然": "#FFFFFF"})
    assert "删掉了说话人「小明」" in msg and "嘉然 #FFFFFF" in msg and "小明" not in cfg["subtitle"]["colors"]
    assert "小明" not in (root / "config.toml").read_text(encoding="utf-8")
    setupmod.save_colors(cfg, {"嘉然": None})
    assert cfg["subtitle"]["colors"]["嘉然"] == "#E799B0"
