"""片尾：出片时在成片最后接一段自己的视频。

同一段直播常有好几个人切，接一段自己的片尾（账号名、关注提示之类）成片就和别人的不一样（防撞车）。
- 片尾视频放在片尾文件夹（[render] outro_dir，默认 data/outros）：设置页「出片默认」上传，或者点「打开文件夹」自己拷进去。
- 全局默认 [render] outro：文件夹里的文件名，"" = 不加。
- 每条候选单独选：候选的 outro，没写 = 跟全局，"" = 这一条不加，文件名 = 这一条接这个（审核页面出片那一行「片尾」）。
- 出片（render._render）：字幕、弹幕、SC 卡片都压好以后再接上，片尾上不压这些；缩放到成片的大小（比例不同补黑边）、帧率跟成片，
  声音只统一格式、不跟着统一音量；片尾没声音补静音。成片效果预览不接。
- 要接的片尾文件没了：出片报错，不悄悄不接（要防撞的投上去照样撞），让人去设置页重选或者这一条选「不加」。
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from . import media
from .config import resolve_path
from .cut import AFMT

DEFAULT_DIR = "data/outros"
EXTS = (".mp4", ".mov", ".mkv", ".flv", ".webm", ".m4v", ".avi", ".ts")
MAX_BYTES = 1 << 30  # 上传最大 1 GB（片尾一般几秒、几 MB）

_info_cache: dict[tuple, dict] = {}


def folder(cfg: dict) -> Path:
    """片尾文件夹（[render] outro_dir，默认 data/outros）。"""
    return resolve_path(str(cfg["render"].get("outro_dir") or DEFAULT_DIR))


def ensure_dir(cfg: dict) -> Path:
    d = folder(cfg)
    d.mkdir(parents=True, exist_ok=True)
    return d


def files(cfg: dict) -> list[Path]:
    """文件夹里的片尾视频（按文件名排；不是视频扩展名的、隐藏文件不算）。"""
    d = folder(cfg)
    if not d.is_dir():
        return []
    return sorted((f for f in d.iterdir() if f.is_file() and f.suffix.lower() in EXTS and not f.name.startswith(".")),
                  key=lambda f: f.name.lower())


def global_name(cfg: dict) -> str:
    """全局默认接哪个片尾（[render] outro），"" = 不加。"""
    v = cfg["render"].get("outro")
    return v.strip() if isinstance(v, str) else ""


def choice(cfg: dict, c: dict | None) -> str:
    """这一条接哪个片尾：候选单独选的（outro，"" = 不加）> 全局。"""
    v = (c or {}).get("outro")
    return v.strip() if isinstance(v, str) else global_name(cfg)


def check_name(cfg: dict, name: str) -> str:
    """接口给的片尾名："" = 不加；别的要是片尾文件夹里有的文件（只认文件名，不认路径）。不对抛 ValueError。"""
    name = (name or "").strip()
    if not name:
        return ""
    if Path(name).name != name or name in (".", ".."):
        raise ValueError("片尾只能选片尾文件夹里的文件")
    if not any(f.name == name for f in files(cfg)):
        raise ValueError(f"片尾文件夹里没有「{name}」（{folder(cfg)}）：先在设置页「出片默认」上传，或者拷进这个文件夹")
    return name


def info(cfg: dict, p: Path) -> dict:
    """片尾视频的时长、尺寸、有没有声音（ffprobe；按路径 + 大小 + 修改时间缓存）。不是能用的视频抛 ValueError。"""
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key not in _info_cache:
        try:
            m = media.probe(cfg, p)
        except Exception as e:  # noqa: BLE001 — ffprobe 读不了（不是视频、坏文件）都一样说
            raise ValueError(f"「{p.name}」读不出来，不像是视频文件") from e
        if not m.get("vcodec") or not m.get("width") or m.get("duration", 0) <= 0:
            raise ValueError(f"「{p.name}」里没有画面（要视频文件，不能只有声音或是图片）")
        _info_cache[key] = {"duration": round(float(m["duration"]), 3), "width": m["width"], "height": m["height"],
                            "audio": bool(m.get("acodec"))}
    return dict(_info_cache[key])


def listing(cfg: dict) -> list[dict]:
    """设置页、审核页面列的片尾：[{name, size, duration, width, height, audio} 或 {name, size, error}]。"""
    out = []
    for f in files(cfg):
        row = {"name": f.name, "size": f.stat().st_size}
        try:
            row.update(info(cfg, f))
        except (OSError, ValueError) as e:
            row["error"] = str(e)
        out.append(row)
    return out


def _sig(p: Path) -> str:
    st = p.stat()
    return f"{st.st_size}-{int(st.st_mtime)}"


def params_for(cfg: dict, c: dict) -> dict | None:
    """记进出片记录 params 的片尾（不接 = None，老记录的设置不变）：{name, sig}，sig 是文件大小 + 修改时间，换了同名的片尾也算设置变了。
    文件没了记 missing（出片时 for_render 报错）。"""
    name = choice(cfg, c)
    if not name:
        return None
    p = folder(cfg) / name
    return {"name": name, "sig": _sig(p)} if p.is_file() else {"name": name, "missing": True}


def for_render(cfg: dict, c: dict) -> dict | None:
    """出片要接的片尾：{name, path, sig, duration, width, height, audio}；不接 = None。
    选了的文件没了 / 读不出来抛 RuntimeError（不悄悄不接）。"""
    name = choice(cfg, c)
    if not name:
        return None
    p = folder(cfg) / name
    own = isinstance((c or {}).get("outro"), str)
    where = "这一条在审核页面出片那一行「片尾」选的" if own else "设置页「出片默认」里选的全局片尾"
    if Path(name).name != name or not p.is_file():
        raise RuntimeError(f"片尾「{name}」找不到了（{where}，文件夹 {folder(cfg)}）：重新上传 / 拷回去，或者改选别的、选「不加」")
    try:
        meta = info(cfg, p)
    except ValueError as e:
        raise RuntimeError(f"片尾{e}（{where}）：换一个片尾，或者选「不加」") from None
    return {"name": name, "path": p, "sig": _sig(p), **meta}


def chain(k: int, o: dict, size: tuple[int, int], fps: float) -> list[str]:
    """片尾（第 k 个输入）统一成和成片一样的画面、声音格式，输出 [ov] [oa]：缩放到成片大小、比例不同补黑边，帧率跟成片；
    声音 48k 立体声，没有声音的补同样长的静音。"""
    w, h = size
    v = (f"[{k}:v:0]setpts=PTS-STARTPTS,fps={fps:g},scale={w}:{h}:force_original_aspect_ratio=decrease,"
         f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,settb=AVTB[ov]")
    a = (f"[{k}:a:0]aresample=48000,{AFMT},asetpts=PTS-STARTPTS[oa]" if o.get("audio")
         else f"anullsrc=r=48000:cl=stereo,atrim=duration={float(o['duration']):.3f},{AFMT}[oa]")
    return [v, a]


def append(args: list[str], graph: str, o: dict, size: tuple[int, int], fps: float,
           main: tuple[str, str] = ("vmain", "amain"), out: tuple[str, str] = ("v", "a")) -> tuple[list[str], str]:
    """在拼好、压好的成片（main 两个标签）后面接上片尾，输出 out 两个标签。片尾是新加的最后一个输入。"""
    k = args.count("-i")
    lines = chain(k, o, size, fps)
    lines.append(f"[{main[0]}][{main[1]}][ov][oa]concat=n=2:v=1:a=1[{out[0]}][{out[1]}]")
    return [*args, "-i", str(o["path"])], graph + ";" + ";".join(lines)


_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(name: str) -> str:
    """上传时浏览器给的文件名 → 能放进文件夹的文件名（去掉路径和 Windows 不让用的字符）；扩展名不是视频的报 ValueError。"""
    name = _BAD.sub("_", (name or "").replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")  # 不用 Path：Windows 上「a:b」会当成盘符
    if not name:
        name = "片尾.mp4"
    if Path(name).suffix.lower() not in EXTS:
        raise ValueError(f"片尾要是视频文件（{' / '.join(EXTS)}）")
    return name


def save(cfg: dict, name: str, tmp: Path) -> dict:
    """把上传到临时文件 tmp 的视频放进片尾文件夹（同名的不覆盖，加「 (2)」），核对是能用的视频。返回这一个的 listing 那一行。
    读不出来的删掉、抛 ValueError。"""
    name = safe_name(name)
    try:
        meta = info(cfg, tmp)
    except ValueError as e:
        tmp.unlink(missing_ok=True)
        raise ValueError(str(e).replace(f"「{tmp.name}」", f"「{name}」")) from None
    d = ensure_dir(cfg)
    dst, n = d / name, 2
    while dst.exists():
        dst = d / f"{Path(name).stem} ({n}){Path(name).suffix}"
        n += 1
    shutil.move(str(tmp), dst)
    return {"name": dst.name, "size": dst.stat().st_size, **meta}
