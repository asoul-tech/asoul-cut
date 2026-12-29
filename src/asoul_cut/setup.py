"""设置页面（审核界面的 /setup）的后端：各项设置好没有、填 API key 并试一下能不能用、录播姬目录、弹幕版默认设置、
字幕字体和配色（自己加说话人）、出片编码（CPU / 显卡）、出片默认、通知、AI 校对用哪个模型。都在网页上点，不用改配置文件、不用敲命令。

改 config.toml / secrets.toml 用 tomlkit（保留文件里原来的注释和顺序）；改完 reload 把正在跑的审核界面的配置换成新的。
返回给网页的只有"填没填、末 4 位、能不能用"，不返回 key 本身。
"""

from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import tomlkit

from .config import ROOT, _local_secrets, load_config, resolve_path, secret_section

ALIYUN_CN = "https://dashscope.aliyuncs.com/api/v1"  # 百炼国内站（北京）；国际站 base_url 留空


# ---------- 读写配置文件 ----------

def config_path(cfg: dict) -> Path:
    return Path(cfg.get("_config_path") or ROOT / "config.toml")


def secrets_path() -> Path:
    return ROOT / "secrets.toml"


_edit_lock = threading.Lock()  # 页面上连着点几个「保存」会同时来：读、改、写排队做，不然后写的把先写的冲掉


def edit(path: Path, changes: dict[str, dict]) -> None:
    """改 TOML 文件里几个表的几个键（值为 None = 删掉这个键），别的内容、注释原样留着；文件不存在就新建。
    表名可以是「render.danmaku」这样的子表。"""
    with _edit_lock:
        _edit(path, changes)


def _edit(path: Path, changes: dict[str, dict]) -> None:
    doc = tomlkit.parse(path.read_text(encoding="utf-8")) if path.exists() else tomlkit.document()
    for section, kv in changes.items():
        tbl, fresh = doc, False
        for part in section.split("."):
            if part not in tbl:
                tbl[part] = tomlkit.table(is_super_table=part != section.split(".")[-1])
                fresh = True
            tbl = tbl[part]
        for k, v in kv.items():
            if v is None:
                tbl.pop(k, None)
            else:
                tbl[k] = v
        if fresh and "." in section:
            tbl.add(tomlkit.nl())  # 新加的子表插在中间时，和后面的表空一行
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
    os.replace(tmp, path)


def reload(cfg: dict) -> dict:
    """配置文件改了以后，把传进来的 cfg（审核界面一直拿着的那个字典）原地换成新读的。"""
    p = cfg.get("_config_path")
    new = load_config(p or None)
    cfg.update(new)  # 不先清空：别的请求这时候可能正在读
    for k in set(cfg) - set(new):
        cfg.pop(k, None)
    return cfg


def _mask(v: str) -> str:
    return ("…" + v[-4:]) if len(v) > 8 else ("已填" if v else "")


# ---------- 状态 ----------

def status(cfg: dict) -> dict:
    from . import modules, proof

    local = _local_secrets()
    ali = local.get("aliyun") or {}
    base = (ali.get("base_url") or "").strip()
    keys = {
        "volcengine": {"masked": _mask((local.get("volcengine") or {}).get("api_key", "")),
                       "source": secret_section(cfg, "volcengine")[1]},
        "aliyun": {"masked": _mask(ali.get("api_key", "")), "source": secret_section(cfg, "aliyun")[1],
                   "site": "cn" if base.startswith(ALIYUN_CN.rsplit("/api", 1)[0]) else "intl"},
    }
    rd = cfg["hook"]["recorder_dir"]
    rows = modules.status(cfg)
    return {
        "keys": keys,
        "recorder": {"dir": rd, "ok": bool(rd) and resolve_path(rd).is_dir(), "port": cfg["hook"]["port"],
                     "webhook": f"http://{cfg['hook']['host']}:{cfg['hook']['port']}/bililive"},
        "danmaku": _danmaku_status(cfg),
        "colors": colors_status(cfg),
        "sub_timing": sub_timing_status(cfg),
        "draft": draft_status(cfg),
        "desc_source": {"on": bool(cfg["title"].get("desc_source", False))},
        "desc_parts": desc_parts_status(cfg),
        "encoder": encoder_status(cfg),
        "loudness": {"on": bool(cfg["render"].get("loudnorm")), "target": cfg["render"].get("loudness", -16)},
        "finish": finish_status(cfg),
        "preview": preview_status(cfg),
        "notify": notify_status(cfg),
        "proof": proof.models(cfg),
        "modules": rows, "ready": all(r["state"] != modules.MISSING for r in rows if r["group"] == "必需"),
        "config_path": str(config_path(cfg)), "secrets_path": str(secrets_path()), "root": str(ROOT),
    }


# ---------- API key ----------

def save_keys(cfg: dict, volcengine: str = "", aliyun: str = "", site: str = "") -> None:
    """只改填了的：空着的保留原来的。site：cn（国内站，写北京地址）/ intl（国际站，地址留空用新加坡通用地址）。"""
    ch: dict = {}
    if volcengine.strip():
        ch["volcengine"] = {"api_key": volcengine.strip()}
    ali: dict = {}
    if aliyun.strip():
        ali["api_key"] = aliyun.strip()
    if site == "cn":
        ali["base_url"] = ALIYUN_CN
    elif site == "intl":
        old = ((_local_secrets().get("aliyun") or {}).get("base_url") or "").strip()
        ali["base_url"] = "" if old.startswith(ALIYUN_CN.rsplit("/api", 1)[0]) else old  # 国际站工作空间的专属地址留着
    if ali:
        ch["aliyun"] = ali
    if ch:
        edit(secrets_path(), ch)
    reload(cfg)


def test_key(cfg: dict, which: str) -> str:
    """试一下 key 能不能用，返回一句话；不能用抛 RuntimeError（说清楚怎么办）。"""
    if which == "volcengine":
        import numpy as np

        from .asr import volcengine as v

        c = copy.deepcopy(cfg)
        c["asr"]["volcengine"]["retries"] = 0
        try:
            client = v.Client(c, log=lambda s: None)
        except SystemExit as e:  # 没填 key
            raise RuntimeError(str(e)) from None
        try:
            client.recognize(v.encode_ogg(c, audio=np.zeros(v.SR, dtype=np.float32)), 1.0, [])
        except v.ApiError as e:
            raise RuntimeError(f"{e}（key 不对，或者控制台里还没开通「豆包录音文件识别」2.0 标准版）") from None
        return "火山能用（送了 1 秒静音试的，约 0.0002 元）"
    if which == "aliyun":
        from .llm import model_spec, provider_url

        spec = model_spec(cfg, cfg["llm"]["highlight"])
        if spec["backend"] == "ollama":
            spec = model_spec(cfg, "deepseek")
        sec, _ = secret_section(cfg, "aliyun")
        if not sec.get("api_key"):
            raise RuntimeError("还没填阿里百炼的 key")
        base, head = provider_url(spec, sec), {"Authorization": f"Bearer {sec['api_key']}"}
        try:
            r = httpx.get(f"{base}/models", headers=head, timeout=15)
            if r.status_code == 404:  # 不支持列模型就问一个字（几乎不花钱）
                r = httpx.post(f"{base}/chat/completions", headers=head, timeout=30, json={
                    "model": spec["model"], "messages": [{"role": "user", "content": "1"}], "max_tokens": 1,
                    **spec.get("extra", {})})
        except httpx.HTTPError as e:
            raise RuntimeError(f"连不上阿里百炼（{base}）：{e}") from None
        if r.status_code in (401, 403):
            raise RuntimeError(f"百炼说 key 无效（HTTP {r.status_code}）：key 和站点要对应——国内站的 key 选「国内站」，国际站的选「国际站」")
        if r.status_code >= 400:
            raise RuntimeError(f"百炼返回 HTTP {r.status_code}：{r.text[:200]}")
        return f"阿里百炼能用（{'国内站' if ALIYUN_CN.rsplit('/api', 1)[0] in base else '国际站'}）"
    raise RuntimeError(f"不认识 {which}")


# ---------- 录播姬 ----------

def pick_folder(title: str = "选择文件夹") -> str:
    """弹出 Windows 的选文件夹对话框（审核界面在本机跑，弹在这台电脑上），返回选的路径；取消返回空。"""
    if sys.platform != "win32":
        raise RuntimeError("只有 Windows 能弹选文件夹的对话框，手动填路径")
    ps = ("Add-Type -AssemblyName System.Windows.Forms;"
          "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
          f"$f.Description = '{title}'; $f.ShowNewFolderButton = $false;"
          "$w = New-Object System.Windows.Forms.Form; $w.TopMost = $true;"  # 让对话框在浏览器前面
          "if ($f.ShowDialog($w) -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; $f.SelectedPath }")
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, timeout=600,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return r.stdout.decode("utf-8", "replace").strip()


def pick_file(title: str, pattern: str, start_dir: str = "") -> str:
    """弹出 Windows 的选文件对话框，返回选的文件；取消返回空。pattern 形如 "录播 (*.flv)|*.flv"。"""
    if sys.platform != "win32":
        raise RuntimeError("只有 Windows 能弹选文件的对话框，手动填路径")
    init = f"$f.InitialDirectory = '{start_dir}';" if start_dir and Path(start_dir).is_dir() and "'" not in start_dir else ""
    ps = ("Add-Type -AssemblyName System.Windows.Forms;"
          f"$f = New-Object System.Windows.Forms.OpenFileDialog; $f.Title = '{title}'; $f.Filter = '{pattern}'; {init}"
          "$w = New-Object System.Windows.Forms.Form; $w.TopMost = $true;"
          "if ($f.ShowDialog($w) -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; $f.FileName }")
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, timeout=600,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return r.stdout.decode("utf-8", "replace").strip()


def raw_files(cfg: dict, limit: int = 40) -> list[dict]:
    """录播姬目录里的录播（新的在前），标出处理过没有（工作目录里有没有 candidates.json）。"""
    from .session import work_dir_for

    rd = cfg["hook"]["recorder_dir"]
    if not rd or not resolve_path(rd).is_dir():
        return []
    files = sorted(resolve_path(rd).rglob("*.flv"), key=lambda f: f.stat().st_mtime, reverse=True)[:limit]
    out = []
    for f in files:
        w = work_dir_for(cfg, f)
        st = f.stat()
        out.append({"path": str(f), "name": f.name, "dir": f.parent.name, "size_mb": round(st.st_size / 1e6),
                    "mtime": st.st_mtime, "done": (w / "candidates.json").exists(), "started": w.exists(),
                    "growing": time.time() - st.st_mtime < 120})  # 两分钟内还在写的多半是正在录的
    return out


def save_recorder(cfg: dict, path: str, port: int | None = None) -> str:
    """录播姬工作目录 + 接收端端口（默认 8766，和别的程序冲突时才改）。接收端在启动时读这两项，改了要重启工具才生效。"""
    path = path.strip().strip('"')
    if path and not Path(path).is_dir():
        raise RuntimeError(f"文件夹不存在：{path}")
    changes: dict = {"recorder_dir": path.replace("\\", "/") if path else None}
    old_port = cfg["hook"]["port"]
    if port is not None and int(port) != old_port:
        port = int(port)
        if not 1024 <= port <= 65535:
            raise RuntimeError("端口要在 1024 到 65535 之间")
        if port == cfg["review"]["port"]:
            raise RuntimeError(f"{port} 是审核页面自己的端口，换一个")
        changes["port"] = port
    edit(config_path(cfg), {"hook": changes})
    reload(cfg)
    msg = "录播姬设置已保存"
    if "port" in changes:
        msg += f"。端口改成了 {changes['port']}：关掉命令行窗口、重新双击 start_live.cmd 才生效，录播姬里的 Webhook 地址也要换成新的"
    elif path:
        msg += "（正在跑的接收端重启后才按新目录找文件）"
    return msg


def _danmaku_status(cfg: dict) -> dict:
    from . import danmaku_render as dr

    return {"opts": dr.opts_of(cfg), "limits": dr.LIMITS, "names": dr.NAMES}


def save_danmaku(cfg: dict, opts: dict) -> str:
    """弹幕版的默认设置（弹幕区大小、滚动弹幕开关、时间偏移、滚动速度、不透明度、字号、行距、同屏条数）写进 [render.danmaku]。
    每一条出弹幕版时还能在审核页面单独改（存在候选里，不改这里）。"""
    from . import danmaku_render as dr

    try:
        o = dr.clean_opts(opts)
    except ValueError as e:
        raise RuntimeError(str(e)) from e
    if not o:
        raise RuntimeError("没有要改的")
    edit(config_path(cfg), {"render.danmaku": o})
    reload(cfg)
    st = dr.opts_of(cfg)
    return ("弹幕版默认设置已保存：" + (f"弹幕区 {round(st['area'] * 100)}%" if st["dm"] else "不画滚动弹幕")
            + (f"，弹幕{'推后' if st['offset'] > 0 else '提前'} {abs(st['offset']):g} 秒" if st["offset"] else "，不偏移")
            + f"，{st['scroll_sec']:g} 秒走完一条，不透明度 {round(st['opacity'] * 100)}%，字号 ×{st['font_scale']:g}"
            + f"，行距 ×{st['line_height']:g}"
            + (f"，同屏最多 {st['max_onscreen']} 条" if st["max_onscreen"] else "") + "（之后出的弹幕版才用）")


# ---------- 字幕配色、说话人 ----------

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
NAME_MAX = 12  # 说话人的名字最多几个字
RESERVED = {"通用", "其他", "待定", "多人", "default"}  # 字幕里另有用处的样式名，不能拿来当说话人
_BAD_NAME = re.compile(r"[\x00-\x1f,，:：;；{}\[\]\\/\"'<>|*?#]")  # 名字也是 ASS 的样式名、表情库的文件夹名，这些符号会把它们写坏


def colors_status(cfg: dict) -> dict:
    """设置页第 5 步：每个字幕样式（通用 + 各说话人）现在的描边色、默认值、能点的预设（[subtitle] palette）；
    custom = 自己加的说话人（能删）。"""
    from .config import DEFAULTS

    cur, pal, dft = cfg["subtitle"]["colors"], cfg["subtitle"].get("palette") or {}, DEFAULTS["subtitle"]["colors"]
    names = list(cur) + [n for n in pal if n not in cur]
    return {"items": [{"name": n, "color": cur.get(n, ""), "default": dft.get(n, ""), "custom": n in cur and n not in dft,
                       "presets": [x for x in pal.get(n, []) if isinstance(x, dict) and _HEX.match(str(x.get("color", "")))]}
                      for n in names]}


def _new_speaker(cfg: dict, name: str) -> str:
    """新加的说话人的名字能不能用：能用返回去掉首尾空格的名字，不能用抛 RuntimeError。"""
    n = str(name or "").strip()
    if not n:
        raise RuntimeError("说话人的名字没填")
    if len(n) > NAME_MAX:
        raise RuntimeError(f"名字最多 {NAME_MAX} 个字：「{n}」有 {len(n)} 个")
    if n.lower() in RESERVED:
        raise RuntimeError(f"「{n}」是字幕里另有用处的样式名，换一个名字")
    if _BAD_NAME.search(n):
        raise RuntimeError("名字里不能有逗号、冒号、斜杠、引号、括号这些符号")
    if n in cfg["subtitle"]["colors"] or n in (cfg["subtitle"].get("palette") or {}):
        raise RuntimeError(f"已经有「{n}」了")
    return n


def save_colors(cfg: dict, colors: dict) -> str:
    """改字幕样式的描边色、加 / 删说话人，写进 [subtitle.colors]（"#RRGGBB"）：
    已有的名字 = 改颜色；没有的名字 = 添加说话人（名字按 _new_speaker 检查）；None = 自带的恢复默认颜色、自己加的删掉。
    审核页面标说话人的名单就是这里除「通用」外的名字。之后出的字幕版、弹幕版、字幕草稿才用新颜色，已经出的不变。"""
    from .config import DEFAULTS

    cur, dft = cfg["subtitle"]["colors"], DEFAULTS["subtitle"]["colors"]
    known = set(cur) | set(cfg["subtitle"].get("palette") or {})
    out: dict = {}
    added, removed = [], []
    for name, color in (colors or {}).items():
        if color is None:
            if name not in cur:
                raise RuntimeError(f"没有字幕样式「{name}」")
            out[name] = None
            if name not in dft:
                removed.append(name)
            continue
        if not _HEX.match(str(color)):
            raise RuntimeError(f"「{name}」的颜色要写成 #RRGGBB（如 #E799B0）")
        if name not in known:
            name = _new_speaker(cfg, name)
            if name in out:
                raise RuntimeError(f"「{name}」写了两遍")
            added.append(name)
        out[name] = str(color).upper()
    if not out:
        raise RuntimeError("没有要改的")
    edit(config_path(cfg), {"subtitle.colors": out})
    reload(cfg)
    cur = cfg["subtitle"]["colors"]
    changed = [n for n in out if n not in added and n not in removed]
    bits = ([f"添加了说话人{'、'.join(f'「{n}」' for n in added)}，标说话人的菜单里有了（审核页面开着的话刷新一下）"] if added else [])
    bits += [f"删掉了说话人{'、'.join(f'「{n}」' for n in removed)}（已经标成这个名字的句子还留着名字，字幕按片段自己的样式画）"] if removed else []
    bits += ["字幕配色已保存：" + "、".join(f"{n} {cur.get(n, '')}" for n in changed) + "（之后出的字幕才用，已经出的不变）"] if changed else []
    return "；".join(bits)


def sub_timing_status(cfg: dict) -> dict:
    """设置页第 5 步：字幕说完后多停几秒（[subtitle] lead_out）、离下一句多近直接接上（chain_gap，只在 config.toml 改）。"""
    from .config import DEFAULTS
    from .transcript import hold_args

    from .fonts import sub_font
    from .transcript import LIFTS, sub_lift, sub_outline, sub_size

    lead, chain = hold_args(cfg)
    sf = sub_font(cfg)
    return {"lead_out": lead, "chain_gap": chain, "default": DEFAULTS["subtitle"]["lead_out"],
            "outline": sub_outline(cfg), "outline_default": DEFAULTS["subtitle"]["outline"], "outlines": OUTLINES,
            "size": sub_size(cfg), "size_default": DEFAULTS["subtitle"]["size"], "sizes": SIZES,
            "lift": sub_lift(cfg), "lifts": list(LIFTS),
            "font": {k: v for k, v in sf.items() if k != "dir"}}


# 设置页第 5 步「描边粗细」能选的几档（字号 90 时的像素）
OUTLINES = [4, 6, 8, 10, 12]
# 「字号」能选的几档（1080p 横屏时的像素；默认 90）
SIZES = [70, 80, 90, 100, 110, 120, 135]


def save_sub_look(cfg: dict, font: str | None = None, size: float | None = None, outline: float | None = None,
                  lift: float | None = None) -> str:
    """字幕的字体、字号、描边粗细、往上抬多少（[subtitle] font / size / outline / lift，给了哪项改哪项）。字体是字体编号（fonts.sub_listing 里列的，
    "" = 默认的微软雅黑加粗）；字号 40～160（1080p 横屏时的像素）；往上抬 0～75（画面高的百分之几）。之后出的字幕版、弹幕版、字幕草稿才用，已经出的不变。"""
    from .fonts import sub_font
    from .transcript import LIFTS
    from .transcript import SIZES as RANGE

    ch: dict = {}
    if font is not None:
        f = str(font or "")
        if f and sub_font(cfg, f)["missing"]:
            raise RuntimeError("这台电脑上没有这个字体（或者是可变字体，字幕画不了指定的粗细），换一个")
        ch["font"] = f
    if size is not None:
        try:
            v = round(float(size))
        except (TypeError, ValueError):
            raise RuntimeError(f"字号要填数字（{RANGE[0]}～{RANGE[1]}）") from None
        if not RANGE[0] <= v <= RANGE[1]:
            raise RuntimeError(f"字号要在 {RANGE[0]}～{RANGE[1]} 之间（1080p 时的像素，默认 90）")
        ch["size"] = v
    if outline is not None:
        try:
            o = round(float(outline), 1)
        except (TypeError, ValueError):
            raise RuntimeError("描边粗细要填数字（2～16）") from None
        if not 2 <= o <= 16:
            raise RuntimeError("描边粗细要在 2～16 之间")
        ch["outline"] = o
    if lift is not None:
        try:
            x = round(float(lift))
        except (TypeError, ValueError):
            raise RuntimeError(f"字幕往上抬多少要填数字（{LIFTS[0]}～{LIFTS[1]}）") from None
        if not LIFTS[0] <= x <= LIFTS[1]:
            raise RuntimeError(f"字幕往上抬要在 {LIFTS[0]}～{LIFTS[1]} 之间（画面高的百分之几，0 = 贴着底边）")
        ch["lift"] = x
    if not ch:
        raise RuntimeError("没有要改的")
    edit(config_path(cfg), {"subtitle": ch})
    reload(cfg)
    st = sub_timing_status(cfg)
    pos = f"往上抬 {st['lift']}%" if st["lift"] else "贴着底边"
    return (f"字幕样子已保存：字体 {st['font']['name']}，字号 {st['size']}，描边 {st['outline']:g}，位置{pos}"
            "（之后出的字幕版、弹幕版、字幕草稿才用，已经出的不变；单独调过位置的片段照它自己的；审核页面叠在视频上的字幕跟着变）")


def save_sub_timing(cfg: dict, lead_out: float) -> str:
    """改字幕多停的秒数（0～2，0 = 说完就消失），写进 [subtitle] lead_out；之后出的字幕版、弹幕版才用，已经出的不变。"""
    try:
        v = round(float(lead_out), 2)
    except (TypeError, ValueError):
        raise RuntimeError("多停几秒要填数字（0～2）") from None
    if not 0 <= v <= 2:
        raise RuntimeError("多停几秒要在 0～2 之间（0 = 说完就消失）")
    edit(config_path(cfg), {"subtitle": {"lead_out": v}})
    reload(cfg)
    if v == 0:
        return "字幕改成说完就消失（之后出的字幕才用，已经出的不变）"
    return f"字幕改成每句说完多停 {v:g} 秒；下一句先开始的直接接上（之后出的字幕才用，已经出的不变）"


def draft_status(cfg: dict) -> dict:
    """设置页第 5 步「字幕草稿」：出片时顺手出不出；source 是没单独选过的候选用的来源（config.toml 里的 draft_source，
    页面不改它：要不要用火山重新识别在审核页面一条条选）。"""
    from .subdraft import source_of

    return {"on": bool(cfg["subtitle"].get("draft")), "source": source_of(cfg)}


def save_draft(cfg: dict, on: bool) -> str:
    """出片时要不要顺手出一份字幕草稿（[subtitle] draft）：给 Aegisub 精修用的 draft.ass，成片里的字幕不用它。
    之后出片才按新的来；已经出的 draft.ass 不删，
    关着也能在审核页面「字幕草稿」那一行单独出、命令行 asoul-cut draft 照样能出。"""
    from .subdraft import source_of

    edit(config_path(cfg), {"subtitle": {"draft": bool(on)}})
    reload(cfg)
    if not on:
        return "字幕草稿已关：之后出片不再顺手出 draft.ass（要的那条在审核页面「字幕草稿」那一行单独出），成片里的字幕照旧用审核页面改过的转写"
    if source_of(cfg) == "asr":
        return "字幕草稿已打开：之后出片时另出一份给 Aegisub 改的 draft.ass（重新送火山识别，每条多二三十秒、约 4 分钱）"
    return "字幕草稿已打开：之后出片时另出一份给 Aegisub 改的 draft.ass（用审核过的字幕，和成片里的一样，不送火山）"


def save_desc_source(cfg: dict, on: bool) -> str:
    """简介里写不写「标题出处」那行（[title] desc_source，见 title.source_on）。简介每次都按现在的设置算，
    已经起过标题的片段也跟着变。"""
    edit(config_path(cfg), {"title": {"desc_source": bool(on)}})
    reload(cfg)
    if on:
        return "简介里写标题出处：简介里带「标题出处：引用了……的原话 / 对这段内容的概括」那一行"
    return "简介里不写标题出处了：标题依据照样在审核页面看（原话 / 概括、引用了哪几句），简介里去掉那一行"


def desc_parts_status(cfg: dict) -> dict:
    """设置页第 7 步「简介自动写」：勾了哪几样、每样是什么（title.DESC_PARTS）、成员主页的例子。"""
    from . import speakers
    from .title import DESC_PARTS, DESC_PARTS_DEFAULT, desc_parts

    return {"on": desc_parts(cfg), "parts": [{"key": k, "label": v} for k, v in DESC_PARTS.items()],
            "default": DESC_PARTS_DEFAULT,
            "members": [{"name": m, "line": f"@{speakers.NICKS[m]} https://space.bilibili.com/{uid}"}
                        for m, uid in speakers.UIDS.items() if m in speakers.NICKS]}


def save_desc_parts(cfg: dict, parts: list[str]) -> str:
    """简介自动写哪几样（[title] desc_parts，见 title.desc_parts）：之后起标题时按它拼，已经起过标题的简介不变；
    全不勾简介就空着，要自己写。"""
    from .title import DESC_PARTS, desc_parts

    bad = [p for p in parts if p not in DESC_PARTS]
    if bad:
        raise RuntimeError(f"不认识的简介内容：{'、'.join(map(str, bad))}（能选 {'、'.join(DESC_PARTS)}）")
    keep = [k for k in DESC_PARTS if k in parts]
    edit(config_path(cfg), {"title": {"desc_parts": keep}})
    reload(cfg)
    keep = desc_parts(cfg)
    if not keep:
        return "之后起标题时简介空着，要的话在「② 标题与出片」的简介里自己写；已经起过标题的简介不变"
    return (f"之后起标题时简介自动写：{'、'.join(DESC_PARTS[k].split('（')[0] for k in keep)}；"
            "已经起过标题的简介不变（想换成新样子就重新生成标题，或者在简介框里自己改）")


# ---------- 出片编码 ----------

def encoder_status(cfg: dict) -> dict:
    """设置页第 6 步：现在选的、这台电脑有哪些显卡、每种编码上次试的结果、「自动」现在会用哪个（不试显卡，encoder.status）。"""
    from . import encoder

    try:
        return encoder.status(cfg)
    except Exception as e:  # noqa: BLE001 — 读不到显卡信息也别让整个设置页打不开
        return {"value": encoder.configured(cfg), "known": encoder.configured(cfg) in encoder.CHOICES,
                "label": encoder.label(encoder.configured(cfg)), "items": [{"value": c, "label": encoder.label(c)} for c in encoder.CHOICES],
                "adapters": [], "auto": None, "auto_label": "", "effective": None, "candidates": [], "present": [],
                "error": f"{type(e).__name__}: {e}"}


def save_encoder(cfg: dict, codec: str) -> str:
    """出片编码写进这台电脑的 config.toml（[render] video_codec）：auto / libx264 / h264_nvenc / h264_amf / h264_qsv。
    之后出的片、预览才用。"""
    from . import encoder

    codec = (codec or "").strip()
    if codec not in encoder.CHOICES:
        raise RuntimeError(f"出片编码只能选 {' / '.join(encoder.CHOICES)}：{codec}")
    edit(config_path(cfg), {"render": {"video_codec": codec}})
    reload(cfg)
    st = encoder_status(cfg)
    if codec == encoder.AUTO:
        now = f"现在会用 {encoder.enc_text(st['auto'])}" if st.get("auto") else "第一次出片时试一下用哪个（几秒钟）"
        msg = f"出片编码已保存：自动（{now}）"
    else:
        msg = f"出片编码已保存：{encoder.enc_text(codec)}"
        item = next((x for x in st["items"] if x["value"] == codec), {})
        t = item.get("test")
        if t and not t.get("ok"):
            msg += f"。注意：上次试的时候用不了（{t.get('error')}），出片时会改用 CPU"
        elif encoder.is_hw(codec) and not item.get("gpus"):
            msg += f"。注意：这台电脑没检测到 {item.get('vendor', '')} 显卡，出片时多半会改用 CPU"
        elif item.get("igpu"):
            msg += "。这是核显，一般比 CPU 慢（「自动」不会选它），觉得慢就换回「自动」或 CPU"
    return msg + "（只改这台电脑，之后出的片才用）"


def notify_status(cfg: dict) -> dict:
    """设置页第 8 步：配了几个机器人（地址遮住）、签名填没填、发哪几种、磁盘提醒的线。"""
    from . import notify

    n = cfg.get("notify", {})
    return {"hooks": [{"url": notify.mask(u), "kind": notify.KIND_NAME[notify.kind(u)]} for u in notify.hooks(cfg)],
            "secret": bool(n.get("secret")), "events": [e for e in n.get("events") or notify.EVENTS if e in notify.EVENTS],
            "all_events": [[k, v] for k, v in notify.EVENTS.items()], "min_free_gb": n.get("min_free_gb", 20)}


def save_notify(cfg: dict, webhooks: list[str] | None, secret: str | None, events: list[str] | None,
                min_free_gb: float | None) -> str:
    """通知设置写进这台电脑的 config.toml（[notify]）。webhooks None = 不改；空列表 = 都删掉；secret None = 不改，"" = 去掉。"""
    from . import notify

    ch: dict = {}
    if webhooks is not None:
        urls = [u.strip() for u in webhooks if u.strip()]
        bad = [u for u in urls if not u.lower().startswith(("https://", "http://"))]
        if bad:
            raise RuntimeError("机器人地址要以 https:// 开头（飞书、企业微信、钉钉群里「添加机器人 → 自定义机器人」给的 Webhook 地址）")
        ch["webhooks"] = urls
    if secret is not None:
        ch["secret"] = secret.strip()
    if events is not None:
        bad = [e for e in events if e not in notify.EVENTS]
        if bad:
            raise RuntimeError(f"不认识的通知：{'、'.join(bad)}")
        ch["events"] = list(events)
    if min_free_gb is not None:
        ch["min_free_gb"] = max(0.0, float(min_free_gb))
    edit(config_path(cfg), {"notify": ch})
    reload(cfg)
    n = len(notify.hooks(cfg))
    return f"通知设置已保存：{n} 个机器人" if n else "通知设置已保存：没填机器人地址，不发通知"


def test_notify(cfg: dict) -> dict:
    """「发一条试试」：给填了的每个机器人马上发一条，返回每个的结果。"""
    from . import notify

    if not notify.hooks(cfg):
        raise RuntimeError("还没填机器人地址：先填上、保存")
    res = notify.send_now(cfg, notify.PREFIX + "测试通知：收到这条说明设置好了")
    ok = sum(not r["error"] for r in res)
    msg = f"发了 {len(res)} 个，成功 {ok} 个" + "".join(f"；{r['kind']} {r['url']}：{r['error']}" for r in res if r["error"])
    return {"message": msg, "ok": ok == len(res), "results": res}


def save_loudnorm(cfg: dict, on: bool) -> str:
    """出片统一音量（[render] loudnorm）开 / 关，写进这台电脑的 config.toml；之后出的片才用，出过的不重出。"""
    edit(config_path(cfg), {"render": {"loudnorm": bool(on)}})
    reload(cfg)
    if on:
        return f"统一音量已打开：之后出的片先量响度、整体调到 {cfg['render'].get('loudness', -16):g} LUFS（超出的尖峰用限幅器压一下）"
    return "统一音量已关：之后出的片照录播原来的音量"


def finish_status(cfg: dict) -> dict:
    """设置页「出片默认」：出片那一行三个开关的全局默认（[render.finish]）、封面压暗的全局默认（[cover] shade）、
    标题和封面字默认用哪种写法（[title] default_form、[cover] text_form）、片尾接哪个（[render] outro）。"""
    from . import cover, outro, render, title

    return {**render.finish_defaults(cfg), "shade": cover.global_shade(cfg),
            "outro": outro.global_name(cfg), "outros": outro.listing(cfg), "outro_dir": str(outro.folder(cfg)),
            "shades": [{"value": k, "label": v} for k, v in cover.GLOBAL_SHADES.items()],
            "title_form": title.default_form(cfg), "cover_form": cover.text_form(cfg),
            "title_forms": [{"value": k, "label": v[0], "tip": v[1]} for k, v in title.FORMS.items()],
            "cover_forms": [{"value": k, "label": v} for k, v in title.COVER_FORMS.items()]}


def save_finish(cfg: dict, subs: bool | None = None, danmaku: bool | None = None, sc: bool | None = None,
                shade: str | None = None, title_form: str | None = None, cover_form: str | None = None,
                outro: str | None = None) -> str:
    """改「出片默认」（只改给了的那几项），写进这台电脑的 config.toml。审核页面上跟全局的片段跟着变，单独选过的不动；
    已经出的片、封面不重出。title_form / cover_form：没选过标题、没改过封面字的片段默认用哪种写法（title.FORMS / COVER_FORMS）。
    outro：片尾，片尾文件夹里的文件名，"" = 不加（outro.py）。"""
    from . import cover, title
    from . import outro as outromod

    fin = {k: bool(v) for k, v in (("subs", subs), ("danmaku", danmaku), ("sc", sc)) if v is not None}
    changes: dict[str, dict] = {}
    if fin:
        changes["render.finish"] = fin
    if shade is not None:
        if shade not in cover.GLOBAL_SHADES:
            raise RuntimeError(f"不认识的压暗方式 {shade}")
        changes["cover"] = {"shade": shade}
    if title_form is not None:
        if title_form not in title.FORMS:
            raise RuntimeError(f"不认识的标题写法 {title_form}")
        changes["title"] = {"default_form": title_form}
    if cover_form is not None:
        if cover_form not in title.COVER_FORMS:
            raise RuntimeError(f"不认识的封面字写法 {cover_form}")
        changes.setdefault("cover", {})["text_form"] = cover_form
    if outro is not None:
        try:
            changes.setdefault("render", {})["outro"] = outromod.check_name(cfg, outro)
        except ValueError as e:
            raise RuntimeError(str(e)) from None
        changes = {"render": changes.pop("render"), **changes}  # [render] 排在 [render.finish] 前面：配置里还没有 [render] 时先建成普通表
    if not changes:
        return "没有要改的"
    edit(config_path(cfg), changes)
    reload(cfg)
    st = finish_status(cfg)
    out = (f"已保存：之后出片默认{'压' if st['subs'] else '不压'}字幕、{'加' if st['danmaku'] else '不加'}弹幕、"
           f"{'贴' if st['sc'] else '不贴'} SC，封面{cover.GLOBAL_SHADES[st['shade']]}；标题默认用「{title.FORMS[st['title_form']][0]}」、"
           f"封面字默认用「{title.COVER_FORMS[st['cover_form']]}」。审核页面上显示「全局」的片段、没选过标题 / 没改过封面字的跟着变，单独选过的不变；已经出的不重出")
    if outro is not None:
        out += f"；片尾：之后出的片{'最后接上「' + st['outro'] + '」' if st['outro'] else '不接片尾'}（单独选过的片段照它自己的）"
    if cover_form is not None:
        out += "（已经画好的封面图不会自动换字：要换的在审核页面点「只重画封面」，出片时也会按现在的字重画）"
    return out


def save_proof_model(cfg: dict, name: str) -> str:
    """设置页第 9 步：AI 校对用哪个模型（[llm] proof），写进这台电脑的 config.toml。没有默认，选了才能用；空 = 不用了。"""
    from . import proof

    name = name.strip()
    rows = {r["name"]: r for r in proof.models(cfg)["rows"]}
    if name and name not in rows:
        raise RuntimeError(f"没有叫 {name} 的模型，可选：{'、'.join(rows)}")
    edit(config_path(cfg), {"llm": {"proof": name or None}})
    reload(cfg)
    if not name:
        return "已清掉：AI 校对要重新选一个模型才能用"
    r = rows[name]
    out = f"已保存：AI 校对用 {r['model']}，现在就能在审核页面右边转写上面点「AI 校对…」"
    if r["source"] == "ollama":
        return out + "（本地 Ollama：要装好模型、占显卡）"
    return out if r["source"] else out + f"。不过这台电脑还没有 {r['provider']} 的 key，先在第 1 步填上"


def preview_status(cfg: dict) -> dict:
    """设置页第 6 步「审核页面的预览」：现在的帧率、线程数、低优先级、显卡解码，和显卡解码能选的几种。"""
    from . import render

    return {**render.preview_opts(cfg), "hwaccels": [{"value": k, "label": v} for k, v in render.HWACCELS.items()],
            "cores": os.cpu_count() or 0}


def save_preview(cfg: dict, fps: int, threads: int, low: bool, hwaccel: str) -> str:
    """审核页面低清预览的设置写进这台电脑的 config.toml（[render] preview_fps / preview_threads / preview_low_priority /
    preview_hwaccel）；之后生成的预览才用，已经有的预览不重做。"""
    from . import render

    hw = (hwaccel or "").strip()
    if hw not in render.HWACCELS:
        raise RuntimeError(f"显卡解码只能选 {' / '.join(k or '不用' for k in render.HWACCELS)}：{hw}")
    if not 0 <= int(fps) <= 240:
        raise RuntimeError(f"预览帧率填 0～240（0 = 跟录播一样）：{fps}")
    if not 0 <= int(threads) <= 64:
        raise RuntimeError(f"线程数填 0～64（0 = 不限）：{threads}")
    edit(config_path(cfg), {"render": {"preview_fps": int(fps), "preview_threads": int(threads),
                                       "preview_low_priority": bool(low), "preview_hwaccel": hw}})
    reload(cfg)
    bits = [f"{int(fps)} 帧" if fps else "帧率跟录播一样", f"最多 {int(threads)} 个线程" if threads else "线程不限",
            "低优先级" if low else "普通优先级", f"显卡解码 {hw}" if hw else "CPU 解码"]
    return "预览设置已保存：" + "、".join(bits) + "。之后生成的预览才用，已经有的不重做"


def test_encoder(cfg: dict, codec: str | None = None) -> dict:
    """「检测」：真压 1 秒测试画面，重新试这台电脑能用哪几种显卡编码（codec 给了就只试那一个），返回新的状态。"""
    from . import encoder

    if codec is not None and not encoder.is_hw(codec):
        raise RuntimeError(f"只能试显卡编码（{' / '.join(encoder.HW)}）：{codec}")
    try:
        return encoder.retest(cfg, [codec] if codec else None)
    except FileNotFoundError as e:
        raise RuntimeError(f"找不到 ffmpeg，试不了：{e}") from e


def finish(cfg: dict) -> dict:
    """「开始用」：录播姬接收端没在跑就提示重启工具。"""
    from . import launcher

    logs: list[str] = []
    hook = f"http://{cfg['hook']['host']}:{cfg['hook']['port']}"
    # 一键启动时接收端和审核页面在同一个程序里；没在跑多半是改了端口或单独开的审核页面，提示重启
    if cfg["hook"]["recorder_dir"] and not launcher._up(f"{hook}/"):
        logs.append("录播姬接收端没在跑：关掉命令行窗口，重新双击 start_live.cmd")
    return {"logs": logs, "review": "/", "hook": hook + "/"}
