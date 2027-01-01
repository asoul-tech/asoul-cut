"""一键启动（Windows）：审核界面 + 录播姬 Webhook 接收端在当前窗口里一起跑（同一个进程，只有一个命令行窗口，
日志在 data/logs 和审核页面的「运行状态」里看）；选了本地大模型时 Ollama 另开一个窗口（没开就先开）。

仓库根目录的 start_live.cmd / start_ollama.cmd 只是调用这里。批处理文件里写中文会出问题：
UTF-8 文件即使先 chcp 65001，cmd 也会把含中文的行读错位、把半行当命令执行；所以批处理只放 ASCII，
提示文字和逻辑都放在 Python 里。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import httpx

from .config import ROOT, bypass_proxy, resolve_path


def _up(url: str) -> bool:
    try:
        httpx.get(url, timeout=2, trust_env=not bypass_proxy(url))  # 本机的不走系统代理：不然对面没开也有代理的 502 回来
        return True
    except httpx.HTTPError:
        return False


def _wait(url: str, sec: float) -> bool:
    deadline = time.time() + sec
    while time.time() < deadline:
        if _up(url):
            return True
        time.sleep(1)
    return False


def _pause(msg: str = "按回车关闭本窗口") -> None:
    try:
        input(msg)
    except EOFError:  # 没有控制台输入（被别的程序调用）时直接结束
        pass


def ollama_exe() -> str:
    exe = shutil.which("ollama")
    if exe:
        return exe
    p = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    if p.exists():
        return str(p)
    raise RuntimeError("找不到 ollama，先安装 Ollama：https://ollama.com")


def missing_models(cfg: dict) -> list[str]:
    """Ollama 里缺哪些要用的模型（各环节里选了本地模型的）。"""
    from .llm import ollama_models

    host = cfg["llm"]["host"]
    tags = httpx.get(f"{host}/api/tags", timeout=5, trust_env=not bypass_proxy(host)).json().get("models", [])
    have = {m["name"] for m in tags}
    return [m for m in ollama_models(cfg) if m not in have and f"{m}:latest" not in have]


def run_ollama(cfg: dict) -> int:
    """在当前窗口前台运行 ollama serve，带上配置里的模型目录（llm.models_dir）。"""
    host = cfg["llm"]["host"]
    if _up(f"{host}/api/version"):
        print("Ollama 已经在运行了。")
        miss = missing_models(cfg)
        if miss:
            print(f"但它看不到模型：{'、'.join(miss)}")
            print("多半是从开始菜单打开的 Ollama，没用配置的模型目录：在任务栏托盘里退出 Ollama，再重新运行本脚本。")
        else:
            print("模型都在，不用再启动。")
        _pause()
        return 0
    env = os.environ.copy()
    if cfg["llm"]["models_dir"]:
        env["OLLAMA_MODELS"] = str(resolve_path(cfg["llm"]["models_dir"]))
    print(f"模型目录：{env.get('OLLAMA_MODELS', 'Ollama 默认目录')}")
    print("启动 Ollama，关掉本窗口即停止。")
    try:
        return subprocess.call([ollama_exe(), "serve"], env=env)
    except KeyboardInterrupt:
        return 0


def window_command(title: str, args: list[str]) -> str:
    """新窗口里要跑的命令行。用 cmd /k：程序异常退出时窗口留着，能看到报错。"""
    return f'cmd /k "title {title} && {subprocess.list2cmdline(args)}"'


def _new_window(title: str, sub: list[str], config_path: str | None) -> None:
    args = [sys.executable, "-m", "asoul_cut"] + (["--config", config_path] if config_path else []) + sub
    subprocess.Popen(
        window_command(title, args), cwd=ROOT, env=os.environ | {"PYTHONUTF8": "1"},
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )


def start_all(cfg: dict, config_path: str | None = None) -> int:
    """审核界面 + 录播姬接收端在当前窗口里一起跑（runtime.serve_all），只开这一个命令行窗口；浏览器只开一个页面。"""
    from . import runtime

    runtime.install()  # 启动时的检查、提示也记进 data/logs
    ollama = cfg["llm"]["host"]
    review = f"http://{cfg['review']['host']}:{cfg['review']['port']}"

    # 已经在跑了（比如又双击了一次）：打开它就行
    if _up(f"{review}/"):
        print(f"切片工具已经在运行了，直接打开它：{review}/")
        print("要重启：先关掉原来那个命令行窗口（或在网页「运行状态」里点「退出程序」），再双击 start_live.cmd。")
        webbrowser.open(f"{review}/")
        time.sleep(3)  # 留几秒看提示，窗口再自己关
        return 0

    from . import setup as setupmod
    from .llm import make_llm, ollama_models

    from .modules import llm_ready

    ready = setupmod.status(cfg)["ready"]
    if not ready:
        # 第一次用 / 没设好：照样把两个服务都起来，浏览器只打开「设置」页（API key 这些都在网页上填）
        print("还没设置好，先打开设置页面：照着页面从上往下填，填好点「开始用」。")
    else:
        for task, name in (("highlight", "AI 定位"), ("title", "标题"), ("cover", "挑封面")):
            if not llm_ready(cfg, task):
                print(f"     {name}：没填 key，不用 AI")
            elif task != "cover" or cfg["cover"]["use_vlm"]:
                print(f"     {name}：{make_llm(cfg, task).label}")
        from .modules import MISSING, status

        for r in status(cfg):
            if r["state"] == MISSING:
                print(f"注意：{r['name']} 缺东西：{r['note']}（asoul-cut modules 看全部模块）")

        # Ollama（各环节都用云端模型时不开，显卡留给别的事；要开的话它单独一个窗口）
        local = ollama_models(cfg)
        if not local:
            print("[OK] 定位、标题、封面都用云端模型，不启动 Ollama")
        elif _up(f"{ollama}/api/version"):
            print("[OK] Ollama 已经在运行")
        else:
            print("启动 Ollama ...")
            _new_window("Ollama", ["ollama"], config_path)
            if not _wait(f"{ollama}/api/version", 30):
                print("等了 30 秒 Ollama 还没起来，看一下 Ollama 窗口里的报错。")
                return 1
            print("[OK] Ollama 已启动")
        miss = missing_models(cfg) if local else []
        text_local = {make_llm(cfg, t).model for t in ("highlight", "title")}
        if any(m in text_local for m in miss):
            print(f"Ollama 在运行，但看不到 {'、'.join(m for m in miss if m in text_local)}。")
            print("多半是从开始菜单打开的 Ollama，没用配置的模型目录（llm.models_dir）：在托盘里退出它，再重新运行本脚本。")
            return 1
        if miss:
            print(f"注意：Ollama 里没有 {'、'.join(miss)}，挑封面会失败、改按清晰度选（可以把 cover.use_vlm 设成 false）")

        rd = cfg["hook"]["recorder_dir"]
        if not rd:
            print("注意：还没设置录播姬工作目录（「设置」页里选，或 config.toml 的 hook.recorder_dir），收到录播姬的通知也找不到文件")
        elif not resolve_path(rd).is_dir():
            print(f"注意：hook.recorder_dir 不存在：{resolve_path(rd)}")

    # 审核界面 + 接收端：都在这个窗口里跑
    def ready_msg(info: dict) -> None:
        url = info["review"]
        print()
        print("全部启动好了（都在这一个窗口里跑）：" if ready else "启动好了，先在浏览器里把设置填好：")
        if not ready:
            print(f"  设置页面                          {url}/setup")
        print(f"  审核页面                          {url}/")
        print(f"  运行状态和日志                    {url}/status")
        from . import webauth

        if tip := webauth.hint(cfg, cfg["review"]["host"], cfg["review"]["port"]):  # [web] listen 听了局域网
            print(f"  {tip}")
        if info["hook_state"] != "none":
            print(f"  录播姬 设置 → Webhook V2 填       {info['hook']}/bililive")
        print(f"  今天的日志                        {runtime.today_file()}")
        print("要停止：在「运行状态」页点「退出程序」（看得到还有什么没做完，可以等做完再退），或者在本窗口按 Ctrl+C"
              "（等正在出片的做完再退，再按一次马上退）；直接关窗口会让正在出片的停在半截。"
              "正在跟的直播下次启动从断点继续。")
        print()

    return runtime.serve_all(cfg, config_path, open_path="/" if ready else "/setup", on_ready=ready_msg)
