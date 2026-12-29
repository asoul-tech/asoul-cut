"""ffmpeg / ffprobe 封装。"""

from __future__ import annotations

import glob
import json
import math
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Callable


@lru_cache(maxsize=None)
def find_bin(name: str, configured: str = "") -> str:
    if configured:
        return configured
    found = shutil.which(name)
    if found:
        return found
    from .config import ROOT

    bundled = ROOT / "bin" / f"{name}.exe"  # Windows 便携发布包把 ffmpeg 放在 bin/
    if bundled.exists():
        return str(bundled)
    # winget 装完后当前 shell 的 PATH 不会刷新，直接去安装目录找
    local = os.environ.get("LOCALAPPDATA", "")
    hits = glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", f"{name}.exe"))
    if hits:
        return sorted(hits)[-1]
    raise FileNotFoundError(f"找不到 {name}，请安装 ffmpeg（winget install Gyan.FFmpeg）或在 config.toml 的 [paths] 里指定")


def ffmpeg(cfg: dict) -> str:
    return find_bin("ffmpeg", cfg["paths"].get("ffmpeg", ""))


def ffprobe(cfg: dict) -> str:
    return find_bin("ffprobe", cfg["paths"].get("ffprobe", ""))


def low_priority(cmd: list[str]) -> tuple[list[str], dict]:
    """让子进程用低优先级跑（后台补预览这类不急的）：Windows 用 BELOW_NORMAL_PRIORITY_CLASS，别的系统前面加 nice -n 10。
    返回（命令, 传给 subprocess 的参数）。只是排在后面：CPU 空着的时候照样跑满，打游戏、别的程序要 CPU 时先让给它们。"""
    if os.name == "nt":
        return cmd, {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS}
    nice = shutil.which("nice")
    return ([nice, "-n", "10", *cmd] if nice else cmd), {}


def grab_frame(cfg: dict, src: str | Path, t: float) -> bytes:
    """录播里第 t 秒的一帧（PNG，原分辨率）。t 超过结尾、读不出来抛 RuntimeError。"""
    p = subprocess.run(
        [ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-ss", f"{max(t, 0.0):.3f}", "-i", str(src),
         "-frames:v", "1", "-an", "-f", "image2pipe", "-c:v", "png", "pipe:1"],
        capture_output=True, timeout=60)
    if not p.stdout:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[-200:] or "这一秒没有画面")
    return p.stdout


# 出片、量响度这类长的 ffmpeg 一边跑一边报进度。
# watching(总秒数, on_tick) 里调 run：改用 run_watch 跑、每秒报一次；测试里换掉的假 run 不受影响（照旧收到原来的命令）
_watch: ContextVar[tuple | None] = ContextVar("asoul_ffmpeg_watch", default=None)


@contextmanager
def watching(total: float | None, on_tick: Callable):
    """这里面调的 run 每秒调一次 on_tick(done, speed)（见 run_watch）。"""
    token = _watch.set((total, on_tick))
    try:
        yield
    finally:
        _watch.reset(token)


def _num(v: str) -> float | None:
    try:
        x = float(v.strip().rstrip("x"))
    except ValueError:  # 刚开始是 N/A
        return None
    return x if math.isfinite(x) else None


def run_watch(cmd: list[str], on_tick: Callable | None = None, cwd: str | Path | None = None, low: bool = False,
              timeout: float | None = None, keep: int = 400) -> tuple[int, str]:
    """跑 ffmpeg，一边跑一边报进度：命令里加 -progress pipe:1 -nostats（去掉 -stats），stdout 读 ffmpeg 报的进度，
    每秒调一次 on_tick(done, speed)：done = 已经出到成片 / 输出的第几秒（ffmpeg 还没报过是 None），speed = 几倍速。
    ffmpeg 卡住时它不再报、done 不动，on_tick 照样每秒调（调用方据此看出卡住了多久）。
    stdin 给空的（别让 ffmpeg 读控制台的按键）。timeout 秒还没完就结束它、抛 subprocess.TimeoutExpired。
    返回（退出码, stderr 最后 keep 行）。输出到 stdout 的命令（pipe:1）不能用这个；-f null - 不占 stdout，能用。"""
    cmd = [cmd[0], "-progress", "pipe:1", "-nostats", *[x for x in cmd[1:] if x != "-stats"]]
    extra: dict = {}
    if low:
        cmd, extra = low_priority(cmd)
    proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            **extra)
    st: dict = {"done": None, "speed": None}
    tail: deque[str] = deque(maxlen=keep)

    def read_progress():
        for raw in proc.stdout:
            k, _, v = raw.decode("utf-8", "replace").strip().partition("=")
            if k == "out_time_us":
                us = _num(v)
                if us is not None and us >= 0:
                    st["done"] = us / 1e6
            elif k == "speed":
                st["speed"] = _num(v)

    def read_err():
        for raw in proc.stderr:
            tail.append(raw.decode("utf-8", "replace").rstrip())

    readers = [threading.Thread(target=f, daemon=True) for f in (read_progress, read_err)]
    for t in readers:
        t.start()
    end = time.monotonic() + timeout if timeout else None
    while True:
        try:
            proc.wait(timeout=1.0)
            break
        except subprocess.TimeoutExpired:
            if end and time.monotonic() >= end:
                proc.kill()
                proc.wait()
                raise subprocess.TimeoutExpired(cmd, timeout) from None
            if on_tick:
                try:
                    on_tick(st["done"], st["speed"])
                except Exception:  # noqa: BLE001 — 报进度出错不能把正在跑的 ffmpeg 扔下不管
                    pass
    for t in readers:
        t.join(timeout=5)
    return proc.returncode, "\n".join(tail)


def run(cmd: list[str], cwd: str | Path | None = None, quiet: bool = False, low: bool = False) -> None:
    """跑一个外部命令，失败时把 stderr 尾部带进异常。low：低优先级（low_priority）。
    在 watching(...) 里调时（出片压片）一边跑一边报进度（run_watch）。"""
    w = _watch.get()
    if w is not None:
        code, err = run_watch(cmd, w[1], cwd=cwd, low=low)
        if code != 0:
            tail = "\n".join(err.strip().splitlines()[-20:])
            raise RuntimeError(f"命令失败 ({code}): {' '.join(map(str, cmd[:6]))} ...\n{tail}")
        return
    extra: dict = {}
    if low:
        cmd, extra = low_priority(cmd)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **extra,
    )
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-20:])
        raise RuntimeError(f"命令失败 ({proc.returncode}): {' '.join(map(str, cmd[:6]))} ...\n{tail}")


def probe(cfg: dict, path: str | Path) -> dict:
    out = subprocess.run(
        [ffprobe(cfg), "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    ).stdout
    data = json.loads(out)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), {})
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), {})
    fps = 0.0
    if v.get("avg_frame_rate", "0/0") != "0/0":
        n, d = v["avg_frame_rate"].split("/")
        fps = float(n) / float(d) if float(d) else 0.0
    return {
        "duration": float(data["format"].get("duration", 0)),
        "width": int(v.get("width", 0)),
        "height": int(v.get("height", 0)),
        "fps": round(fps, 3),
        "vcodec": v.get("codec_name"),
        "acodec": a.get("codec_name"),
        "sample_rate": int(a.get("sample_rate", 0) or 0),
    }


def extract_audio(cfg: dict, src: str | Path, dst: str | Path, sr: int = 16000) -> None:
    run([
        ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-stats", "-y",
        "-i", str(src), "-vn", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", str(dst),
    ])


def extract_frame(cfg: dict, src: str | Path, t: float, dst: str | Path, height: int | None = None) -> None:
    cmd = [ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1"]
    if height:
        cmd += ["-vf", f"scale=-2:{height}"]
    cmd += ["-q:v", "2", str(dst)]
    run(cmd, quiet=True)


def fmt_ts(sec: float) -> str:
    """秒 → HH:MM:SS"""
    sec = max(0, int(round(sec)))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"
