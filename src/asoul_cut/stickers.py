"""表情库：封面上贴的表情、emoji、图片，自己导入、自己管理。

[cover] stickers 目录（默认 data/stickers），一个子文件夹一组。成员名的组（嘉然/、贝拉/、乃琳/，多人用 A-SOUL/）是
「摞原话」封面右下角自动贴的 Q 版表情。导入时缩到最长边 1024、转成 PNG（动图留第一帧以外的原样），同一张图不重复存；
删掉的先挪进 .trash。图层里写「lib:组/文件名」，收藏（置顶某一组）存在目录里的 .prefs.json。
素材自己准备、版权自己负责。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path

from PIL import Image, ImageOps

from .config import resolve_path

IMG_EXT = {".png", ".webp", ".gif", ".jpg", ".jpeg", ".bmp"}
MAX_SIDE = 1024          # 导入时最长边缩到这么多（封面 1920x1080，贴纸用不着更大）
MAX_FILE = 20 << 20      # 一张图最大 20 MB
MAX_ZIP = 300 << 20      # 一个压缩包最大 300 MB（解开后算）
MAX_ZIP_FILES = 2000
TRASH = ".trash"
# 组名、文件名：Windows 文件名不许的字符和控制字符不要；不许 . 开头（.trash 这种是我们自己用的）
_NAME = re.compile(r'^[^\\/:*?"<>|\x00-\x1f.][^\\/:*?"<>|\x00-\x1f]{0,59}$')


def root(cfg: dict) -> Path | None:
    where = str(cfg["cover"].get("stickers") or "")
    return resolve_path(where) if where else None


def check_name(name: str, what: str = "名字") -> str:
    name = str(name or "").strip()
    if not _NAME.match(name) or name.endswith((" ", ".")):
        raise ValueError(f'{what}要 1～60 个字，不能有 \\ / : * ? " < > |，不能以 . 开头')
    return name


def resolve(cfg: dict, rel: str) -> Path | None:
    """「组/文件名」或「文件名」→ 库里的文件；不在库里、不是图、不存在的返回 None（不许 ..、绝对路径）。"""
    d = root(cfg)
    rel = str(rel or "").replace("\\", "/").strip("/")
    parts = rel.split("/")
    if not d or not rel or len(parts) > 2 or any(not _NAME.match(p) for p in parts):
        return None
    f = d.joinpath(*parts)
    try:
        f.resolve().relative_to(d.resolve())
    except ValueError:
        return None
    return f if f.is_file() and f.suffix.lower() in IMG_EXT else None


def src_of(cfg: dict, path: Path) -> str:
    """图层里图片的写法：库里的写「lib:组/文件名」，库外的（只有代码自己生成的会有）写「file:绝对路径」。"""
    try:
        return "lib:" + Path(path).resolve().relative_to(root(cfg).resolve()).as_posix()
    except (ValueError, AttributeError, OSError):
        return "file:" + str(Path(path).resolve())


def path_of(cfg: dict, src: str, allow_file: bool = True) -> Path | None:
    """图层的 src → 文件；allow_file=False 时只认表情库里的（编辑器发来的图层只许这种）。"""
    src = str(src or "")
    if src.startswith("lib:"):
        return resolve(cfg, src[4:])
    if src.startswith("file:") and allow_file:
        f = Path(src[5:])
        return f if f.is_file() else None
    return None



_man: dict = {}


_dl_locks: dict[str, threading.Lock] = {}
_dl_guard = threading.Lock()
_dl_slots = threading.BoundedSemaphore(6)  # 同时最多下几张（页面一屏几十张缩略图一起要）
_said = [0.0]


_sizes: dict[tuple, tuple[int, int]] = {}


def _size(f: Path) -> tuple[int, int]:
    """图的宽高（只读文件头），按 (文件, 大小, 修改时间) 缓存；读不了是 (0, 0)。"""
    try:
        st = f.stat()
    except OSError:
        return 0, 0
    k = (str(f), st.st_size, st.st_mtime_ns)
    if k not in _sizes:
        try:
            with Image.open(f) as im:
                _sizes[k] = im.size
        except (OSError, ValueError):
            _sizes[k] = (0, 0)
    return _sizes[k]


# ---------- 收藏（置顶某一套） ----------

PREFS = ".prefs.json"
MAX_PINS = 200


def _prefs_file(cfg: dict) -> Path | None:
    d = root(cfg)
    return d / PREFS if d else None


def _read_prefs(cfg: dict) -> dict:
    f = _prefs_file(cfg)
    try:
        p = json.loads(f.read_text(encoding="utf-8")) if f and f.is_file() else {}
    except (OSError, ValueError):
        p = {}
    return p if isinstance(p, dict) else {}


def _write_prefs(cfg: dict, p: dict) -> None:
    f = _prefs_file(cfg)
    if not f:
        raise ValueError("设置里没配表情库目录（[cover] stickers），收藏没地方存")
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, f)


def pins(cfg: dict) -> list[str]:
    """收藏的几套（按收藏的先后）：「lib:组名」（自己导的组，"lib:" 是不在组里的图）或「meme:账号/系列」。
    文件夹不在了的也留着（内置表情包没装上时不把收藏弄丢），页面上不显示。"""
    v = _read_prefs(cfg).get("pins")
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def check_pin(key: str) -> str:
    key = str(key or "")
    g = key[4:] if key.startswith("lib:") else None
    if g is not None and (g == "" or (_NAME.match(g) and not g.endswith((" ", ".")))):
        return key
    raise ValueError("收藏的要是表情库里的一个组")


def set_pin(cfg: dict, key: str, on: bool = True) -> list[str]:
    """收藏 / 取消收藏一套（收藏的在页面上排最前面，新收藏的排在后面）。返回收藏的列表。"""
    key = check_pin(key)
    p = _read_prefs(cfg)
    cur = [x for x in pins(cfg) if x != key]
    if on:
        if len(cur) >= MAX_PINS:
            raise ValueError(f"最多收藏 {MAX_PINS} 套")
        cur.append(key)
    p["pins"] = cur
    _write_prefs(cfg, p)
    return cur


def _repin(cfg: dict, old: str, new: str | None) -> None:
    """组改名 / 删掉时跟着改收藏。"""
    cur = pins(cfg)
    if old not in cur:
        return
    p = _read_prefs(cfg)
    p["pins"] = [new if x == old else x for x in cur if x != old or new]
    _write_prefs(cfg, p)


def _info(d: Path, f: Path) -> dict:
    st = f.stat()
    try:
        with Image.open(f) as im:
            w, h = im.size
    except (OSError, ValueError):
        w = h = 0
    return {"name": f.name, "path": f.relative_to(d).as_posix(), "w": w, "h": h, "size": st.st_size, "mtime": st.st_mtime}


def listing(cfg: dict) -> dict:
    """{dir, groups: [{name, files: [{name, path, w, h, size, mtime}]}]}；name "" 是直接放在目录下面的图。"""
    d = root(cfg)
    out = {"dir": str(d) if d else "", "groups": []}
    if not d or not d.is_dir():
        return out
    loose = sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXT)
    for g in sorted((x for x in d.iterdir() if x.is_dir() and _NAME.match(x.name)), key=lambda x: x.name):
        files = sorted((f for f in g.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXT), key=lambda f: f.name)
        out["groups"].append({"name": g.name, "files": [_info(d, f) for f in files]})
    if loose:
        out["groups"].append({"name": "", "files": [_info(d, f) for f in loose]})
    return out


def normalize(data: bytes) -> tuple[bytes, int, int]:
    """任意常见图片 → PNG（带透明；动图取第一帧；按 EXIF 转正；最长边缩到 MAX_SIDE）。认不出抛 ValueError。"""
    if len(data) > MAX_FILE:
        raise ValueError(f"太大了（{len(data) >> 20} MB，最多 {MAX_FILE >> 20} MB）")
    try:
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGBA")
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise ValueError("不是能用的图片") from e
    if max(im.size) > MAX_SIDE:
        k = MAX_SIDE / max(im.size)
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue(), im.width, im.height


_digests: dict[tuple, str] = {}


def _digest(f: Path) -> str:
    st = f.stat()
    k = (str(f), st.st_size, st.st_mtime)
    if k not in _digests:
        try:
            with Image.open(f) as im:
                _digests[k] = hashlib.sha1(im.convert("RGBA").tobytes() + repr(im.size).encode()).hexdigest()
        except (OSError, ValueError):
            _digests[k] = ""
    return _digests[k]


def _stem(name: str) -> str:
    stem = Path(str(name or "")).stem.strip() or "图"
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", stem).lstrip(".")[:50] or "图"
    return stem


def _free(g: Path, stem: str) -> Path:
    f, n = g / f"{stem}.png", 2
    while f.exists():
        f, n = g / f"{stem}_{n}.png", n + 1
    return f


def add(cfg: dict, group: str, name: str, data: bytes) -> dict:
    """加一张图进某个组（组没有就建）。返回 {status: added / same, path, name}；认不出的图抛 ValueError。"""
    d = root(cfg)
    if not d:
        raise ValueError("设置里没配表情库目录（[cover] stickers）")
    group = check_name(group, "组名")
    png, w, h = normalize(data)
    g = d / group
    g.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(png)) as im:
        dig = hashlib.sha1(im.convert("RGBA").tobytes() + repr(im.size).encode()).hexdigest()
    for f in g.iterdir():
        if f.is_file() and f.suffix.lower() in IMG_EXT and _digest(f) == dig:
            return {"status": "same", "path": f.relative_to(d).as_posix(), "name": f.name}
    f = _free(g, _stem(name))
    f.write_bytes(png)
    return {"status": "added", "path": f.relative_to(d).as_posix(), "name": f.name, "w": w, "h": h}


def import_bytes(cfg: dict, group: str, name: str, data: bytes, zip_groups: bool = False) -> dict:
    """批量导入的一个文件：图片直接加；zip 压缩包把里面的图都加进来（zip_groups：按压缩包里的文件夹名分组，
    没有文件夹的放进 group）。返回 {added: [...], same: [...], failed: [{name, error}]}。"""
    out = {"added": [], "same": [], "failed": []}

    def one(g: str, n: str, b: bytes):
        try:
            r = add(cfg, g, n, b)
            out["added" if r["status"] == "added" else "same"].append(r)
        except ValueError as e:
            out["failed"].append({"name": n, "error": str(e)})

    if data[:4] == b"PK\x03\x04":
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            out["failed"].append({"name": name, "error": "压缩包坏了"})
            return out
        items = [i for i in z.infolist() if not i.is_dir() and Path(i.filename).suffix.lower() in IMG_EXT]
        if len(items) > MAX_ZIP_FILES:
            out["failed"].append({"name": name, "error": f"压缩包里图太多（{len(items)} 张，最多 {MAX_ZIP_FILES}）"})
            return out
        if sum(i.file_size for i in items) > MAX_ZIP:
            out["failed"].append({"name": name, "error": f"压缩包解开太大（最多 {MAX_ZIP >> 20} MB）"})
            return out
        for i in items:
            # 文件名只拿最后一段（不按压缩包里的路径写文件）；分组只拿上一层文件夹的名字，同样校验
            parts = [p for p in i.filename.replace("\\", "/").split("/") if p]
            g = group
            if zip_groups and len(parts) > 1:
                try:
                    g = check_name(parts[-2], "组名")
                except ValueError:
                    g = group
            if i.file_size > MAX_FILE:
                out["failed"].append({"name": parts[-1], "error": "太大了"})
                continue
            one(g, parts[-1], z.read(i))
        return out
    one(group, name, data)
    return out


def _trash(d: Path, f: Path) -> None:
    t = d / TRASH
    t.mkdir(exist_ok=True)
    rel = f.relative_to(d).as_posix().replace("/", "__")
    shutil.move(str(f), str(t / f"{time.strftime('%Y%m%d-%H%M%S')}_{rel}"))


def remove(cfg: dict, paths: list[str]) -> int:
    """删几张图（挪进 .trash）。返回删了几张。"""
    d, n = root(cfg), 0
    for p in paths:
        f = resolve(cfg, p)
        if f:
            _trash(d, f)
            n += 1
    return n


def move(cfg: dict, paths: list[str], group: str) -> int:
    d = root(cfg)
    group = check_name(group, "组名")
    g = d / group
    g.mkdir(parents=True, exist_ok=True)
    n = 0
    for p in paths:
        f = resolve(cfg, p)
        if f and f.parent != g:
            shutil.move(str(f), str(_free(g, f.stem) if (g / f.name).exists() else g / f.name))
            n += 1
    return n


def rename(cfg: dict, path: str, name: str) -> str:
    f = resolve(cfg, path)
    if not f:
        raise ValueError("没有这张图")
    stem = check_name(Path(name).stem if name.lower().endswith(tuple(IMG_EXT)) else name, "文件名")
    to = f.with_name(stem + f.suffix)
    if to.exists() and to != f:
        raise ValueError(f"这个组里已经有「{to.name}」")
    f.rename(to)
    return to.relative_to(root(cfg)).as_posix()


def make_group(cfg: dict, name: str) -> str:
    d = root(cfg)
    if not d:
        raise ValueError("设置里没配表情库目录（[cover] stickers）")
    name = check_name(name, "组名")
    (d / name).mkdir(parents=True, exist_ok=True)
    return name


def rename_group(cfg: dict, old: str, new: str) -> str:
    d = root(cfg)
    old, new = check_name(old, "组名"), check_name(new, "组名")
    if not (d / old).is_dir():
        raise ValueError(f"没有「{old}」这个组")
    if (d / new).exists():
        raise ValueError(f"已经有「{new}」这个组")
    (d / old).rename(d / new)
    _repin(cfg, "lib:" + old, "lib:" + new)
    return new


def drop_group(cfg: dict, name: str) -> int:
    """删一个组（里面的图一起挪进 .trash）。返回挪了几张。"""
    d = root(cfg)
    name = check_name(name, "组名")
    g = d / name
    if not g.is_dir():
        raise ValueError(f"没有「{name}」这个组")
    n = 0
    for f in list(g.iterdir()):
        if f.is_file():
            _trash(d, f)
            n += 1
    shutil.rmtree(g, ignore_errors=True)
    _repin(cfg, "lib:" + name, None)
    return n


_thumbs: dict[tuple, bytes] = {}


def thumb(cfg: dict, path: str, w: int) -> bytes | None:
    """缩略图（PNG，宽 w，按比例；动图是第一帧）；没有这张图返回 None。按 (文件, 大小, 修改时间, 宽) 缓存在内存里。"""
    f = resolve(cfg, path)
    if not f:
        return None
    st = f.stat()
    k = (str(f), st.st_size, st.st_mtime, w)
    if k not in _thumbs:
        with Image.open(f) as im:
            im.seek(0)
            im = im.convert("RGBA")
            if im.width > w:
                im = im.resize((w, max(1, round(im.height * w / im.width))), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "PNG")
        if len(_thumbs) > 2000:
            _thumbs.clear()
        _thumbs[k] = buf.getvalue()
    return _thumbs[k]
