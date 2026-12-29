"""封面字体：给封面字挑字体。

有哪些字体：这台电脑装的字体（Windows 的 Fonts 文件夹 + 只给这个用户装的）里能写中文的，加上自己放的字体文件夹（[cover] fonts，
默认 data/fonts，放 .ttf / .otf / .ttc，不用安装）。能写中文 = 字体里有 CHECK 里这些字（简体常用字 + 成员名：日文、繁体字体缺「们这说」，
缺「琳」的封面上写不出成员名）。系统字体里太细的（字重低于 MIN_WEIGHT，Light、Thin 这些）和 Windows 给界面用的「… UI」不列，
字体文件夹里放的都列。可变字体（一个文件里粗细连续可调）按它自带的几档（Regular、Bold、Black…）各算一个。

字体编号（存在封面图层的 font、候选的 cover_typo.font 里）：「lib:相对字体文件夹的路径」/「sys:系统字体的文件名」，字体集（.ttc）
后面接「#第几个」，可变字体接「@字重」（wght 轴的值）。"" = 默认的封面字体（[cover] font_file，不在就按 FALLBACK 找）。
编号只认这两种、只在这几个文件夹里找，不出文件夹。

浏览器（封面编辑器、字体预览）认不了字体集（.ttc）：face_bytes 把其中一个拆成单独的字体文件给它。
读字体文件只用标准库（表目录、name、cmap、OS/2、fvar 几张表），不加 fontTools 依赖；画字用 Pillow。"""

from __future__ import annotations

import functools
import io
import json
import os
import re
import struct
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from PIL import Image, ImageDraw, ImageFont

from .config import resolve_path

FONTS_DIR = "data/fonts"
FALLBACK = ["C:/Windows/Fonts/HarmonyOS_Sans_SC_Bold.ttf", "C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf"]
EXTS = (".ttf", ".otf", ".ttc", ".otc")
CHECK = "的一是们这说话嘉然乃琳贝拉"
MIN_WEIGHT = 400
_KEY = re.compile(r"^(lib|sys):(.+?)(?:#(\d{1,3}))?(?:@(\d{1,4}(?:\.\d+)?))?$")
_ZH = (0x0804, 0x1004, 0x0404, 0x0C04, 0x1404)  # 简体中文（大陆、新加坡）优先，再繁体
_PLAIN = {"regular", "normal", "book", "roman", "standard", "常规", "标准", "正常", "標準", "常規"}


@dataclass(frozen=True)
class Face:
    """一个能用的字体：哪个文件、字体集里第几个、可变字体的各轴取值（按 fvar 里轴的顺序；静态字体是 None）。"""
    path: Path
    index: int = 0
    coords: tuple[float, ...] | None = None
    wght: float | None = None


def root(cfg: dict) -> Path | None:
    """自己放字体的文件夹（[cover] fonts，默认 data/fonts）。"""
    where = str(cfg["cover"].get("fonts", FONTS_DIR) or "")
    return resolve_path(where) if where else None


def system_dirs() -> list[Path]:
    """这台电脑装的字体：系统的 + 只给这个用户装的（Windows 10 起右键「安装」默认装到这）。别的系统不找。测试里换掉。"""
    if os.name != "nt":
        return []
    out = [Path(os.environ.get("WINDIR") or "C:/Windows") / "Fonts"]
    if os.environ.get("LOCALAPPDATA"):
        out.append(Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "Windows" / "Fonts")
    return [d for d in out if d.is_dir()]


def default_path(cfg: dict) -> Path | None:
    """默认的封面字体：[cover] font_file，不在就按 FALLBACK 找第一个在的。"""
    for f in [cfg["cover"].get("font_file"), *FALLBACK]:
        if f and Path(f).is_file():
            return Path(f)
    return None


# ---------- 读字体文件（只读几张小表） ----------

def _u16(b: bytes, o: int) -> int:
    return struct.unpack_from(">H", b, o)[0]


def _offsets(f) -> tuple[list[int], bool]:
    """字体文件里每个字体的表目录在哪：普通字体只有一个（0），字体集（ttcf）有几个。"""
    f.seek(0)
    h = f.read(12)
    if h[:4] == b"ttcf":
        n = struct.unpack(">I", h[8:12])[0]
        if not 0 < n <= 64:
            raise ValueError("字体集里的字体数不对")
        return list(struct.unpack(f">{n}I", f.read(4 * n))), True
    return [0], False


def _tables(f, off: int) -> dict[bytes, tuple[int, int]]:
    f.seek(off)
    h = f.read(12)
    if len(h) < 12 or h[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        raise ValueError("不是 TrueType / OpenType 字体")
    n = _u16(h, 4)
    d = f.read(16 * n)
    if len(d) < 16 * n:
        raise ValueError("字体文件不完整")
    return {d[i * 16:i * 16 + 4]: struct.unpack_from(">II", d, i * 16 + 8) for i in range(n)}


def _read(f, tab: dict, tag: bytes, limit: int | None = None) -> bytes | None:
    if tag not in tab:
        return None
    o, n = tab[tag]
    f.seek(o)
    return f.read(n if limit is None else min(n, limit))


def _names(b: bytes) -> dict[int, dict[int, str]]:
    """name 表里 Windows 平台（UTF-16）的名字：{nameID: {语言: 字}}。"""
    out: dict[int, dict[int, str]] = {}
    if not b or len(b) < 6:
        return out
    count, so = _u16(b, 2), _u16(b, 4)
    for i in range(count):
        o = 6 + 12 * i
        if o + 12 > len(b):
            break
        pid, _eid, lid, nid, ln, off = struct.unpack_from(">HHHHHH", b, o)
        if pid != 3:
            continue
        try:
            s = b[so + off:so + off + ln].decode("utf-16-be").strip("\x00 ")
        except UnicodeDecodeError:
            continue
        if s:
            out.setdefault(nid, {})[lid] = s
    return out


def _local(d: dict[int, str] | None, zh: bool = True) -> str:
    d = d or {}
    if zh:
        for lid in _ZH:
            if d.get(lid):
                return d[lid]
    return d.get(0x0409) or next(iter(d.values()), "")


def _family_sub(names: dict) -> tuple[str, str, str]:
    """(显示用的字体名, 字重那一截, 英文字体名)：中文名优先；字体名用 16 号（不带字重的）就配 17 号，用 1 号就配 2 号，免得「黑体 Heavy Heavy」。"""
    for fam, sub in ((16, 17), (1, 2)):
        for lid in _ZH:
            if (names.get(fam) or {}).get(lid):
                return names[fam][lid], _local(names.get(sub)) or _local(names.get(2)), _local(names.get(fam), zh=False)
    for fam, sub in ((16, 17), (1, 2)):
        if names.get(fam):
            return _local(names[fam], zh=False), _local(names.get(sub), zh=False), _local(names[fam], zh=False)
    return "", "", ""


def _has4(b: bytes, off: int, c: int) -> bool:
    seg = _u16(b, off + 6) // 2
    ends = off + 14
    starts, deltas = ends + 2 * seg + 2, ends + 4 * seg + 2
    ranges = deltas + 2 * seg
    lo, hi = 0, seg
    while lo < hi:  # 第一个 endCode >= c 的段
        mid = (lo + hi) // 2
        if _u16(b, ends + 2 * mid) < c:
            lo = mid + 1
        else:
            hi = mid
    if lo >= seg or _u16(b, starts + 2 * lo) > c:
        return False
    s, d, ro = _u16(b, starts + 2 * lo), _u16(b, deltas + 2 * lo), _u16(b, ranges + 2 * lo)
    if ro == 0:
        return (c + d) & 0xFFFF != 0
    p = ranges + 2 * lo + ro + 2 * (c - s)
    if p + 2 > len(b):
        return False
    g = _u16(b, p)
    return g != 0 and (g + d) & 0xFFFF != 0


def _has12(b: bytes, off: int, c: int) -> bool:
    n = struct.unpack_from(">I", b, off + 12)[0]
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) // 2
        s, e = struct.unpack_from(">II", b, off + 16 + 12 * mid)
        if e < c:
            lo = mid + 1
        elif s > c:
            hi = mid
        else:
            return True
    return False


def has_chars(cmap: bytes | None, chars: str) -> bool:
    """cmap 表里这些字都有没有（用 Unicode 的子表：格式 12 或 4）。"""
    if not cmap or len(cmap) < 4:
        return False
    subs = {}
    for i in range(_u16(cmap, 2)):
        if 4 + 8 * i + 8 > len(cmap):
            break
        pid, eid, off = struct.unpack_from(">HHI", cmap, 4 + 8 * i)
        subs[(pid, eid)] = off
    for k in ((3, 10), (0, 6), (0, 4), (3, 1), (0, 3), (0, 2), (0, 1), (0, 0)):
        off = subs.get(k)
        if off is None or off + 16 > len(cmap):
            continue
        fmt = _u16(cmap, off)
        try:
            if fmt == 12:
                return all(_has12(cmap, off, ord(ch)) for ch in chars)
            if fmt == 4:
                return all(_has4(cmap, off, ord(ch)) for ch in chars)
        except struct.error:
            return False
    return False


def _fvar(b: bytes | None) -> tuple[list[tuple[str, float, float, float]], list[tuple[int, list[float]]]]:
    """可变字体的轴 [(tag, 最小, 默认, 最大)] 和自带的几档 [(名字的 nameID, 各轴取值)]。"""
    if not b or len(b) < 16:
        return [], []
    aoff, _, na, asz, ni, isz = struct.unpack_from(">HHHHHH", b, 4)
    axes = []
    for i in range(na):
        o = aoff + i * asz
        tag = b[o:o + 4].decode("latin-1")
        mn, df, mx = (struct.unpack_from(">i", b, o + 4 + 4 * k)[0] / 65536 for k in range(3))
        axes.append((tag, mn, df, mx))
    insts = []
    for i in range(ni):
        o = aoff + na * asz + i * isz
        if o + 4 + 4 * na > len(b):
            break
        insts.append((_u16(b, o), [struct.unpack_from(">i", b, o + 4 + 4 * k)[0] / 65536 for k in range(na)]))
    return axes, insts


@dataclass
class _Info:
    """一个文件里的一个字体（字体集里的一个）读出来的东西。"""
    index: int
    family: str
    sub: str
    en: str
    weight: int
    cjk: bool
    axes: list
    insts: list  # [(字重那一截的名字, 各轴取值)]
    legacy: str = ""  # name 表 1 号（老式的字体族名，Bold / Italic 以外的字重带在名字里，如「Source Han Sans SC Heavy」），英文优先：字幕的 ASS 样式写它


_scan_lock = threading.Lock()
_scan_cache: dict[tuple[str, int, int], tuple[bool, list[_Info]]] = {}


def _scan(p: Path) -> tuple[bool, list[_Info]]:
    """读一个字体文件：(是不是字体集, 里面每个字体)。按 路径 + 大小 + 修改时间 记着，同一个文件只读一次。读不了的返回空。"""
    try:
        st = p.stat()
    except OSError:
        return False, []
    k = (str(p), st.st_size, st.st_mtime_ns)
    with _scan_lock:
        if k in _scan_cache:
            return _scan_cache[k]
    out: list[_Info] = []
    coll = False
    try:
        with open(p, "rb") as f:
            offs, coll = _offsets(f)
            for i, off in enumerate(offs):
                try:
                    tab = _tables(f, off)
                    names = _names(_read(f, tab, b"name") or b"")
                    fam, sub, en = _family_sub(names)
                    os2 = _read(f, tab, b"OS/2", 8)
                    weight = _u16(os2, 4) if os2 and len(os2) >= 6 else 400
                    axes, insts = _fvar(_read(f, tab, b"fvar"))
                    out.append(_Info(i, fam or p.stem, sub, en, weight, has_chars(_read(f, tab, b"cmap"), CHECK), axes,
                                     [(_local(names.get(nid)) or "", co) for nid, co in insts],
                                     _local(names.get(1), zh=False) or en or fam or p.stem))
                except (ValueError, struct.error, OSError):
                    continue
    except (OSError, ValueError, struct.error):
        out = []
    with _scan_lock:
        _scan_cache[k] = (coll, out)
    return coll, out


# ---------- 字体编号 ----------

def _wght_axis(axes: list) -> int | None:
    return next((i for i, a in enumerate(axes) if a[0] == "wght"), None)


def _inside(base: Path, rel: str) -> Path | None:
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    if rel.startswith("/") or ":" in rel or len(parts) > 3 or any(x in ("", ".", "..") for x in parts):
        return None
    p = base.joinpath(*parts)
    try:
        if not p.resolve().is_relative_to(base.resolve()):
            return None
    except (OSError, ValueError):
        return None
    return p


def file_of(cfg: dict, key: str) -> Path | None:
    """字体编号指的文件（不看是不是能写中文）；编号不对、文件不在返回 None。"""
    m = _KEY.match(str(key or ""))
    if not m or not m.group(2).lower().endswith(EXTS):
        return None
    src, rel = m.group(1), m.group(2)
    if src == "lib":
        base = root(cfg)
        p = _inside(base, rel) if base else None
        return p if p and p.is_file() else None
    if "/" in rel or "\\" in rel or rel.startswith("."):
        return None
    for d in system_dirs():
        if (d / rel).is_file():
            return d / rel
    return None


def resolve(cfg: dict, key: str) -> Face | None:
    """字体编号 → Face（哪个文件、第几个、可变字体的取值）；编号不对、文件不在、字体集里没有这一个返回 None。"""
    p = file_of(cfg, key)
    if not p:
        return None
    m = _KEY.match(key)
    coll, infos = _scan(p)
    idx = int(m.group(3) or 0)
    if (m.group(3) is not None and not coll) or not any(x.index == idx for x in infos):
        return None
    info = next(x for x in infos if x.index == idx)
    if m.group(4) is None:
        return Face(p, idx)
    wi = _wght_axis(info.axes)
    if wi is None:
        return None
    w = float(m.group(4))
    coords = [a[2] for a in info.axes]
    coords[wi] = min(max(w, info.axes[wi][1]), info.axes[wi][3])
    return Face(p, idx, tuple(coords), coords[wi])


def default_face(cfg: dict) -> Face | None:
    p = default_path(cfg)
    return Face(p, 0) if p else None


def load(cfg: dict, key: str, size: int) -> ImageFont.FreeTypeFont | None:
    """按字体编号拿 Pillow 的字体（key "" = 默认的封面字体）；不在、读不了返回 None。"""
    fc = resolve(cfg, key) if key else default_face(cfg)
    return _open(fc, size) if fc else None


def _open(fc: Face, size: int) -> ImageFont.FreeTypeFont | None:
    try:
        font = ImageFont.truetype(str(fc.path), size, index=fc.index)
        if fc.coords:
            font.set_variation_by_axes(list(fc.coords))
        return font
    except (OSError, ValueError):
        return None


def _display(fam: str, sub: str) -> str:
    return fam if not sub or sub.strip().lower() in _PLAIN else f"{fam} {sub}"


def name_of(cfg: dict, key: str) -> str:
    """字体编号的显示名字（中文名优先，例如「微软雅黑 Bold」「Noto Sans SC Black」）；不在了返回 ""。"""
    fc = resolve(cfg, key) if key else default_face(cfg)
    if not fc:
        return ""
    _, infos = _scan(fc.path)
    info = next((x for x in infos if x.index == fc.index), None)
    if not info:
        return fc.path.stem
    if fc.wght is not None:
        sub = next((n for n, co in info.insts if (wi := _wght_axis(info.axes)) is not None and abs(co[wi] - fc.wght) < 0.5), "")
        return _display(info.family, sub or f"{fc.wght:g}")
    return _display(info.family, info.sub)


# ---------- 列出能用的字体 ----------

_metric_cache: dict[tuple, tuple[float, float] | None] = {}


def _metrics(fc: Face) -> tuple[float, float] | None:
    """字号 1000 时 Pillow 量的上下高度（编辑器在浏览器里按它换算基线）；Pillow 打不开的返回 None（不列）。"""
    k = (str(fc.path), fc.index, fc.coords)
    if k not in _metric_cache:
        font = _open(fc, 1000)
        _metric_cache[k] = (font.getmetrics()[0] / 1000, font.getmetrics()[1] / 1000) if font else None
    return _metric_cache[k]


def _mtime(p: Path) -> int:
    try:
        return int(p.stat().st_mtime)
    except OSError:
        return 0


def file_url(key: str, p: Path | None) -> str:
    return f"/api/cover/fonts/file?key={quote(key, safe='')}&v={_mtime(p) if p else 0}"


def entry(cfg: dict, key: str) -> dict | None:
    """一个字体给页面的：编号、名字、字重、来源、上下高度、给浏览器的地址（可变字体带 wght 和轴的范围）。不在了返回 None。"""
    fc = resolve(cfg, key) if key else default_face(cfg)
    if not fc:
        return None
    mt = _metrics(fc)
    if not mt:
        return None
    _, infos = _scan(fc.path)
    info = next((x for x in infos if x.index == fc.index), None)
    out = {"key": key, "name": name_of(cfg, key), "src": key.split(":", 1)[0] if key else "default", "file": fc.path.name,
           "weight": int(fc.wght) if fc.wght is not None else (info.weight if info else 400),
           "ascent": mt[0], "descent": mt[1], "url": file_url(key, fc.path)}
    if fc.wght is not None and info:
        wi = _wght_axis(info.axes)
        out.update(wght=fc.wght, range=[info.axes[wi][1], info.axes[wi][3]])
    return out


def _keys_of(src: str, rel: str, p: Path, own: bool) -> list[tuple[str, _Info, str]]:
    """一个文件里能列出来的字体：[(编号, 读出来的, 显示名字)]。"""
    coll, infos = _scan(p)
    out = []
    plain = any(not x.en.endswith(" UI") for x in infos if x.cjk)  # 字体集里有不带「UI」的那个：给界面用的「… UI」不另列（字一样）
    for info in infos:
        if not info.cjk or (info.en.endswith(" UI") and (plain or not own)):
            continue
        base = f"{src}:{rel}" + (f"#{info.index}" if coll else "")
        wi = _wght_axis(info.axes)
        if wi is not None and info.insts:  # 可变字体：自带的几档各算一个（同一个字重只列一次）
            seen = set()
            for nm, co in info.insts:
                w = co[wi]
                if w in seen or (not own and w < MIN_WEIGHT):
                    continue
                seen.add(w)
                out.append((f"{base}@{w:g}", info, _display(info.family, nm or f"{w:g}")))
        elif own or info.weight >= MIN_WEIGHT:
            out.append((base, info, _display(info.family, info.sub)))
    return out


def _walk(base: Path, depth: int = 2):
    try:
        items = sorted(base.iterdir())
    except OSError:
        return
    for x in items:
        if x.is_file() and x.suffix.lower() in EXTS:
            yield x
        elif x.is_dir() and depth > 0 and not x.name.startswith("."):
            yield from _walk(x, depth - 1)


def listing(cfg: dict) -> dict:
    """能给封面字选的字体：{default: 默认的那个, fonts: [自己放的…, 系统的…], dir: 字体文件夹}。
    默认字体那个文件、同名的不重复列（自己放的优先）。第一次要读几百个系统字体文件（一两秒），之后按修改时间记着。"""
    dflt = default_face(cfg)
    out, names = [], set()
    d_ent = entry(cfg, "")
    if d_ent:
        names.add(d_ent["name"])
    base = root(cfg)
    if base and base.is_dir():
        for p in _walk(base):
            rel = p.relative_to(base).as_posix()
            for key, _, nm in sorted(_keys_of("lib", rel, p, True), key=lambda x: x[2]):
                e = entry(cfg, key)
                if e and nm not in names:
                    names.add(nm)
                    out.append(e)
    sys_ = []
    seen_files = set()
    for d in system_dirs():
        for p in sorted(d.iterdir()) if d.is_dir() else []:
            if not p.is_file() or p.suffix.lower() not in EXTS or p.name.lower() in seen_files:
                continue
            seen_files.add(p.name.lower())
            for key, info, nm in _keys_of("sys", p.name, p, False):
                if dflt and p.resolve() == dflt.path.resolve() and info.index == dflt.index and "@" not in key:
                    continue
                sys_.append((info.family, int(key.rsplit("@", 1)[1].split(".")[0]) if "@" in key else info.weight, nm, key))
    for _, _, nm, key in sorted(sys_):
        e = entry(cfg, key)
        if e and nm not in names:
            names.add(nm)
            out.append(e)
    return {"default": d_ent, "fonts": out, "dir": str(base) if base else "", "dir_exists": bool(base and base.is_dir())}


def ensure_dir(cfg: dict) -> Path:
    """字体文件夹（没有就建），给「打开字体文件夹」用。"""
    base = root(cfg)
    if not base:
        raise ValueError("设置里没配字体文件夹（[cover] fonts）")
    base.mkdir(parents=True, exist_ok=True)
    return base


# ---------- 收藏的字体 ----------
# 存在字体文件夹的 .prefs.json（和表情库的收藏一样放在素材旁边；_walk 只认字体文件，不会把它当字体），这台电脑上的人共用。
PREFS = ".prefs.json"
MAX_FAVS = 100


def _prefs_file(cfg: dict) -> Path | None:
    base = root(cfg)
    return base / PREFS if base else None


def favs(cfg: dict) -> list[str]:
    """收藏的字体编号（按收藏的先后）；字体卸载了的也留着（再装回来还在），页面上不显示。"""
    f = _prefs_file(cfg)
    try:
        p = json.loads(f.read_text(encoding="utf-8")) if f and f.is_file() else {}
    except (OSError, ValueError):
        p = {}
    v = p.get("favs") if isinstance(p, dict) else None
    return [x for x in v if isinstance(x, str) and _KEY.match(x)] if isinstance(v, list) else []


def set_fav(cfg: dict, key: str, on: bool = True) -> list[str]:
    """收藏 / 取消收藏一个字体（默认字体本来就在最上面，不用收藏）。返回收藏的列表。"""
    key = str(key or "")
    if not _KEY.match(key):
        raise ValueError("收藏的要是字体列表里的一个字体")
    cur = [x for x in favs(cfg) if x != key]
    if on:
        if not resolve(cfg, key):
            raise ValueError("这台电脑上没有这个字体了：点「刷新」再试")
        if len(cur) >= MAX_FAVS:
            raise ValueError(f"最多收藏 {MAX_FAVS} 个字体")
        cur.append(key)
    f = ensure_dir(cfg) / PREFS
    try:
        p = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
    except (OSError, ValueError):
        p = {}
    p = p if isinstance(p, dict) else {}
    p["favs"] = cur
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, f)
    return cur


# ---------- 给浏览器的字体文件、预览图 ----------

@functools.lru_cache(maxsize=2)  # 中文字体一个十几 MB，浏览器拿到后自己缓存一天，这里只留最近两个
def _face_bytes(path: str, mtime: int, index: int) -> bytes:
    data = Path(path).read_bytes()
    if data[:4] != b"ttcf":
        return data
    n = struct.unpack_from(">I", data, 8)[0]
    if not 0 <= index < n:
        raise ValueError("字体集里没有这一个")
    off = struct.unpack_from(">I", data, 12 + 4 * index)[0]
    ver, num = struct.unpack_from(">4sH", data, off)
    recs = [struct.unpack_from(">4sIII", data, off + 12 + 16 * i) for i in range(num)]
    es = max(0, num.bit_length() - 1)
    sr = (1 << es) * 16
    pos = 12 + 16 * num
    dir_, body, head_at = bytearray(), bytearray(), None
    for tag, cs, o, ln in recs:
        t = bytearray(data[o:o + ln])
        if tag == b"head" and ln >= 12:
            t[8:12] = b"\0\0\0\0"  # 全文件的校验和下面重算
            head_at = pos + len(body)
        dir_ += struct.pack(">4sIII", tag, cs, pos + len(body), ln)
        body += t + b"\0" * (-ln % 4)
    out = bytearray(struct.pack(">4sHHHH", ver, num, sr, es, num * 16 - sr)) + dir_ + body
    if head_at is not None:
        total = sum(struct.unpack(f">{len(out) // 4}I", out)) & 0xFFFFFFFF
        struct.pack_into(">I", out, head_at + 8, (0xB1B0AFBA - total) & 0xFFFFFFFF)
    return bytes(out)


def face_bytes(fc: Face) -> bytes:
    """给浏览器的字体文件：普通字体原样；字体集（.ttc）拆出这一个，拼成单独的字体文件（浏览器认不了字体集）。"""
    return _face_bytes(str(fc.path), _mtime(fc.path), fc.index)


def is_cff(data: bytes) -> bool:
    return data[:4] == b"OTTO"


_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


@functools.lru_cache(maxsize=512)
def _preview(path: str, mtime: int, index: int, coords: tuple | None, text: str, color: str, px: int) -> bytes:
    font = _open(Face(Path(path), index, coords), px)
    if not font:
        raise ValueError("这个字体读不了")
    asc, desc = font.getmetrics()
    w = min(int(font.getlength(text)) + 6, 480)
    im = Image.new("RGBA", (max(w, 8), asc + desc + 6), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((3, 3), text, font=font, fill=color)
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def preview_png(cfg: dict, key: str, text: str = "", color: str = "#333333", px: int = 30) -> bytes:
    """字体列表里那一行的预览：用这个字体写 text（最多 10 个字，空的写字体名），透明底 PNG。字体不在了抛 ValueError。"""
    fc = resolve(cfg, key) if key else default_face(cfg)
    if not fc:
        raise ValueError("这台电脑上没有这个字体")
    text = re.sub(r"\s+", " ", str(text or "").replace("/", " ")).strip()[:10] or name_of(cfg, key)[:14] or "封面字"
    return _preview(str(fc.path), _mtime(fc.path), fc.index, fc.coords, text,
                    color if _COLOR.match(color or "") else "#333333", max(12, min(int(px), 64)))


# ---------- 字幕字体 ----------
# 字幕出片时由 ffmpeg 的 libass 画：
# 它（gyan.dev 的 ffmpeg，fontconfig）按字体族名找字（「Microsoft YaHei」「微软雅黑」「SimHei」「黑体」都行），
# 按带粗细的全名（「Microsoft YaHei Bold」「DengXian Bold」）找不到、退回别的字体。所以 ASS 里写 name 表 1 号的族名
# （Bold 以外的字重带在名字里，如「Source Han Sans SC Heavy」）+ 粗体标记：字重 ≥ 600 才标粗，画出来就是列表里选的那一个，不另外加粗。
# 可变字体（一个文件里粗细连续可调）libass 只画默认那一档，不列。这台电脑装的字体（系统的、只给这个用户装的）libass 自己找得到；
# 字体文件夹（[cover] fonts，和封面共用）里放的没装，出片时把它所在的文件夹交给 subtitles 滤镜的 fontsdir（render._render）。

SUB_BOLD = 600  # 字重到这么多算粗体（ASS 的 Bold 标 -1）


def _sub_default(cfg: dict) -> dict:
    ass = str(cfg["render"].get("font") or "Microsoft YaHei")
    name = "微软雅黑 Bold" if ass.lower() in ("microsoft yahei", "微软雅黑") else f"{ass}（粗体）"
    return {"key": "", "ass": ass, "bold": True, "dir": None, "name": name, "weight": 700, "url": "", "missing": False}


def _in_system(p: Path) -> bool:
    try:
        rp = p.resolve().parent
        return any(rp == d.resolve() for d in system_dirs())
    except OSError:
        return False


def sub_font(cfg: dict, key: str | None = None) -> dict:
    """字幕用的字体（[subtitle] font；给了 key 就看它）：{key, ass（ASS 样式里写的族名）, bold, dir（出片时要交给 libass 的字体文件夹，
    这台电脑装了的是 None）, name（显示的名字）, weight, url（给浏览器的字体文件，默认的是 ""）, missing（设了但这台电脑上没有了 / 是可变字体：
    这时其余各项是默认的）}。"" = 默认：[render] font（微软雅黑）加粗，和原来一样。"""
    key = str(cfg["subtitle"].get("font") or "") if key is None else str(key or "")
    dflt = _sub_default(cfg)
    if not key:
        return dflt
    fc = resolve(cfg, key)
    info = next((x for x in _scan(fc.path)[1] if x.index == fc.index), None) if fc else None
    if not fc or not info or fc.wght is not None:
        return {**dflt, "missing": True, "want": key}
    return {"key": key, "ass": info.legacy or info.en or info.family, "bold": info.weight >= SUB_BOLD,
            "dir": None if _in_system(fc.path) else fc.path.parent, "name": name_of(cfg, key), "weight": info.weight,
            "url": file_url(key, fc.path), "missing": False}


def key_for(cfg: dict, p: Path, index: int = 0) -> str | None:
    """字体文件 → 字体编号（在字体文件夹里的 lib:，在这台电脑字体文件夹里的 sys:），都不在返回 None。"""
    coll, _ = _scan(p)
    tail = f"#{index}" if coll else ""
    base = root(cfg)
    try:
        if base and p.resolve().is_relative_to(base.resolve()):
            return f"lib:{p.resolve().relative_to(base.resolve()).as_posix()}{tail}"
    except (OSError, ValueError):
        pass
    return f"sys:{p.name}{tail}" if _in_system(p) else None


def sub_listing(cfg: dict) -> dict:
    """设置页给字幕选的字体：{default, fonts, dir, dir_exists}。fonts = 封面那份（listing）去掉可变字体，加回封面的默认字体那个文件
    （封面列表里它写成「默认」，字幕的默认是微软雅黑），每个多带 ass / bold；和字幕默认的一样（族名、粗不粗都一样）的、
    和前面某个一样的（libass 分不出是哪个）不重复列。"""
    base = listing(cfg)
    items = [e for e in base["fonts"] if "@" not in e["key"]]
    dp = default_path(cfg)
    k = key_for(cfg, dp) if dp else None
    if k and all(e["key"] != k for e in items) and (e := entry(cfg, k)):
        at = next((i for i, x in enumerate(items) if x["src"] == "sys"), len(items))
        items.insert(at, e)
    d = sub_font(cfg, "")
    seen = {(d["ass"].lower(), True)}
    out = []
    for e in items:
        sf = sub_font(cfg, e["key"])
        sig = (sf["ass"].lower(), sf["bold"])
        if sf["missing"] or sig in seen:
            continue
        seen.add(sig)
        out.append({**e, "ass": sf["ass"], "bold": sf["bold"]})
    return {"default": {kk: v for kk, v in d.items() if kk != "dir"}, "fonts": out, "dir": base["dir"], "dir_exists": base["dir_exists"]}
