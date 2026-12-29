"""一键启动脚本的命令行拼装与模型检查。"""

import copy

from asoul_cut import launcher
from asoul_cut.config import DEFAULTS


def test_window_command_quotes_paths():
    cmd = launcher.window_command("录播姬 Webhook 接收端", [r"C:\a b\python.exe", "-m", "asoul_cut", "hook"])
    # cmd /k 的参数里有两对以上引号时 cmd 会去掉首尾一对，里面带空格的路径仍然有引号
    assert cmd == 'cmd /k "title 录播姬 Webhook 接收端 && "C:\\a b\\python.exe" -m asoul_cut hook"'


def test_missing_models(monkeypatch):
    cfg = copy.deepcopy(DEFAULTS)

    class Resp:
        def json(self):
            return {"models": [{"name": "qwen3.5:9b"}, {"name": "other:latest"}]}

    monkeypatch.setattr(launcher.httpx, "get", lambda *a, **k: Resp())
    # 默认各环节都用云端模型：不需要 Ollama 里有任何模型
    assert launcher.missing_models(cfg) == []
    cfg["llm"].update(highlight="local", title="local", cover="local-vl")
    assert launcher.missing_models(cfg) == [cfg["cover"]["vlm_model"]]
    cfg["cover"]["use_vlm"] = False
    assert launcher.missing_models(cfg) == []


def _start(monkeypatch, *, up=False, ready=True):
    """跑 start_all，但不真起服务：记下开了哪些网页、serve_all 收到什么。"""
    from types import SimpleNamespace

    from asoul_cut import llm, modules, runtime
    from asoul_cut import setup as setupmod

    cfg = copy.deepcopy(DEFAULTS)
    seen = {"open": [], "serve": None, "windows": []}
    monkeypatch.setattr(runtime, "install", lambda *a, **k: None)  # 别把 pytest 的 stdout 换掉
    monkeypatch.setattr(launcher, "_up", lambda url: up)
    monkeypatch.setattr(launcher.webbrowser, "open", seen["open"].append)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: None)
    monkeypatch.setattr(launcher, "_new_window", lambda *a: seen["windows"].append(a))
    monkeypatch.setattr(setupmod, "status", lambda cfg: {"ready": ready})
    monkeypatch.setattr(llm, "make_llm", lambda cfg, task: SimpleNamespace(label=f"{task} 云端", model="deepseek"))
    monkeypatch.setattr(modules, "status", lambda cfg: [])

    def serve_all(cfg, config_path=None, open_path="/", on_ready=None):
        seen["serve"] = open_path
        on_ready({"review": "http://127.0.0.1:8765", "hook": "http://127.0.0.1:8766", "hook_state": "same"})
        return 0

    monkeypatch.setattr(runtime, "serve_all", serve_all)
    return launcher.start_all(cfg), seen


def test_start_all_runs_both_in_this_window(monkeypatch, capsys):
    code, seen = _start(monkeypatch)
    assert code == 0 and seen["serve"] == "/" and seen["windows"] == []  # 接收端、审核界面不另开窗口
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8766/bililive" in out and "http://127.0.0.1:8765/status" in out


def test_start_all_setup_not_ready_opens_setup(monkeypatch, capsys):
    code, seen = _start(monkeypatch, ready=False)
    assert code == 0 and seen["serve"] == "/setup"  # 两个服务照样起，浏览器只开设置页（serve_all 负责开）
    assert "http://127.0.0.1:8765/setup" in capsys.readouterr().out


def test_start_all_already_running(monkeypatch, capsys):
    code, seen = _start(monkeypatch, up=True)
    assert code == 0 and seen["serve"] is None and seen["open"] == ["http://127.0.0.1:8765/"]
    assert "已经在运行" in capsys.readouterr().out
