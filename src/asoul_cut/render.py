"""二刀渲染：按确认后的起止精确剪切（重编码），多段用转场接起来，烧录字幕；以及给人工确认用的低清预览。

同一条候选可以出几种成片（VERSIONS：压不压字幕 × 叠不叠弹幕，字幕版 / 无字幕版 / 弹幕版 / 弹幕无字幕版），每出一次片记一条「出片记录」（候选的 outputs），
旧的成片不覆盖。
SC 卡片（sc.py）：回应SC 候选默认在开始念它那条 SC 的时候贴一张卡片（别的 SC、这段时间发出的 SC 在审核页面勾了才贴，sc.cards），
压在字幕下面一层；四种版本都贴，出片时「SC」开关关了（sc_on = False）就一张都不贴；
加了弹幕时卡片排在弹幕区下面的侧栏（danmaku_render.panel），不加时在画面上方。
弹幕气泡（dmread.py）：念到的观众弹幕默认不贴，审核页面勾了才贴，画法、贴多久和 SC 卡片一样；弹幕版（整片画滚动弹幕，danmaku_render.py）不贴气泡。
编码器（预览、出片都一样）按这台电脑的设置挑：CPU / N 卡 / A 卡 / Intel，auto 自动挑，显卡失败换 CPU 重出（encoder.py、_encode）。
片尾（outro.py）：选了的话字幕、弹幕、卡片都压好以后在最后接上自己的一段视频（防撞片尾），四种版本都接，成片效果预览不接。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import time
from pathlib import Path

from . import cut, danmaku_render, dmread, encoder, media, notes, outro, sc, store
from .config import resolve_path
from .session import Recording, load_json, save_json
from .transcript import OTHER, display_text, hold, hold_args, other_style, sub_lift, sub_outline, sub_size, write_ass, write_srt

# 成片的几种版本：键是版本名，
# file 是 clips/<id>/ 下的文件名（不带 .mp4），subs = 压不压字幕，danmaku = 再叠一层弹幕和侧边 SC（danmaku_render.py）。
# 压不压字幕、叠不叠弹幕是两个互不相干的开关，
# 四种组合各是一版（version_of 从两个开关挑），审核页面上就是「字幕」「弹幕」两个开关。
# 字幕版沿用原来的 clip.mp4，老的出片不用重出。
# 和审核页面的 VER_NOTE 说明文字一起加。
# SC 卡片不分版本：每次出片单独选贴不贴（render_output 的 sc_on），贴哪几张看候选（sc.cards）。
VERSIONS: dict[str, dict] = {
    "sub": {"label": "字幕版", "file": "clip", "subs": True},
    "nosub": {"label": "无字幕版", "file": "clip_nosub", "subs": False},
    "danmaku": {"label": "弹幕版", "file": "clip_danmaku", "subs": True, "danmaku": True},
    "danmaku_nosub": {"label": "弹幕无字幕版", "file": "clip_danmaku_nosub", "subs": False, "danmaku": True},
}
DEFAULT_VERSION = "sub"


def version_of(subs: bool = True, danmaku: bool = False) -> str:
    """按「压不压字幕」「叠不叠弹幕」两个开关挑版本名。"""
    return next(k for k, v in VERSIONS.items() if v["subs"] == bool(subs) and bool(v.get("danmaku")) == bool(danmaku))


# 出片那一行的三个开关：全局默认在 [render.finish]（设置页「出片默认」），
# 每条候选可以单独选（finish_opts = {subs?, danmaku?, sc?}，没写的那项 = 跟全局），单独选的不改全局、全局改了跟全局的都跟着变
FINISH_KEYS = ("subs", "danmaku", "sc")


def finish_defaults(cfg: dict) -> dict:
    """[render.finish] 三个开关的全局默认：压字幕、不加弹幕、不贴 SC（写错了的项按这个）。"""
    g = cfg["render"].get("finish") or {}
    dflt = {"subs": True, "danmaku": False, "sc": False}
    return {k: g[k] if isinstance(g.get(k), bool) else dflt[k] for k in FINISH_KEYS}


def finish_choice(cfg: dict, c: dict) -> dict:
    """这条出片用哪几个开关：这条单独选过的（finish_opts）> 全局（finish_defaults）。"""
    own = c.get("finish_opts") or {}
    return {k: own[k] if isinstance(own.get(k), bool) else v for k, v in finish_defaults(cfg).items()}


def clean_finish_opts(opts: dict) -> dict:
    """接口给的 finish_opts：只认三个开关，true / false = 这条单独选，null = 回到跟全局（去掉这一项）。"""
    out = {}
    for k, v in (opts or {}).items():
        if k not in FINISH_KEYS:
            raise ValueError(f"不认识的出片开关 {k}：只有 {'、'.join(FINISH_KEYS)}")
        if v is not None and not isinstance(v, bool):
            raise ValueError(f"出片开关 {k} 只能是 true / false / null")
        out[k] = v
    return out


def check_version(version: str | None) -> str:
    """版本名（None / "" = 字幕版）；不认识的报 ValueError。"""
    v = version or DEFAULT_VERSION
    if v not in VERSIONS:
        names = "、".join(f"{k}（{x['label']}）" for k, x in VERSIONS.items())
        raise ValueError(f"不认识的成片版本 {v}：可选 {names}")
    return v


def label(version: str | None) -> str:
    v = version or DEFAULT_VERSION
    return VERSIONS[v]["label"] if v in VERSIONS else v


def version_file(rec: Recording, cid: str, version: str | None = None) -> Path:
    """这一版第一次出片用的老文件名 clips/<id>/<file>.mp4（不管有没有出过）。之后再出的同一版是 <file>_<n>.mp4，
    要找真正出过的文件用 latest_output / find_output。"""
    return rec.p("clips", cid, VERSIONS[check_version(version)]["file"] + ".mp4")


# ---------- 出片记录 ----------
#
# 候选的 outputs：每出一次片一条 {id, n, version, file, at, params, subs?, cards?, danmaku?}，按出片顺序，旧的成片不覆盖。
#   - n 是这条候选第几次出片（out_seq 记到第几了，只增不减，删掉的号不再用），id = "o<n>"；
#   - 文件：这一版第一次出（老名字没被占）用 VERSIONS 里的老名字（clip.mp4 / clip_nosub.mp4 / clip_danmaku.mp4 / clip_danmaku_nosub.mp4），
#     之后是 <老名字>_<n>.mp4；字幕 .ass / .srt、弹幕层 _dm.ass、卡片 _sc<k>.png都用同一个文件名开头；
#   - params：出片时的设置（字幕样式、贴不贴 SC 卡片、弹幕版的弹幕区大小 / 开关……），subs / cards 是字幕和 SC 卡片的指纹
#     （和现在算的不一样 = 出完又改过字 / 改过 SC 卡片）。
# 老候选没有 outputs：clips/<id>/ 下已有的老文件每个算一条（legacy，id 就是版本名 sub / nosub / danmaku），下次出片或删记录时写进去。
# renders[版本] 仍记这一版最近的那条（老代码和 versions() 用）。


def _legacy(rec: Recording, c: dict) -> list[dict]:
    """老的出片（有 outputs 之前出的）：clips/<id>/ 下老文件名的成片每个算一条，按出片时间排。"""
    done = c.get("renders") or {}
    out = []
    for k, v in VERSIONS.items():
        f = rec.work / "clips" / c["id"] / f"{v['file']}.mp4"
        if not f.exists():
            continue
        info = done.get(k) or {}
        row = {"id": k, "version": k, "file": f"clips/{c['id']}/{v['file']}.mp4",
               "at": info.get("at") or round(f.stat().st_mtime, 3), "legacy": True, "tracked": bool(info)}
        row.update({x: info[x] for x in ("subs", "cards", "danmaku") if x in info})
        out.append(row)
    out.sort(key=lambda r: r["at"])
    for i, r in enumerate(out, 1):
        r["n"] = i
    return out


def outputs(rec: Recording, c: dict) -> list[dict]:
    """这条候选的出片记录（按出片顺序；老候选按已有的老文件补）。"""
    if isinstance(c.get("outputs"), list):
        return [dict(x) for x in c["outputs"]]
    return _legacy(rec, c)


def output_path(rec: Recording, o: dict) -> Path:
    return rec.work / o["file"]


def find_output(rec: Recording, c: dict, oid: str | None) -> dict | None:
    return next((o for o in outputs(rec, c) if o["id"] == oid), None) if oid else None


def latest_output(rec: Recording, c: dict, version: str | None = None) -> dict | None:
    """最近出的、文件还在的那条（version 指定就只看这一版）。"""
    have = [o for o in outputs(rec, c) if (version is None or o["version"] == version) and output_path(rec, o).exists()]
    return max(have, key=lambda o: (o.get("at") or 0, o.get("n") or 0)) if have else None


def side_files(d: Path, stem: str) -> list[Path]:
    """一条出片记录的全部文件：成片、字幕 .ass / .srt、弹幕层、SC 卡片 / 弹幕气泡 PNG（文件名都以它开头）。"""
    pat = re.compile(rf"^{re.escape(stem)}(\.mp4|\.ass|\.srt|_dm\.ass|_ch\.ass|_scp?\d+\.png|_dmc\d+\.png)$")
    return [f for f in d.iterdir() if pat.match(f.name)] if d.is_dir() else []


def render_params(rec: Recording, c: dict, version: str, sc_on: bool = True) -> dict:
    """这一版出片会用的设置（记进出片记录；没 --force 时设置一样、文件还在就不重出）。
    sc_on = False：这次出片不贴 SC 卡片（sc_card 记 False，和「没有要贴的」一样：出来的片子本来就一样）。"""
    from . import danmaku_render

    v = VERSIONS[version]
    p: dict = {}
    if v["subs"]:
        p["sub_style"] = sub_style(rec, c)
        if sub_lift(rec.cfg, c):  # 字幕往上抬（贴底的不记，老记录的设置不变）
            p["sub_lift"] = sub_lift(rec.cfg, c)
    p["sc_card"] = sc_on and sc.card_on(rec.cfg, c)
    if p["sc_card"] and c.get("sc_pick"):  # 「成片里的 SC」里单独勾过哪几张
        p["sc_pick"] = dict(sorted(c["sc_pick"].items()))
    if p["sc_card"] and c.get("sc_sent") is True:  # 「这段时间发出的」全贴（没开的不记，老记录的设置不变）
        p["sc_sent"] = True
    if not v.get("danmaku") and dmread.card_on(rec.cfg, c):  # 弹幕气泡（默认不贴，开了才记，老记录的设置不变；弹幕版不贴）
        p["dm_card"] = True
        bubble = sc.mosaic_params(c, dmread.MOSAIC)
        if bubble:
            p["dm_mosaic"] = bubble
    if v.get("danmaku"):
        p["danmaku"] = danmaku_render.record_opts(danmaku_render.opts_of(rec.cfg, c, rec))
    mosaic = sc.mosaic_params(c)  # SC 头像和名字打码（没打码的不记，老记录的设置不变）
    if mosaic and sc_on:
        p["sc_mosaic"] = mosaic
    ot = outro.params_for(rec.cfg, c)  # 片尾（不接的不记，老记录的设置不变；换了片尾文件也算设置变了）
    if ot:
        p["outro"] = ot
    return p


def _next_name(rec: Recording, c: dict, version: str, outs: list[dict]) -> tuple[int, str]:
    """新出片记录的序号和文件名（不带 .mp4）：这一版的老名字没被占就用老名字，否则 <老名字>_<n>。"""
    d = rec.work / "clips" / c["id"]
    n = max([int(c.get("out_seq") or 0)] + [int(o.get("n") or 0) for o in outs]) + 1
    base = VERSIONS[version]["file"]
    used = {Path(o["file"]).stem for o in outs}
    if base not in used and not side_files(d, base):
        return n, base
    while side_files(d, f"{base}_{n}"):  # 万一有删记录时没删掉的文件
        n += 1
    return n, f"{base}_{n}"


def subs_digest(rec: Recording, c: dict) -> str:
    """成片字幕的指纹（各段起止 + 叠加人工改字后的句子），出字幕版时记下，之后对比就知道「出完又改过字」。
    只看转写和人工改的字，不认歌、不联网。"""
    pieces, _, T = cut.layout(rec, c)
    segs = cut.segments(pieces, rec.cfg["asr"].get("context", ""))
    # 人工标成「其他」的句子没有 member、只有 member_src，也算进去（标了以后字幕样式变了）
    key = [[[p.rec.id, p.s, p.e] for p in pieces], T,
           [[s["s"], s["e"], s["t"], s.get("member") or (OTHER if s.get("member_src") else "")] for s in segs]]
    if c.get("notes"):  # 说明文字也算（没有的不加，免得以前出的片都变成「出完又改过」）
        key.append([[x["s"], x["e"], x["text"], x["pos"]] for x in notes.events(c, pieces)])
    if sub_lift(rec.cfg, c):  # 字幕往上抬也算（贴底的不加，免得以前出的片都变成「出完又改过」）
        key.append(["lift", sub_lift(rec.cfg, c)])
    return hashlib.sha1(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:12]


class _Now:
    """现在的字幕 / SC 卡片指纹，用到才算、算一次（判断各条出片记录「出完又改过」）。"""

    def __init__(self, rec: Recording, c: dict):
        self.rec, self.c, self._subs, self._cards = rec, c, None, {}

    def subs(self) -> str | None:
        if self._subs is None:
            try:
                self._subs = subs_digest(self.rec, self.c)
            except Exception:  # noqa: BLE001 — 只是提示，算不出来就不提示
                self._subs = ""
        return self._subs or None

    def cards(self, sc_on: bool = True, bubbles: bool = True) -> str:
        if (sc_on, bubbles) not in self._cards:
            self._cards[sc_on, bubbles] = cards_digest(self.rec, self.c, sc_on, bubbles)
        return self._cards[sc_on, bubbles]


def cards_digest(rec: Recording, c: dict, sc_on: bool = True, bubbles: bool = True) -> str:
    """成片里贴的卡片的指纹：SC 卡片（sc.cards_digest；这次出片不贴 SC = 空），贴了弹幕气泡再接上它的
    （没贴气泡时和原来一样，老记录不算改过；弹幕版不贴气泡，bubbles = False）。"""
    s = sc.cards_digest(rec, c) if sc_on else ""
    d = dmread.cards_digest(rec, c) if bubbles else ""
    return f"{s}+{d}" if d else s


def _row(rec: Recording, o: dict, now: _Now) -> dict:
    """一条出片记录给页面看的样子：文件在不在、出完又改过字 / SC 卡片没有、有没有给 CC 字幕用的 srt。"""
    v = VERSIONS.get(o["version"], {"label": o["version"], "subs": True})
    f = output_path(rec, o)
    row = {**o, "label": v["label"], "subs_on": v["subs"], "exists": f.exists()}
    if row["exists"] and v["subs"] and o.get("subs") and now.subs():
        row["stale"] = now.subs() != o["subs"]
    # SC 卡片开关改过（或剪辑改了、卡片时间变了）：老的出片没记 cards = 当时没有卡片。
    # 这次出片关了 SC 的（sc_off）只比弹幕气泡
    if row["exists"] and ("params" in o or o.get("tracked")) and not (v.get("danmaku") and "cards" not in o):
        row["cards_stale"] = now.cards(not o.get("sc_off"), not v.get("danmaku")) != o.get("cards", "")
    srt = f.with_suffix(".srt")
    if v["subs"] and srt.exists():
        row["srt"] = f"{Path(o['file']).parent.as_posix()}/{srt.name}"
    return row


def output_rows(rec: Recording, c: dict) -> list[dict]:
    """审核页面「出片记录」：每条出片记录加上 label、exists、stale、cards_stale、srt，按出片顺序。"""
    now = _Now(rec, c)
    return [_row(rec, o, now) for o in outputs(rec, c)]


def versions(rec: Recording, c: dict) -> list[dict]:
    """这条候选每种成片的情况：每一版最近出的那条出片记录、出了几次、
    什么时候出的、出完之后字幕 / SC 卡片又改过没有（stale / cards_stale）。"""
    now = _Now(rec, c)
    outs = outputs(rec, c)
    res = []
    for k, v in VERSIONS.items():
        mine = [o for o in outs if o["version"] == k and output_path(rec, o).exists()]
        o = max(mine, key=lambda x: (x.get("at") or 0, x.get("n") or 0)) if mine else None
        row = {"key": k, "label": v["label"], "subs": v["subs"], "count": len(mine), "exists": bool(o),
               "file": o["file"] if o else f"clips/{c['id']}/{v['file']}.mp4", "at": o.get("at") if o else None,
               "output": o["id"] if o else None}
        if o:
            r = _row(rec, o, now)
            row.update({x: r[x] for x in ("stale", "cards_stale", "danmaku", "params", "n", "srt") if x in r})
        res.append(row)
    return res


def latest_version(rec: Recording, c: dict) -> str | None:
    """最近出的那一版（没出过 = None）。"""
    o = latest_output(rec, c)
    return o["version"] if o else None


def resolve_output(rec: Recording, c: dict, output: str | None = None, version: str | None = None) -> dict | None:
    """要用哪条出片记录：指定了记录（id）就是它；否则指定版本的最近那条；都没指定 = 最近出的那条。找不到 / 文件没了 = None。"""
    if output:
        o = find_output(rec, c, output)
        return o if o and output_path(rec, o).exists() else None
    return latest_output(rec, c, check_version(version) if version else None)


def params_text(o: dict) -> str:
    """出片记录的设置，写成一句给人看的（审核页面、命令行）。"""
    p = o.get("params") or {}
    bits = []
    d = p.get("danmaku")
    if d:
        bits.append(f"弹幕区 {round(d.get('area', 0) * 100)}%" if d.get("dm", True) else "不画滚动弹幕")
        if d.get("dm", True) and d.get("max_onscreen"):
            bits.append(f"同屏最多 {d['max_onscreen']} 条")
        if d.get("dm", True) and d.get("opacity") is not None:
            bits.append(f"不透明度 {round(d['opacity'] * 100)}%")
        if d.get("font_scale") not in (None, 1, 1.0):
            bits.append(f"字号 ×{d['font_scale']:g}")
        if d.get("dm", True) and d.get("line_height") not in (None, 1.1):
            bits.append(f"行距 ×{d['line_height']:g}")
        if d.get("dm", True) and d.get("offset"):  # 老记录没有 = 没偏移
            bits.append(f"弹幕{'推后' if d['offset'] > 0 else '提前'} {abs(d['offset']):g} 秒")
        if d.get("dm", True) and d.get("scroll_sec") is not None:  # 老记录没有 = 8 秒
            bits.append(f"一条走 {d['scroll_sec']:g} 秒")
        if "sc" in d:
            bits.append("SC 侧栏" if d["sc"] else "不画 SC 侧栏")
    if o.get("sc_off"):
        bits.append("不贴 SC")
    elif p.get("sc_card"):
        bits.append("贴 SC 卡片")
    if p.get("sc_mosaic"):
        bits.append("SC 头像名字打码")
    if p.get("dm_mosaic"):
        bits.append("弹幕气泡名字打码")
    if p.get("sub_style"):
        bits.append(f"字幕样式 {p['sub_style']}")
    if p.get("sub_lift"):
        bits.append(f"字幕抬高 {p['sub_lift']}%")
    if (p.get("outro") or {}).get("name"):
        bits.append(f"片尾 {p['outro']['name']}")
    loud = o.get("loudness") or {}  # 统一音量（不算设置：开关改了不用重出；老记录没有）
    if loud.get("gain") is not None:
        bits.append(f"音量 {loud['from']:g} → {loud['to']:g} LUFS" if abs(loud["gain"]) >= 0.5 else "音量本来就合适")
    enc = o.get("encoder") or {}  # 用什么编码出的（不算设置：换了编码器不用重出）；老记录没有
    if enc.get("codec"):
        bits.append(encoder.enc_text(enc["codec"]) + ("（显卡编码失败，改用了 CPU）" if enc.get("fallback") else ""))
    return " · ".join(bits)


# 预览用显卡解码（[render] preview_hwaccel）：ffmpeg -hwaccel 的值和设置页上的说法；"" = 不用（CPU 解码）
HWACCELS = {"": "不用（CPU 解码）", "auto": "自动（ffmpeg 挑这台电脑能用的）", "cuda": "N 卡（cuda）",
            "d3d11va": "Windows 通用（d3d11va，N 卡 / A 卡 / Intel 都行）", "qsv": "Intel（qsv）"}


def preview_opts(cfg: dict) -> dict:
    """低清预览的 ffmpeg 设置：{"fps": 帧率上限（0 = 不限）, "threads": 线程数（0 = 不限）, "low": 低优先级, "hwaccel": 显卡解码}。
    配置里写错的按默认来（帧率 30、4 线程、低优先级、不用显卡解码）。"""
    r = cfg["render"]

    def num(key, default, hi):
        try:
            v = int(r.get(key, default))
        except (TypeError, ValueError):
            return default
        return v if 0 <= v <= hi else default

    hw = str(r.get("preview_hwaccel") or "").strip()
    return {"fps": num("preview_fps", 30, 240), "threads": num("preview_threads", 4, 64),
            "low": bool(r.get("preview_low_priority", True)), "hwaccel": hw if hw in HWACCELS else ""}


def _decode_args(cmd: list[str], srcs, threads: int, hwaccel: str) -> list[str]:
    """在读录播的每个 -i 前面加解码参数（-threads、-hwaccel）；卡片 PNG 之类别的输入不动。"""
    want = {str(s) for s in srcs}
    pre = [*(["-threads", str(threads)] if threads else []), *(["-hwaccel", hwaccel] if hwaccel else [])]
    if not pre or not want:
        return cmd
    out = []
    for i, x in enumerate(cmd):
        if x == "-i" and i + 1 < len(cmd) and str(cmd[i + 1]) in want:
            out += pre
        out.append(x)
    return out


STALL_LOG_SEC = 120.0  # 压片这么久没往前走：日志里记一句「可能卡住了」（每次压片只记一次；任务那一行 runtime.STALL_SEC 就标出来）


def _clock(sec: float) -> str:
    """进度里的时间：1:44、1:02:03。"""
    sec = max(0, int(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _encode(cfg: dict, build, preview: bool = False, cwd: str | Path | None = None, log=print, srcs=(),
            total: float | None = None) -> dict:
    """用这台电脑选的编码器（encoder.resolve：CPU / N 卡 / A 卡 / Intel，auto 自动挑）跑 build(视频参数) 拼出的 ffmpeg 命令。
    显卡编码失败就换 CPU 把同一条命令再跑一次（日志里说一声，encoder.report 记下来）。返回实际用的
    {"codec": …, "fallback": 显卡失败的原因（换了 CPU 才有）}；正式出片（不是预览）还记进当前任务，费用统计里「编码」写实际用的。
    预览（preview）按 preview_opts 限线程数、低优先级跑，读 srcs（录播文件）时可以用显卡解码，显卡解码出错就这一条改回 CPU 解码。
    total：成片多少秒。边压边报进度（runtime.progress「压片 45%」，在任务里才显示）；正式出片日志里记开始、用了多久，
    STALL_LOG_SEC 没往前走记一句「可能卡住了」。"""
    from . import runtime, usage

    po = preview_opts(cfg) if preview else {"threads": 0, "low": False, "hwaccel": ""}

    def ticker(label: str, enc: str):
        st = {"last": -1.0, "t": time.time(), "warned": False}

        def tick(done, speed):
            now = time.time()
            moved = done is not None and done > st["last"] + 0.01
            if moved:
                st["last"], st["t"] = done, now
            frac = min(done / total, 1.0) if total and done is not None else (0.0 if total else None)
            note = "，".join(x for x in (f"{_clock(done or 0)} / {_clock(total)}" if total else "", enc,
                                          f"{speed:.1f} 倍速" if speed and moved else "") if x)
            runtime.progress(label, frac, note, moved=moved)
            if not preview and not st["warned"] and now - st["t"] >= STALL_LOG_SEC:
                st["warned"] = True
                at = f"停在 {_clock(st['last'])}" + (f" / {_clock(total)}" if total else "") if st["last"] >= 0 else "还没压出第一秒"
                log(f"  注意：{label} {runtime.fmt_dur(now - st['t'])}没有进展（{at}），可能卡住了")
        return tick

    def go(c: str, label: str) -> None:
        video = encoder.video_args(cfg, c, preview) + (["-threads", str(po["threads"])] if po["threads"] else [])
        cmd = build(video)
        runtime.progress(label, 0.0 if total else None, encoder.enc_text(c))
        with media.watching(total, ticker(label, encoder.enc_text(c))):
            if not po["hwaccel"]:
                media.run(_decode_args(cmd, srcs, po["threads"], ""), cwd=cwd, low=po["low"])
                return
            try:
                media.run(_decode_args(cmd, srcs, po["threads"], po["hwaccel"]), cwd=cwd, low=po["low"])
            except RuntimeError as e:
                log(f"  显卡解码（{po['hwaccel']}）失败（{encoder.short_error(str(e))}），这条改用 CPU 解码")
                media.run(_decode_args(cmd, srcs, po["threads"], ""), cwd=cwd, low=po["low"])

    codec = encoder.resolve(cfg, log)
    t0 = time.time()
    if not preview:
        log(f"  压片（{encoder.enc_text(codec)}" + (f"，成片 {_clock(total)}）" if total else "）"))
    try:
        go(codec, "压片")
    except RuntimeError as e:
        if not encoder.is_hw(codec):
            raise
        why = encoder.short_error(str(e))
        encoder.report(cfg, codec, False, why)
        tip = encoder.advice(codec, why, encoder.adapters())
        log(f"  {encoder.enc_text(codec)}失败（{tip or why}），这次改用 CPU 编码重出")
        go(encoder.CPU, "换 CPU 重新压片")
        used = {"codec": encoder.CPU, "fallback": f"{encoder.enc_text(codec)}失败：{why}"}
    else:
        encoder.report(cfg, codec, True)
        used = {"codec": codec}
    if not preview:
        took = time.time() - t0
        log(f"  压片用了 {runtime.fmt_dur(took)}" + (f"（{total / took:.1f} 倍速）" if total and took >= 1 else ""))
        usage.note(codec=used["codec"], **({"codec_fallback": used["fallback"]} if "fallback" in used else {}))
    return used


def measure_loudness(cfg: dict, pieces: list, kind: str, T: float) -> dict | None:
    """统一音量的第一遍：只解码成片的音频（各段按出片时一样拼好、淡入淡出），用 ffmpeg loudnorm 量整段的响度。
    返回 {"i": 整体响度 LUFS, "tp": 真峰值 dBTP, "lra": 响度范围 LU}；没声音、没音轨、ffmpeg 出错返回 None（照原样出片）。
    边量边报进度（runtime.progress「量响度 60%」），最多 900 秒。"""
    from . import runtime

    if not any(p.rec.meta.get("acodec") for p in pieces):
        return None
    chains = cut.audio_chains(pieces, kind, T, post="loudnorm=print_format=json")
    cmd = [media.ffmpeg(cfg), "-hide_banner", "-nostats", *cut.inputs(pieces), "-filter_complex", ";".join(chains),
           "-map", "[a]", "-f", "null", "-"]
    total = cut.total(pieces)
    runtime.progress("量响度", 0.0)

    def tick(done, speed):
        runtime.progress("量响度", min((done or 0) / total, 1.0) if total else None, moved=done is not None)

    try:
        code, err = media.run_watch(cmd, tick, timeout=900)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err or "")
    if code != 0 or not m:
        return None
    try:
        d = json.loads(m.group(0))
        got = {"i": float(d["input_i"]), "tp": float(d["input_tp"]), "lra": float(d["input_lra"])}
    except (KeyError, ValueError):
        return None
    if not all(math.isfinite(v) for v in got.values()) or got["i"] < -60:  # 几乎没声音：不调
        return None
    return got


LIMIT_DB = 6.0  # 统一音量时尖峰最多被限幅器压多少 dB（再多就少调一点，免得唱歌、大笑压得发闷）


def loudness_gain(r: dict, m: dict) -> float:
    """统一音量要调多少 dB：调到 r["loudness"]；最多调大 r["max_boost"]（太小声的录播不硬拉，底噪也会跟着变大）；
    调大以后超过 r["true_peak"] 的尖峰交给限幅器（limiter_for），但最多压 LIMIT_DB，再多就少调一点。"""
    gain = min(float(r["loudness"]) - m["i"], float(r["max_boost"]))
    return round(min(gain, float(r["true_peak"]) - m["tp"] + LIMIT_DB), 1)


def limiter_for(r: dict, m: dict, gain: float) -> str:
    """调完音量后峰值会超过 r["true_peak"] 才加限幅器（alimiter：5 毫秒起压、50 毫秒释放，不自动拉响度，补偿延迟），不超过返回空。
    alimiter 按采样点算，样点之间的峰和 AAC 编码还会再冒出一点（真实片段量过冒到 -0.2 dBTP），所以压线再低 0.5 dB。"""
    if m["tp"] + gain <= float(r["true_peak"]):
        return ""
    limit = round(10 ** ((float(r["true_peak"]) - 0.5) / 20), 4)
    return f"alimiter=limit={limit}:attack=5:release=50:level=0:latency=1"


def audio_post(cfg: dict, pieces: list, kind: str, T: float, log=print) -> tuple[str, dict | None]:
    """出片的统一音量（[render] loudnorm 开着时）：先量这段的响度（measure_loudness），再整体调大 / 调小（volume），
    调大后超过峰值上限的少数尖峰用限幅器压一下（limiter_for）。返回（接在拼好的音频后面的滤镜，记进出片记录的
    {"from", "to", "gain", "limited"}）；关着、量不出返回 ("", None)，差不到 0.5 dB 不调。"""
    r = cfg["render"]
    if not r.get("loudnorm"):
        return "", None
    m = measure_loudness(cfg, pieces, kind, T)  # 任务那一行显示「量响度 60%」
    if not m:
        return "", None
    gain = loudness_gain(r, m)
    if abs(gain) < 0.5:
        return "", {"from": round(m["i"], 1), "to": round(m["i"], 1), "gain": 0.0}
    lim = limiter_for(r, m, gain)
    info = {"from": round(m["i"], 1), "to": round(m["i"] + gain, 1), "gain": gain, **({"limited": True} if lim else {})}
    log(f"  统一音量：{m['i']:.1f} → {m['i'] + gain:.1f} LUFS（{gain:+.1f} dB{'，尖峰限幅' if lim else ''}）")
    return ",".join(x for x in (f"volume={gain:+.1f}dB", lim) if x), info


CHAPTER_SEC = 3.5  # 合集每章开头的章节标题贴几秒


def chapter_ass(c: dict, pieces: list, T: float, path: Path, size: tuple[int, int], font: str) -> str | None:
    """合集的章节标题（候选的 chapters：第几段、段内第几秒开始是哪一章、标题）：每章开头在左上角贴 CHAPTER_SEC 秒，半透明底，淡入淡出。
    写成 ASS（压在字幕下面一层），返回文件名；不是合集返回 None。"""
    chs = [ch for ch in c.get("chapters") or [] if 0 <= int(ch.get("part", -1)) < len(pieces) and ch.get("title")]
    if not chs:
        return None
    w, h = size
    fs = max(18, round(min(w, h) * 0.045))
    m = round(min(w, h) * 0.04)

    def ts(t: float) -> str:
        cs = int(round(max(t, 0) * 100))
        return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"

    esc = lambda s: s.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", " ")  # noqa: E731
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", "WrapStyle: 2", "",
             "[V4+ Styles]",
             "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
             "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
             f"Style: Chapter,{font},{fs},&H00FFFFFF,&H000000FF,&H70000000,&H70000000,1,0,0,0,100,100,0,0,3,{max(4, fs // 4)},0,7,{m},{m},{m},1",
             "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    for k, ch in enumerate(chs, 1):
        p, at = pieces[int(ch["part"])], float(ch.get("at") or 0.0)
        t_in = 2 * (p.lo - p.out)  # 这一段和前一段重叠多久（转场；第一段、无缝接上的是 0）
        a = p.out + at + (t_in / 2 if at < t_in else 0.0) + 0.2  # 段开头的章节等转场过一半再出
        lines.append(f"Dialogue: 0,{ts(a)},{ts(a + CHAPTER_SEC)},Chapter,,0,0,0,,{{\\fad(250,350)}}{k} / {len(chs)}　{esc(ch['title'])}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return path.name


def _scaled_size(w: int, h: int, short_side: int) -> tuple[int, int]:
    """短边不超过 short_side，保持比例，宽高取偶数。"""
    s = min(w, h)
    if s <= short_side:
        return w, h
    k = short_side / s
    return int(w * k) // 2 * 2, int(h * k) // 2 * 2


def out_size(rec: Recording) -> tuple[int, int]:
    """成片的尺寸（短边不超过 [render] max_height）：审核页面播放器上叠的弹幕按它排（和出片一样）。"""
    return _scaled_size(rec.meta["width"], rec.meta["height"], rec.cfg["render"]["max_height"])


def default_sub_style(rec: Recording) -> str:
    """按主播名匹配成员样式（录播姬元数据里的主播名如「嘉然今天吃什么」）；团播或对不上的用「通用」。"""
    info = rec.meta.get("record_info", {})
    if "团播" in info.get("title", ""):
        return "通用"
    name = info.get("name", "")
    return next((k for k in rec.cfg["subtitle"]["colors"] if k != "通用" and k in name), "通用")


def sub_style(rec: Recording, c: dict) -> str:
    """候选的字幕样式：审核界面里选过的优先，否则用默认。"""
    s = c.get("sub_style")
    return s if s in rec.cfg["subtitle"]["colors"] else default_sub_style(rec)


def preview_ok(rec: Recording, c: dict) -> bool:
    """这个候选现有的预览还能用：文件在，而且盖住了现在的起止（改过起止、超出原来那段就要重截）。"""
    old = c.get("preview") or {}
    covered = old.get("offset", 1e18) <= c["start"] and old.get("offset", 0) + old.get("duration", 0) >= c["end"]
    return covered and (rec.work / old.get("file", f"previews/{c['id']}.mp4")).exists()


def render_preview(rec: Recording, c: dict, force: bool = False) -> dict:
    """截这个候选的低清预览（起止前后各留 preview_pad_sec），返回新的 preview 记录（调用方存进候选）。
    重新截时写到另一个文件名、截好了再换过去：原来原地覆盖，截的这几分钟里正在放的那份是半截的（mp4 的索引最后才写），
    浏览器放不出画面。
    两个名字轮着用（<cid>.mp4 / <cid>.b.mp4）；截好以后删旧的，浏览器正读着删不掉就留着（「存储空间」清预览时一起清）。"""
    cfg = rec.cfg
    if not force and preview_ok(rec, c):
        return c["preview"]
    pad = cfg["render"]["preview_pad_sec"]
    dur = rec.duration
    ps, pe = max(0.0, c["start"] - pad), min(dur, c["end"] + pad)
    old = (c.get("preview") or {}).get("file", "")
    name = f"{c['id']}.b.mp4" if old == f"previews/{c['id']}.mp4" else f"{c['id']}.mp4"
    out = rec.p("previews", name)
    w, h = _scaled_size(rec.meta["width"], rec.meta["height"], cfg["render"]["preview_height"])
    cap = preview_opts(cfg)["fps"]
    vf = (f"fps={cap}," if cap and (rec.meta.get("fps") or 0) > cap else "") + f"scale={w}:{h}"  # 先降帧再缩放，少缩一半的帧
    _encode(cfg, lambda video: [
        media.ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{ps:.3f}", "-i", str(rec.src), "-t", f"{pe - ps:.3f}",
        "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
        *video, "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out),
    ], preview=True, srcs=[rec.src])
    c["preview"] = {"file": f"previews/{name}", "offset": round(ps, 3), "duration": round(pe - ps, 3)}
    if old and old != c["preview"]["file"] and old.startswith("previews/"):
        try:
            (rec.work / old).unlink(missing_ok=True)
        except OSError:  # 浏览器还在读（Windows 上打开着的文件删不掉）：留着，下次截这条时轮回这个名字会覆盖
            pass
    return c["preview"]


def clip_segments(rec: Recording, c: dict, log=print, strict: bool = False) -> tuple[list[dict], list[dict]]:
    """片段的字幕句子和认出的歌。句子时间换算到成片时间轴（从 0 开始，多段拼接见 cut.segments），
    已叠加人工改字、滤掉复读提示词和幻觉，唱歌段换成歌词原文（人工改过的句子保留人工的字）。

    标题生成、渲染、规则补类别（categories.singing）都用它。认歌的结果缓存在 clips/<id>/lyrics.json，按各段起止、转场和句子内容判断
    还能不能用（改了起止、改了字就重认）；出错时这次不纠正、也不缓存，下次再试（strict 时往外抛，调用方知道这次没认成）。
    """
    cfg = rec.cfg
    pieces, _, T = cut.layout(rec, c)
    segs = cut.segments(pieces, cfg["asr"].get("context", ""))
    if not cfg["subtitle"]["lyrics"]:
        return segs, []
    digest = hashlib.sha1(json.dumps([[s["s"], s["e"], s["t"]] for s in segs], ensure_ascii=False).encode()).hexdigest()
    # v2：句子带上 src / rid（cut.segments），之前的缓存没有
    key = {"v": 2, "parts": [[p.rec.id, p.s, p.e] for p in pieces], "transition": T, "segments": digest}
    cache = rec.p("clips", c["id"], "lyrics.json")
    if cache.exists():
        old = load_json(cache)
        if isinstance(old, dict) and old.get("key") == key:
            return old["segments"], old["songs"]
    from . import lyrics

    try:
        lib = lyrics.Library(resolve_path(cfg["subtitle"]["lyrics_dir"]))
        if not lib.songs:
            return segs, []
        fixed, songs = lyrics.correct(segs, lib, log=log, raise_errors=True)
    except Exception as e:  # noqa: BLE001 — 认歌是锦上添花，出什么错都不能挡住出片
        if strict:
            raise
        log(f"  歌词纠错跳过：{e}")
        return segs, []
    manual = {(s["s"], s["e"]): s["t"] for s in segs if s.get("edited")}
    for s in fixed:
        if (s["s"], s["e"]) in manual:
            s["t"] = manual[(s["s"], s["e"])]
    # 认出的歌和每句纠正前后（songs[].fixed）方便核对
    save_json(cache, {"key": key, "songs": songs, "segments": fixed})
    return fixed, songs


_font_warned: set[str] = set()


def filter_path(p, cwd) -> str | None:
    """滤镜参数里写的路径（subtitles 的 fontsdir）：能写成相对 cwd 的写相对的，不在一个盘上写绝对的（盘符的冒号转义）；
    都加单引号（路径里的逗号、方括号不被滤镜图当成分隔符）。路径里有单引号的写不了，返回 None。"""
    import os

    try:
        s = os.path.relpath(p, cwd).replace("\\", "/")
    except ValueError:  # Windows 上不在一个盘
        s = os.path.abspath(p).replace("\\", "/")
    if "'" in s:
        return None
    return "'" + s.replace(":", "\\:") + "'"


def sub_font_of(cfg: dict, log=print) -> dict:
    """出片字幕用的字体（fonts.sub_font）；设置里选的这台电脑上没有了，用默认的（微软雅黑）并提示一次。"""
    from . import fonts

    sf = fonts.sub_font(cfg)
    if sf["missing"] and sf["want"] not in _font_warned:
        _font_warned.add(sf["want"])
        log(f"  字幕字体「{sf['want']}」这台电脑上没有了（或者是可变字体），先用默认的 {sf['name']}；到设置页第 5 步重新选")
    return sf


# 原片帧率太低的（电台场 B 站只给 5 帧）成片提到 30 帧：滚动弹幕、转场、SC 卡片淡入淡出都跟着画面一秒只动几下，看着一顿一顿
# 。多出来的是重复帧，静止的画面几乎不占码率。
# 门槛 24：25 帧这类正常帧率不动（转成 30 帧画面本身会一顿一顿）
LOW_FPS, MIN_FPS = 24.0, 30.0


GRAPH_INLINE = 20000  # filter_complex 比这长就写进文件（Windows 一条命令最长 32767 个字符）


def graph_args(graph: str, out_dir: Path, name: str) -> list[str]:
    """filter_complex 的参数：短的照旧写在命令行里；长的写进 out_dir/<name>_graph.txt，用 ffmpeg 7 起的「-/filter_complex 文件」读（cwd 是 out_dir）。"""
    if len(graph) <= GRAPH_INLINE:
        return ["-filter_complex", graph]
    f = f"{name}_graph.txt"
    (out_dir / f).write_text(graph, encoding="utf-8")
    return ["-/filter_complex", f]


def out_fps(rec: Recording, fps_cap: float | None = None) -> float:
    """成片帧率：原片的（读不出按 30），低于 LOW_FPS 的提到 MIN_FPS；成片效果预览再按 fps_cap 往下压。"""
    fps = rec.meta.get("fps") or 30
    if fps < LOW_FPS:
        fps = MIN_FPS
    return min(fps, fps_cap) if fps_cap else fps


def _render(rec: Recording, c: dict, out_dir: Path, name: str, short_side: int, preview: bool,
            audio_bitrate: str, fps_cap: float | None = None, srt: bool = True, subs: bool = True, log=print,
            sc_on: bool = True, danmaku: bool = False, extra: dict | None = None, dm_opts: dict | None = None,
            ending: dict | None = None) -> Path:
    """按候选的各段剪切（重编码）、多段用转场接起来、压字幕，输出 out_dir/<name>.mp4。
    字幕文件 <name>.ass（压制用）和 <name>.srt（上传 CC 字幕或人工校对用）写在同一目录。
    preview：低清预览的编码参数（求快）；编码器按这台电脑的设置挑（_encode），实际用的记进 extra["encoder"]。
    subs=False（无字幕版）：不算字幕、不认歌、不写 .ass / .srt，只剪切拼接。
    sc_on：贴候选勾了的 SC 卡片（PNG 写在 out_dir/<name>_sc<n>.png，sc.overlays），在字幕下面一层；False = 这次一张都不贴。
    danmaku（弹幕版）：再写一层弹幕 <name>_dm.ass，在字幕下面；SC 卡片挪到弹幕区下面的侧栏（danmaku_render.panel），不贴弹幕气泡；
    dm_opts 是这一条的弹幕设置（弹幕区大小、开关、偏移……，见 danmaku_render.OPT_KEYS），画了几条记进 extra["danmaku"]。
    ending：在最后接上的片尾（outro.for_render），压好字幕、弹幕、卡片以后再接，一段的也走 filter_complex。"""
    from . import runtime

    cfg = rec.cfg
    r = cfg["render"]
    pieces, kind, T = cut.layout(rec, c)
    dur = cut.total(pieces)
    w, h = _scaled_size(rec.meta["width"], rec.meta["height"], short_side)

    burn = None
    if subs:
        runtime.progress("准备字幕")
        segs, _ = clip_segments(rec, c, log)
        color = cfg["subtitle"]["colors"][sub_style(rec, c)]
        # 声纹认出成员的句子按成员上色（团播），待定的、人工标成其他的用「其他」样式（小一号、中性色），其余用候选的字幕样式
        by_member = cfg["subtitle"]["colors"] if cfg["subtitle"].get("by_member", True) else None
        lead, chain = hold_args(cfg)  # 每句说完多停一会儿再消失（[subtitle] lead_out，设置页第 5 步）
        sf = sub_font_of(cfg, log)  # 字体、字号也在设置页第 5 步改
        write_ass(segs, out_dir / f"{name}.ass", w, h, sf["ass"], t0=0.0, t1=dur, color=color, member_colors=by_member,
                  lead_out=lead, chain_gap=chain, other=other_style(cfg), outline=sub_outline(cfg),
                  font_size=sub_size(cfg), bold=sf["bold"], lift=sub_lift(cfg, c))
        if srt:
            shown = [{"s": max(s["s"], s["lo"]), "e": min(s["e"], s["hi"]), "hi": min(s["hi"], dur), "t": display_text(s["t"])}
                     for s in segs]
            write_srt(hold([s for s in shown if s["e"] > s["s"]], lead, chain), out_dir / f"{name}.srt")
        burn = f"{name}.ass" if r["burn_subtitles"] and segs else None  # cwd 设为 out_dir，避开 Windows 路径在滤镜里的转义问题
        fdir = filter_path(sf["dir"], out_dir) if burn and sf["dir"] else None
        if fdir:  # 字体文件夹里放的（没安装）：告诉 libass 去哪找
            burn += f":fontsdir={fdir}"

    st = danmaku_render.settings(cfg, danmaku_render.over_of(rec, c) if dm_opts is None else dm_opts) if danmaku else None
    overlays = []
    if sc_on and sc.card_on(cfg, c):  # 弹幕版排在弹幕区下面的侧栏（卡片最多 3 行），别的在画面上方
        runtime.progress("画 SC 卡片")
        overlays = sc.overlays(rec, c, out_dir, name, (w, h), log, region=danmaku_render.panel(w, h, st) if danmaku else None,
                               max_lines=3 if danmaku else 4)
    if not danmaku and dmread.card_on(cfg, c):  # 弹幕气泡：和 SC 卡片同一边，这条也贴 SC 卡片时往下挪
        overlays = overlays + dmread.overlays(rec, c, out_dir, name, (w, h), log, below=bool(overlays))
    burns = [burn]
    ch = chapter_ass(c, pieces, T, out_dir / f"{name}_ch.ass", (w, h), r["font"])  # 合集的章节标题，在字幕下面一层
    if ch:
        burns = [ch, burn]
    # 说明文字（notes.py，画面上方、半透明底）：也在说话字幕下面一层；无字幕版也压（它是剪辑的一部分）
    nt = notes.write_ass(c, pieces, out_dir / f"{name}_note.ass", (w, h), r["font"])
    if nt:
        burns = [*burns[:-1], nt, burns[-1]]
    if danmaku:
        runtime.progress("排弹幕")
        dm = danmaku_render.prepare(rec, c, out_dir, name, (w, h), log, opts=st)
        burns = [dm["ass"], *burns]  # 弹幕层先压，（章节标题、）字幕压在最上面
        overlays = overlays + dm.get("overlays", [])  # 画表情：表情图跟着弹幕走（在 SC 卡片上面、弹幕文字和字幕下面）
        if extra is not None:
            extra["danmaku"] = dm["stat"]
    # 音频：两头淡入淡出（cut.fades）；统一音量开着时先量响度再整体调（audio_post，低清预览不量）
    post, loud = audio_post(cfg, pieces, kind, T, log) if not preview else ("", None)
    if extra is not None and loud:
        extra["loudness"] = loud
    has_audio = bool(pieces[0].rec.meta.get("acodec"))
    cmd = [media.ffmpeg(cfg), "-hide_banner", "-loglevel", "error", "-stats", "-y"]
    if ending:
        # 接片尾：一段的也用 filter_complex（cut.filter_graph 一段时就是 concat n=1），压好以后 concat 上片尾
        fps = out_fps(rec, fps_cap)
        inputs, graph = cut.filter_graph(pieces, kind, T, (w, h), fps, burns, overlays, audio_post=post, out=("vmain", "amain"))
        inputs, graph = outro.append(inputs, graph, ending, (w, h), fps)
        if len(pieces) > 1:
            log(f"  拼接 {len(pieces)} 段，转场 {kind} {T:.1f}s，成片 {dur:.1f}s")
        log(f"  最后接片尾 {ending['name']}（{ending['duration']:.1f}s）")
        cmd += [*inputs, *graph_args(graph, out_dir, name), "-map", "[v]", "-map", "[a]"]
        dur += ending["duration"]
    elif len(pieces) == 1 and overlays:
        # 一段 + SC 卡片：卡片要单独的输入，改用 filter_complex（缩放 → 贴卡片 → 压字幕）
        p = pieces[0]
        fps = out_fps(rec, fps_cap)
        base = ("setpts=PTS-STARTPTS" + (f",fps={fps:g}" if fps != (rec.meta.get("fps") or 30) else "")
                + (f",scale={w}:{h}" if (w, h) != (rec.meta["width"], rec.meta["height"]) else ""))
        more, chain = cut.overlay_chain(overlays, 1, "b0", "vo", fps)
        graph = f"[0:v:0]{base}[b0];{chain};[vo]{cut.burn_chain(burns)}[v]"
        if has_audio:
            graph += ";" + ";".join(cut.audio_chains(pieces, "none", 0.0, post))
        cmd += ["-ss", f"{p.s:.3f}", "-t", f"{p.dur:.3f}", "-i", str(p.rec.src), *more,
                *graph_args(graph, out_dir, name), "-map", "[v]", *(["-map", "[a]"] if has_audio else [])]
    elif len(pieces) == 1:
        p = pieces[0]
        vf = []
        fps = out_fps(rec, fps_cap)
        if fps != (rec.meta.get("fps") or 30):  # 成片效果预览先降帧、原片帧率太低的提到 30 帧，再缩放、压字幕
            vf.append(f"fps={fps:g}")
        if (w, h) != (rec.meta["width"], rec.meta["height"]):
            vf.append(f"scale={w}:{h}")
        if any(burns):
            vf.append(cut.burn_chain(burns))
        cmd += ["-ss", f"{p.s:.3f}", "-i", str(p.rec.src), "-t", f"{p.dur:.3f}", "-map", "0:v:0", "-map", "0:a:0?"]
        if vf:
            cmd += ["-vf", ",".join(vf)]
        if has_audio:
            cmd += ["-af", ",".join(["aresample=48000", cut.AFMT, "asetpts=PTS-STARTPTS", *cut.fades(p.dur),
                                     *([post] if post else [])])]
    else:
        fps = out_fps(rec, fps_cap)
        inputs, graph = cut.filter_graph(pieces, kind, T, (w, h), fps, burns, overlays, audio_post=post)
        seams = sum(p.seam for p in pieces)
        log(f"  拼接 {len(pieces)} 段，转场 {kind} {T:.1f}s" + (f"（{seams} 处是录播姬分段，无缝接上）" if seams else "")
            + f"，成片 {dur:.1f}s")
        cmd += [*inputs, *graph_args(graph, out_dir, name), "-map", "[v]", "-map", "[a]"]
    tail = ["-c:a", "aac", "-b:a", audio_bitrate, "-ar", "48000", "-movflags", "+faststart", f"{name}.mp4"]
    used = _encode(cfg, lambda video: [*cmd, *video, *tail], preview=preview, cwd=out_dir, log=log,
                   srcs={str(p.rec.src) for p in pieces}, total=dur)
    if extra is not None:
        extra["encoder"] = used
    return out_dir / f"{name}.mp4"


def render_output(rec: Recording, c: dict, force: bool = False, log=print, version: str | None = None,
                  sc_on: bool | None = None) -> dict:
    """出一版成片（version：sub 字幕版 / nosub 无字幕版 / danmaku 弹幕版 / danmaku_nosub 弹幕无字幕版，见 VERSIONS），
    新记一条出片记录、返回它（带 path）。sc_on = False：这次不贴 SC 卡片（审核页面出片那一行的「SC：不贴」），勾了要贴的却没贴时记录里记 sc_off。
    version / sc_on 不给 = 按 finish_choice（这条单独选过的 > 设置页「出片默认」的全局）。
    旧的成片不覆盖：同一版再出是新文件 <老名字>_<n>.mp4。force=False 时这一版最近的那条设置一样（params）、文件还在就直接用它
    （老的出片没记设置，算一样）。记录里有出片时间、设置、字幕指纹（之后改了字能看出来）、SC 卡片指纹，弹幕版还有画了几条弹幕。"""
    if version is None or sc_on is None:
        ch = finish_choice(rec.cfg, c)
        version = version or version_of(ch["subs"], ch["danmaku"])
        sc_on = ch["sc"] if sc_on is None else sc_on
    version = check_version(version)
    v = VERSIONS[version]
    params = render_params(rec, c, version, sc_on)
    outs = outputs(rec, c)
    last = latest_output(rec, c, version)
    # 老的出片（有出片记录之前的）没记设置，算一样；但现在要接片尾的不算（那时还没有片尾）
    if not force and last and ((last.get("legacy") and "outro" not in params) or last.get("params") == params):
        return {**last, "path": output_path(rec, last), "reused": True}
    n, stem = _next_name(rec, c, version, outs)
    out_dir = rec.p("clips", c["id"], "x").parent  # 建好 clips/<id>/
    r = rec.cfg["render"]
    if not v["subs"]:
        log(f"  {v['label']}：不压字幕")
    skip_sc = not sc_on and sc.card_on(rec.cfg, c)  # 本来就没勾要贴的不算「不贴」（SC 默认关，不然每条出片记录都写一句）
    if skip_sc:
        log("  这次不贴 SC 卡片")
    extra: dict = {}
    path = _render(rec, c, out_dir, stem, r["max_height"], False, r["audio_bitrate"],
                   subs=v["subs"], log=log, sc_on=sc_on, danmaku=v.get("danmaku", False), extra=extra,
                   dm_opts=danmaku_render.opts_of(rec.cfg, c, rec) if v.get("danmaku") else None,
                   ending=outro.for_render(rec.cfg, c))  # 选了的片尾文件没了在这里报错（不悄悄不接）
    info = {"id": f"o{n}", "n": n, "version": version, "file": f"clips/{c['id']}/{path.name}", "at": round(time.time(), 3),
            "params": params, **extra}
    if skip_sc:
        info["sc_off"] = True
    if v["subs"]:
        info["subs"] = subs_digest(rec, c)
    # SC 卡片 / 弹幕气泡的指纹，开关改了「出片」那里提示要重出（弹幕版不贴气泡）
    info["cards"] = cards_digest(rec, c, sc_on, not v.get("danmaku"))

    def add(x: dict):
        # 老候选第一次写 outputs：用出片之前补的那份（现在再扫目录，刚出的老名字文件会被当成老记录）
        base = x["outputs"] if isinstance(x.get("outputs"), list) else outs
        x["outputs"] = [y for y in base if y["file"] != info["file"]] + [info]
        x["out_seq"] = max(int(x.get("out_seq") or 0), n)
        x.setdefault("renders", {})[version] = {k: info[k] for k in ("id", "file", "at", "subs", "cards", "danmaku", "sc_off") if k in info}

    from . import runtime

    runtime.progress("写出片记录")
    try:
        store.update(rec, c["id"], add)
    except KeyError:  # 不在 candidates.json 里的候选（测试、临时拼的）：只出文件
        pass
    add(c)
    log(f"  出片记录 #{n}：{path.name}")
    return {**info, "path": path}


def render_clip(rec: Recording, c: dict, force: bool = False, log=print, version: str | None = None, sc_on: bool | None = None) -> Path:
    """出一版成片，返回文件路径（见 render_output）。"""
    return render_output(rec, c, force=force, log=log, version=version, sc_on=sc_on)["path"]


def delete_output(rec: Recording, cid: str, oid: str) -> dict:
    """删一条出片记录和它的文件（成片、字幕、弹幕层、卡片 PNG）。文件被占着（正在播放）删不掉就报错、记录不动。
    返回删掉的那条。这一版的 renders 换成剩下最近的那条。"""
    c = store.get(rec, cid)
    o = find_output(rec, c, oid)
    if not o:
        raise KeyError(f"没有出片记录 {oid}")
    d = rec.work / "clips" / cid
    stem = Path(o["file"]).stem
    files = side_files(d, stem)
    main = [f for f in files if f.suffix == ".mp4"]
    try:
        for f in main:  # 成片先删：被播放器占着的话这里就报错，别的都还在
            f.unlink()
    except OSError as e:
        raise OSError(f"{stem}.mp4 删不掉（可能正在播放，关掉播放器再删）：{e}") from e
    for f in files:
        if f not in main:
            try:
                f.unlink()
            except OSError:
                pass

    def drop(x: dict):
        x["outputs"] = [y for y in outputs(rec, x) if y["id"] != oid]
        x["out_seq"] = max([int(x.get("out_seq") or 0)] + [int(y.get("n") or 0) for y in x["outputs"]] + [int(o.get("n") or 0)])
        left = [y for y in x["outputs"] if y["version"] == o["version"]]
        rd = x.setdefault("renders", {})
        if left:
            y = max(left, key=lambda y: (y.get("at") or 0, y.get("n") or 0))
            rd[o["version"]] = {k: y[k] for k in ("id", "file", "at", "subs", "cards", "danmaku", "sc_off") if k in y}
        else:
            rd.pop(o["version"], None)

    store.update(rec, cid, drop)
    return o


def render_cut_preview(rec: Recording, c: dict, log=print) -> dict:
    """成片效果预览（低清，帧率按 [render] preview_fps）：多段按转场拼好、压上字幕（含人工改的字），审核界面里看拼接和改字的效果。
    这一条出片选了「加弹幕」（finish_choice）的连弹幕层一起画：调弹幕时间偏移不用出一版全分辨率的才看得到。"""
    out = rec.p("previews", f"{c['id']}_cut.mp4")
    dm = finish_choice(rec.cfg, c)["danmaku"]
    extra: dict = {}
    _render(rec, c, out.parent, out.stem, rec.cfg["render"]["preview_height"], True,
            "96k", fps_cap=preview_opts(rec.cfg)["fps"] or None, srt=False, log=log, danmaku=dm, extra=extra,
            dm_opts=danmaku_render.opts_of(rec.cfg, c, rec) if dm else None)
    pieces, kind, T = cut.layout(rec, c)
    return {"file": f"previews/{out.name}", "duration": round(cut.total(pieces), 3), "parts": len(pieces),
            "transition": kind, **({"danmaku": extra.get("danmaku") or {}} if dm else {})}
