"""出片用什么编码：CPU（libx264）还是显卡（N 卡 NVENC / A 卡 AMF / Intel QSV）。

"支持 A 卡和 I 卡……允许用户自己选择，
默认选择最适合自己显卡的，也可以选择切换 CPU 编码"。

- 配置只有一项 `[render] video_codec`：auto（默认）/ libx264（CPU）/ h264_nvenc（N 卡）/ h264_amf（A 卡）/ h264_qsv（Intel）。
设置页第 6 步改（setup.save_encoder）。别的值（libx265、hevc_nvenc……）原样交给 ffmpeg。
- auto：看这台电脑有哪些独显（注册表里的显示适配器，不是 Windows 就问 nvidia-smi；核显不算，`integrated`），按 N 卡 → A 卡 → Intel
  的顺序真压 1 秒测试画面（参数和出片一模一样，`probe`），用第一个压成功的，都不行、只有核显都用 CPU。只看型号不够：驱动太旧、某种码率控制这块卡不支持，都要试了才知道。
- 画质：显卡在 [render] cq 上加 CQ_OFFSET，出的文件和 CPU 差不多大。结果记在 data/encoder.json（`cache_path`），ffmpeg（路径、大小、修改时间）、
  显卡（名字、驱动版本）或者出片参数（[render] cq / preset）变了才重新试。只在出片时（第一次、或者上面这些变了）和设置页点
  「检测」时试，平时不碰显卡；`peek` / `status` 只读记下的结果（模块状态、设置页、费用统计用）。
- 出片时显卡编码失败：render._encode 换 CPU 把同一条命令再跑一次、日志里说一声（`report` 记下来）；连着失败 FAIL_LIMIT 次
  就把那个编码器记成不能用：auto 改挑下一个，手动选的照旧先试它（设置页标出来）。换驱动 / 换 ffmpeg、点「检测」都会重新算。
- 测试里不真试显卡：tests/conftest.py 把 `_run_probe` 换成直接失败（auto 一律落到 CPU）、`cache_path` 换成临时目录。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import resolve_path

AUTO, CPU = "auto", "libx264"
# 硬件编码器：这个顺序也是 auto 挑的顺序（N 卡、A 卡独显常见，Intel 多半是核显，放最后）
HW = ("h264_nvenc", "h264_amf", "h264_qsv")
CHOICES = (AUTO, *HW, CPU)  # 设置页上的顺序
LABELS = {AUTO: "自动", "h264_nvenc": "N 卡", "h264_amf": "A 卡", "h264_qsv": "Intel 显卡", CPU: "CPU"}
FAMILY = {"nvenc": "nvidia", "amf": "amd", "qsv": "intel"}  # 编码器名字的后缀 → 哪家的显卡
FAMILY_LABEL = {"nvenc": "N 卡", "amf": "A 卡", "qsv": "Intel 显卡"}
VENDOR_NAMES = {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel"}
# 显卡的画质数值在 [render] cq（CPU 的 crf）上加多少，让成片和 CPU 出的差不多大。
# N 卡 +9 33.3 MB、0.976（+0 是 94 MB）；
# A 卡（核显）+6 31.1 MB、0.970（+0 是 70 MB）。Intel 这台电脑没有，没量、不加。N 卡开前瞻 / B 帧参考几乎没差别，A 卡开 B 帧慢七成、老卡不一定支持，都没加
CQ_OFFSET = {"nvenc": 9, "amf": 6, "qsv": 0}
FAIL_LIMIT = 2       # 出片时连着失败几次就记成不能用
PROBE_TIMEOUT = 60   # 试一次最多等几秒（第一次初始化显卡驱动可能要几秒）
PROBE_INPUT = "testsrc2=size=1280x720:rate=30:duration=1"

_LOCK = threading.RLock()  # 预览、出片两个队列同时出片时别一起去试
_ADAPTERS: list[dict] | None = None


# ---------- 编码器名字 ----------

def _family(codec: str) -> str:
    """h264_nvenc → nvenc；不是硬件编码器 → ""。"""
    suf = (codec or "").rsplit("_", 1)[-1]
    return suf if "_" in (codec or "") and suf in FAMILY else ""


def is_hw(codec: str) -> bool:
    return bool(_family(codec))


def label(codec: str) -> str:
    """给人看的名字：N 卡 / A 卡 / Intel 显卡 / CPU / 自动；别的编码器原样。"""
    return LABELS.get(codec) or FAMILY_LABEL.get(_family(codec)) or codec


def enc_text(codec: str) -> str:
    """「N 卡编码」「CPU 编码」「Intel 显卡编码」（英文结尾的空一格）。"""
    s = label(codec)
    return s + ("编码" if re.search(r"[一-鿿]$", s) else " 编码")


def configured(cfg: dict) -> str:
    """config.toml 里写的（没写 = auto）。"""
    return str((cfg.get("render") or {}).get("video_codec") or AUTO).strip() or AUTO


def vendor_of(name: str) -> str:
    """显卡名字 → nvidia / amd / intel / ""（认不出的不算）。"""
    n = (name or "").lower()
    if re.search(r"nvidia|geforce|quadro|tesla|\brtx\b|\bgtx\b", n):
        return "nvidia"
    if re.search(r"\bamd\b|radeon|\bati\b|firepro", n):
        return "amd"
    if re.search(r"intel|\barc\b|iris|uhd graphics|hd graphics", n):
        return "intel"
    return ""


def integrated(name: str) -> bool:
    """是不是核显（处理器自带的显卡）：AMD 的「Radeon(TM) Graphics」「Radeon 780M Graphics」「Vega 8 Graphics」，
    Intel 的 UHD / Iris / 不带型号的「Arc(TM) Graphics」「Arc 140V」。独显：N 卡都是；AMD 带 RX / Pro / FirePro 的，
    还有不带「Graphics」的老卡（HD 7970、R9 390）；Intel 带 A / B 开头型号的 Arc（A770、B580、Pro A60）。"""
    v, n = vendor_of(name), name or ""
    if v == "amd":
        if re.search(r"Vega\s*\d+\s+Graphics", n, re.I):  # 锐龙 2400G / 3400G 的核显叫「Radeon(TM) RX Vega 11 Graphics」
            return True
        if re.search(r"\bRX\b|\bPro\b|FirePro|Instinct", n, re.I):
            return False
        return bool(re.search(r"Graphics|\b\d{3}M\b", n, re.I))
    if v == "intel":
        return not re.search(r"\bArc\b.*\b(Pro\s+)?[AB]\d{2,3}\b", n, re.I)
    return False


# ---------- 出片参数 ----------

def video_args(cfg: dict, codec: str, preview: bool = False) -> list[str]:
    """ffmpeg 的视频编码参数。画质按 [render] cq（CPU 的 crf，数越小越清楚）；显卡（N 卡 cq、A 卡 qp、Intel global_quality）
    在它上面加 CQ_OFFSET，出的文件和 CPU 差不多大。preset 只给 N 卡用。preview = 审核页面的低清预览：一律 H.264（浏览器都能放）、求快。
    Intel（QSV）只收 nv12 的画面，别的都给 yuv420p（成片都是 8 位 4:2:0）。"""
    r = cfg["render"]
    fam = _family(codec)
    cq = r.get("cq", 21)
    q = 30 if preview else max(0, min(51, int(round(float(cq))) + CQ_OFFSET.get(fam, 0)))
    if fam == "nvenc":
        if preview:
            return ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "32", "-b:v", "0", "-pix_fmt", "yuv420p"]
        return ["-c:v", codec, "-preset", str(r.get("preset") or "p5"), "-tune", "hq", "-rc", "vbr", "-cq", str(q), "-b:v", "0",
                "-maxrate", "25M", "-bufsize", "50M", "-pix_fmt", "yuv420p"]
    if fam == "amf":
        # 固定量化（cqp）每块 A 卡都支持；P / B 帧比 I 帧粗一点，省点码率（qvbr 实测又慢又糊，不用）
        return ["-c:v", "h264_amf" if preview else codec, "-quality", "speed" if preview else "quality", "-rc", "cqp",
                "-qp_i", str(q), "-qp_p", str(min(51, q + 2)), "-qp_b", str(min(51, q + 4)), "-pix_fmt", "yuv420p"]
    if fam == "qsv":
        return ["-c:v", "h264_qsv" if preview else codec, "-preset", "veryfast" if preview else "medium",
                "-global_quality", str(q), "-pix_fmt", "nv12"]
    if preview:
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p"]
    return ["-c:v", codec, "-preset", "medium", "-crf", str(cq), "-pix_fmt", "yuv420p"]


def short_error(text: str) -> str:
    """ffmpeg 的报错里挑一两句有用的（去掉「Conversion failed!」这类笼统的、去掉 [h264_nvenc @ 0x…] 前缀），最多 160 个字。
    也认 media.run 的异常（第一行是「命令失败 …」）。"""
    lines = [x.strip() for x in (text or "").strip().splitlines() if x.strip()]
    if lines and lines[0].startswith("命令失败"):
        lines = lines[1:]
    generic = re.compile(r"Conversion failed|Error while opening encoder|Error initializing output stream|Could not open encoder"
                         r"|Nothing was written|Error sending frames|Terminating thread|Task finished with error"
                         r"|Error while filtering|^\[out#|^\[vost#|^\[vf#|^frame=", re.I)
    useful = [x for x in lines if not generic.search(x)] or lines
    pick = [re.sub(r"^\[[\w:#./-]+ @ [0-9a-fA-Fx]+\]\s*", "", x) for x in useful[:2]]
    s = "；".join(dict.fromkeys(x for x in pick if x))
    return (s or "没有错误信息")[:160]


def nvidia_version(driver: str) -> str:
    """Windows 注册表里 N 卡的驱动版本（32.0.15.8180）换成 NVIDIA 官网写的版本号（581.80）：第三段 + 第四段（补到 4 位）的最后 5 位。
    认不出返回 ""。"""
    m = re.fullmatch(r"\d+\.\d+\.(\d+)\.(\d+)", (driver or "").strip())
    if not m:
        return ""
    s = (m[1] + m[2].zfill(4))[-5:]
    return f"{int(s[:3])}.{s[3:]}"


def advice(codec: str, error: str, gpus: list[dict] | None = None) -> str:
    """试编码 / 出片失败的报错 → 一句给人看的「为什么、怎么办」，认不出返回 ""（页面照旧显示 ffmpeg 的原话）。

    The minimum required Nvidia driver for nvenc is 610.00 or newer」——发布包的 ffmpeg 是按新的 NVENC 接口编的，驱动旧了就用不了。"""
    e, fam = error or "", _family(codec)
    tail = "不更新也能出片：选「自动」会用 CPU 编码（慢一点、出片时 CPU 占得多）"
    if fam == "nvenc":
        m = re.search(r"minimum required Nvidia driver for nvenc is ([\d.]+)", e, re.I)
        if m or re.search(r"nvenc API version|Driver does not support", e, re.I):
            have = next((nvidia_version(g.get("driver", "")) for g in gpus or [] if g.get("vendor") == "nvidia"
                         and nvidia_version(g.get("driver", ""))), "")
            v = m[1].strip(".") if m else ""
            v = v.rstrip("0").rstrip(".") if "." in v else v  # 610.00 → 610
            need = f"要 NVIDIA 驱动 {v} 以上" if v else "要更新的 NVIDIA 驱动"
            return (f"显卡驱动太旧：程序自带的 ffmpeg {need}{f'，这台电脑是 {have}' if have else ''}。"
                    f"到 NVIDIA 官网或者 NVIDIA App 更新显卡驱动，装好以后重启本程序、回这里点「检测」；{tail}")
        if re.search(r"No capable devices found|unsupported device|OpenEncodeSessionEx failed", e, re.I):
            return f"这块 N 卡用不了 NVENC 编码（显卡太老、没有编码单元，或者正被别的程序占满了）；{tail}"
        if re.search(r"Cannot load nvcuda|Cannot load libcuda|CUDA_ERROR_NO_DEVICE|cuInit", e, re.I):
            return f"读不到 N 卡的驱动（没装 NVIDIA 驱动，或者笔记本上独显被关掉了）；{tail}"
    if fam == "amf" and re.search(r"amfrt64|amfrt32|AMF failed to initialise|DLL .* failed to open|AMF runtime", e, re.I):
        return f"读不到 AMD 显卡的编码组件（没装 AMD 显卡驱动，或者驱动太老）：到 AMD 官网更新驱动，装好以后重启本程序、点「检测」；{tail}"
    if fam == "qsv" and re.search(r"MFX session|Error initializing an internal MFX|unsupported", e, re.I):
        return f"Intel 显卡用不了 QSV 编码（没装 Intel 显卡驱动、驱动太老，或者这块显卡不支持）；{tail}"
    return ""


# ---------- 这台电脑的显卡 ----------

def adapters() -> list[dict]:
    """这台电脑的显卡：名字、驱动版本、哪家（nvidia / amd / intel / ""）、是不是核显（igpu）。
    第一次读完记着（换显卡、装驱动后重启程序才认）。"""
    global _ADAPTERS
    with _LOCK:
        if _ADAPTERS is None:
            from . import sysinfo

            found = [{"name": g["name"], "driver": g.get("driver") or ""} for g in sysinfo._display_adapters(driver=True)]
            if not found:  # 不是 Windows（或者注册表读不到）：N 卡还能问 nvidia-smi
                found = [{"name": g["name"], "driver": ""} for g in sysinfo._nvidia()]
            _ADAPTERS = [{**g, "vendor": vendor_of(g["name"]), "igpu": integrated(g["name"])} for g in found]
        return [dict(g) for g in _ADAPTERS]


def present(cfg: dict) -> list[str]:
    """这台电脑有对应显卡（独显或核显）的硬件编码器：设置页「检测」试这几种，手动能选。"""
    have = {g["vendor"] for g in adapters()}
    return [c for c in HW if FAMILY[_family(c)] in have]


def candidates(cfg: dict) -> list[str]:
    """auto 按这个顺序试的：有独显的那几种。只有核显就用 CPU。核显手动选了照样能用。"""
    have = {g["vendor"] for g in adapters() if not g.get("igpu")}
    return [c for c in HW if FAMILY[_family(c)] in have]


# ---------- 试一下 / 记下来 ----------

def cache_path(cfg: dict) -> Path:
    return resolve_path("data/encoder.json")


def _key(cfg: dict) -> dict:
    """记下的结果对不对得上：ffmpeg 还是那个文件、显卡和驱动没换。找不到 ffmpeg 抛 FileNotFoundError。"""
    from . import media

    exe = media.ffmpeg(cfg)
    st = os.stat(exe)
    return {"v": 1, "ffmpeg": [str(exe), st.st_size, int(st.st_mtime)],
            "gpus": [[g["name"], g["driver"]] for g in adapters()]}


def _load(cfg: dict) -> dict:
    key = _key(cfg)
    try:
        d = json.loads(cache_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict) or d.get("key") != key or not isinstance(d.get("results"), dict):
        d = {"key": key, "results": {}}
    return d


def _save(cfg: dict, d: dict) -> None:
    p = cache_path(cfg)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:  # 记不下来不挡出片，下次再试一遍
        print(f"  出片编码的检测结果存不下来：{e}")


def _fresh(cfg: dict, codec: str, e: dict | None) -> bool:
    """这条结果是按现在的出片参数试的（改了 [render] cq / preset 要重新试）。"""
    return isinstance(e, dict) and e.get("args") == " ".join(video_args(cfg, codec))


def _run_probe(cmd: list[str]) -> tuple[bool, str]:
    """跑一次试编码的 ffmpeg：（成没成，失败的原因）。Windows 上不弹黑窗口。"""
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=PROBE_TIMEOUT, creationflags=flags)
    except subprocess.TimeoutExpired:
        return False, f"{PROBE_TIMEOUT} 秒还没压完"
    except OSError as e:
        return False, str(e)
    return (True, "") if p.returncode == 0 else (False, short_error(p.stderr))


def probe(cfg: dict, codec: str) -> dict:
    """用出片的参数压 1 秒 720p 的测试画面（不写文件），看这台电脑能不能用这个编码器。"""
    from . import media

    args = video_args(cfg, codec)
    cmd = [media.ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi", "-i", PROBE_INPUT, "-an",
           *args, "-f", "null", "-"]
    t0 = time.time()
    ok, err = _run_probe(cmd)
    return {"ok": ok, "sec": round(time.time() - t0, 2), "error": "" if ok else err, "args": " ".join(args), "at": round(time.time())}


def resolve(cfg: dict, log=None) -> str:
    """这次出片用哪个编码器。手动选的直接用；auto 按 candidates 的顺序挑第一个能用的（没试过的现在试，几秒钟），都不行用 CPU。"""
    want = configured(cfg)
    if want != AUTO:
        return want
    with _LOCK:
        try:
            st = _load(cfg)
        except OSError:  # 找不到 ffmpeg：出片那一步自己会报错
            return CPU
        changed, pick = False, CPU
        for codec in candidates(cfg):
            e = st["results"].get(codec)
            if not _fresh(cfg, codec, e):
                if log:
                    log(f"  第一次用：试一下 {enc_text(codec)}能不能用（压 1 秒测试画面）")
                e = st["results"][codec] = probe(cfg, codec)
                changed = True
                if log:
                    tip = "" if e["ok"] else advice(codec, e["error"], adapters())
                    log(f"  {enc_text(codec)}" + ("能用" if e["ok"] else f"用不了：{tip}（ffmpeg：{e['error']}）" if tip
                                                   else f"用不了：{e['error']}"))
            if e.get("ok"):
                pick = codec
                break
        if changed:
            _save(cfg, st)
        return pick


def peek(cfg: dict) -> str | None:
    """不试显卡，只看记下的结果：现在出片会用哪个。auto 还有没试过的 = None（第一次出片时才知道）。"""
    want = configured(cfg)
    if want != AUTO:
        return want
    with _LOCK:
        try:
            st = _load(cfg)
        except OSError:
            return None
        for codec in candidates(cfg):
            e = st["results"].get(codec)
            if not _fresh(cfg, codec, e):
                return None
            if e.get("ok"):
                return codec
        return CPU


def report(cfg: dict, codec: str, ok: bool, error: str = "") -> None:
    """出片时这个编码器成没成：连着失败 FAIL_LIMIT 次记成不能用（auto 改挑下一个）；之后又成了就恢复。"""
    if not is_hw(codec):
        return
    with _LOCK:
        try:
            st = _load(cfg)
        except OSError:
            return
        e = st["results"].get(codec)
        if not _fresh(cfg, codec, e):
            if ok:
                return
            e = st["results"][codec] = {"ok": True, "sec": None, "error": "", "args": " ".join(video_args(cfg, codec)),
                                        "at": round(time.time())}  # 手动选的、没检测过的
        if ok:
            if e.get("ok") and not e.get("fails"):
                return
            e.update(ok=True, error="", fails=0)
        else:
            e["fails"] = int(e.get("fails") or 0) + 1
            e["last_error"], e["last_at"] = error[:200], round(time.time())
            if e["fails"] >= FAIL_LIMIT:
                e.update(ok=False, error=f"出片时连着 {e['fails']} 次失败：{error}"[:240])
        _save(cfg, st)


def retest(cfg: dict, codecs: list[str] | None = None) -> dict:
    """设置页「检测」：重新试（默认 = 这台电脑有显卡的那几种，核显也试，好让人决定要不要手动选它；再加上手动选了的那个），
    记下来，返回 status。"""
    want = configured(cfg)
    have = present(cfg)
    todo = list(codecs) if codecs else have + ([want] if is_hw(want) and want not in have else [])
    with _LOCK:
        st = _load(cfg)
        for codec in todo:
            if not is_hw(codec):
                continue
            st["results"][codec] = probe(cfg, codec)
        _save(cfg, st)
    return status(cfg)


def status(cfg: dict) -> dict:
    """设置页第 6 步、模块状态要的（不试显卡）：现在选的、每个选项这台电脑有没有对应的显卡、上次试的结果、auto 现在会用哪个。"""
    want = configured(cfg)
    ads = adapters()
    try:
        res = _load(cfg)["results"]
    except OSError:
        res = {}
    items = []
    for c in CHOICES:
        it: dict = {"value": c, "label": label(c)}
        if c in HW:
            v = FAMILY[_family(c)]
            mine = [g for g in ads if g["vendor"] == v]
            it["vendor"] = VENDOR_NAMES[v]
            it["gpus"] = [g["name"] for g in mine]
            it["igpu"] = bool(mine) and all(g.get("igpu") for g in mine)  # 只有核显：auto 不用它（手动能选）
            e = res.get(c)
            it["test"] = ({k: e[k] for k in ("ok", "sec", "error", "at", "fails", "last_error", "last_at") if k in e}
                          if _fresh(cfg, c, e) else None)
            if it["test"]:  # tip：报错认得出的话，为什么用不了、怎么办（驱动太旧……），页面先显示它
                tip = advice(c, it["test"].get("error") or it["test"].get("last_error") or "", ads)
                if tip:
                    it["test"]["tip"] = tip
        items.append(it)
    auto_cfg = {**cfg, "render": {**cfg["render"], "video_codec": AUTO}}
    auto = peek(auto_cfg)
    return {"value": want, "known": want in CHOICES, "label": label(want), "items": items,
            "adapters": [{"name": g["name"], "vendor": g["vendor"], "igpu": bool(g.get("igpu"))} for g in ads],
            "auto": auto, "auto_label": label(auto) if auto else "", "effective": peek(cfg),
            "candidates": candidates(cfg), "present": present(cfg)}
