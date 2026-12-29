"""这份程序是哪一版：发布包看 VERSION 文件，从源码跑的看 git 提交号。"""

from __future__ import annotations

import subprocess

from .config import ROOT

_VERSION: list[str] = []


def client_version() -> str:
    """这台装的是哪一版：发布包看 VERSION 文件，从源码装的看 git 提交号。"""
    if not _VERSION:
        v = ""
        f = ROOT / "VERSION"
        if f.exists():
            v = f.read_text(encoding="utf-8").strip()
        else:
            try:
                v = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                                   timeout=5).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        _VERSION.append(v or "未知")
    return _VERSION[0]
