"""打 Windows 解压即用的发布包：dist/asoul-cut-<版本>-win64.zip。

包里有嵌入式 Python 3.12、全部依赖、ffmpeg、播放器脚本、声纹和 VAD 模型、源码、说明书，解压后双击 start_live.cmd 就能用，
不用装任何东西。包里没有 config.toml、secrets.toml 和 data/：第一次运行时从 *.example.toml 复制，更新时解压覆盖不会动到它们。

用带 pip 的 Python 3.12 在 Windows 上跑（只用标准库）：
  py -3.12 tools\\build_release.py [--version 1.0.0]
下载的东西缓存在 data/release_cache/。models/ 里要先有 wespeaker-resnet34.onnx（tools/export_voiceprint_model.py 转）、silero_vad.onnx 和
voiceprints.json（要带进包里的声纹库）。
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tomllib
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "release_cache"
DIST = ROOT / "dist"
PY = "3.12.10"  # 3.12 里最后一个有嵌入式包的版本
URLS = {
    "python": f"https://www.python.org/ftp/python/{PY}/python-{PY}-embed-amd64.zip",
    "ffmpeg": "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
}
# 双击用的批处理：只能有 ASCII（cmd 读 UTF-8 中文会错位），换行用 CRLF
PRELUDE = r"""@echo off
cd /d "%~dp0"
set "PATH=%~dp0bin;%PATH%"
set PYTHONUTF8=1
if not exist config.toml copy /y config.example.toml config.toml >nul
if not exist secrets.toml copy /y secrets.example.toml secrets.toml >nul
"""
CMDS = {
    "start_live.cmd": PRELUDE + "python\\python.exe -m asoul_cut start\nif errorlevel 1 pause\n",
    "start_watch.cmd": PRELUDE + "title asoul-cut watch\npython\\python.exe -m asoul_cut watch\nif errorlevel 1 pause\n",
    "asoul-cut.cmd": PRELUDE + "python\\python.exe -m asoul_cut %*\n",
}
LICENSES = {
    "wespeaker-resnet34-LICENSE.txt": "WeSpeaker ResNet34（VoxCeleb）声纹模型，转成了 ONNX 格式。\n"
        "来源：https://huggingface.co/pyannote/wespeaker-voxceleb-resnet34-LM\n许可：CC BY 4.0，https://creativecommons.org/licenses/by/4.0/\n"
        "Wang et al., \"Wespeaker: A research and production oriented speaker embedding learning toolkit\", ICASSP 2023.\n",
    "silero-vad-LICENSE.txt": "silero-vad 的 ONNX 模型。\n来源：https://github.com/snakers4/silero-vad\n许可：MIT License，Copyright (c) 2020-present Silero Team\n",
    "ffmpeg-SOURCE.txt": "bin/ 里的 ffmpeg.exe、ffprobe.exe 是 gyan.dev 编译的 release essentials 版，按 GPL v3 发布，原样附带、没有改动。\n"
        "编译版和对应源码：https://www.gyan.dev/ffmpeg/builds/ 、https://github.com/FFmpeg/FFmpeg\n",
}


def fetch(name: str) -> Path:
    dest = CACHE / URLS[name].rsplit("/", 1)[1]
    if not dest.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        print(f"下载 {URLS[name]}", flush=True)
        tmp = dest.with_suffix(".part")
        req = urllib.request.Request(URLS[name], headers={"User-Agent": "Mozilla/5.0 asoul-cut-release"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        tmp.replace(dest)
    return dest


def version_default() -> str:
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]["version"]


def build(version: str) -> Path:
    stage = CACHE / "stage" / "asoul-cut"
    shutil.rmtree(stage.parent, ignore_errors=True)
    stage.mkdir(parents=True)
    models = [ROOT / "models" / n for n in ("wespeaker-resnet34.onnx", "silero_vad.onnx")]
    bank = ROOT / "models" / "voiceprints.json"
    for m in (*models, bank):
        if not m.is_file():
            raise SystemExit(f"没有 {m}，看这个脚本开头的说明")

    print("== Python 和依赖", flush=True)
    with zipfile.ZipFile(fetch("python")) as z:
        z.extractall(stage / "python")
    pth = next((stage / "python").glob("python3*._pth"))
    # 嵌入式 Python 只认 ._pth 里的路径：加上依赖目录和源码目录，打开 site
    pth.write_text("\n".join([pth.name.replace("._pth", ".zip"), ".", "Lib\\site-packages", "..\\src", "import site", ""]), encoding="ascii")
    site = stage / "python" / "Lib" / "site-packages"
    with open(ROOT / "pyproject.toml", "rb") as f:
        deps = tomllib.load(f)["project"]["dependencies"]
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile", "--only-binary=:all:",
                    "--platform", "win_amd64", "--python-version", "3.12", "--implementation", "cp", "--target", str(site), *deps], check=True)

    print("== ffmpeg", flush=True)
    bin_dir, lic = stage / "bin", stage / "licenses"
    bin_dir.mkdir()
    lic.mkdir()
    with zipfile.ZipFile(fetch("ffmpeg")) as z:
        for n in z.namelist():
            base = n.rsplit("/", 1)[-1]
            if n.endswith(("/bin/ffmpeg.exe", "/bin/ffprobe.exe")):
                (bin_dir / base).write_bytes(z.read(n))
            elif base in ("LICENSE", "README.txt") and n.count("/") == 1:
                (lic / f"ffmpeg-{base}").write_bytes(z.read(n))
    ver = subprocess.run([str(bin_dir / "ffmpeg.exe"), "-hide_banner", "-version"], capture_output=True, text=True).stdout.split()[2]
    print(f"  {ver}", flush=True)
    if int(ver.split(".")[0].lstrip("n")) < 9:
        raise SystemExit(f"ffmpeg 要 9 以上（现在 {ver}）：删掉 data/release_cache 里的重新下")

    print("== 源码、模型、说明", flush=True)
    for d in ("src/asoul_cut", "assets", "docs/manual"):
        shutil.copytree(ROOT / d, stage / d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (stage / "models").mkdir()
    for m in models:
        shutil.copy(m, stage / "models")
    shutil.copy(bank, stage / "assets" / "voiceprints.json")
    for n in ("config.example.toml", "secrets.example.toml", "README.md", "LICENSE", "NOTICE", "THIRD_PARTY.md"):
        shutil.copy(ROOT / n, stage / n)
    shutil.copy(stage / "python" / "LICENSE.txt", lic / "python-LICENSE.txt")
    for n, text in LICENSES.items():
        (lic / n).write_text(text, encoding="utf-8")
    for n, text in CMDS.items():
        (stage / n).write_bytes(text.replace("\n", "\r\n").encode("ascii"))
    (stage / "VERSION").write_text(version + "\n", encoding="utf-8")

    DIST.mkdir(exist_ok=True)
    out = DIST / f"asoul-cut-{version}-win64.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(stage.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(stage.parent).as_posix())
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    (DIST / "SHA256SUMS.txt").write_text(f"{digest}  {out.name}\n", encoding="utf-8")
    print(f"{out}  {out.stat().st_size / 1e6:.0f} MB\nsha256 {digest}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="打 Windows 解压即用的发布包")
    ap.add_argument("--version", default=version_default())
    build(ap.parse_args().version)
