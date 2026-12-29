"""封面编辑器的背景调整、背景滤镜、特效图层。

"最后我们找一些封面常用的滤镜，比如说速度线之类的，可以加上去让封面看起来更美观"。三样都只在封面编辑器里加、存在候选的 cover.edit 里，
没加过的封面和原来一模一样。

- 背景当成一层（cover.edit.bgt = {k, cx, cy, rot, flip}）：k 是相对「铺满」的倍数（1 = 刚好盖住封面，大于 1 放大、等于裁掉更多，
  小于 1 四周露出这张图的模糊垫底），cx / cy 是图中心在封面上的位置（像素），rot 顺时针度数，flip 左右翻。候选画面和自己传的图都能调；
  换了别的画面照同样的倍数和位置放（同一场的画面比例一样）。没有 bgt = 原来的排法（铺满 / 整张放进去 / 竖屏人放右边），逐像素和原来一样。
- 背景滤镜（cover.edit.bgfx = {b 亮度, c 对比度, s 饱和度, t 色温, sep 怀旧, blur 虚化}）：只改背景（画面 / 自己的图），字和贴的图不变；
  颜色几项合成一个 3×4 颜色矩阵（fx_matrix），编辑器页面照同样的公式算矩阵、逐像素乘，看到的和出片一样；虚化是高斯模糊（半径 = 标准差，和浏览器 blur() 一样）。
  先调颜色再虚化，再按原来的规则压暗、叠 [cover] overlays。
- 特效图层（图层 {type: "fx", kind, …参数}）：集中线、速度线、放射光、暗角，程序画成整张透明 PNG 叠上去，跟别的图层一样能上下挪、藏、删；
  编辑器里显示的就是服务器画的同一张（GET /api/cover/fx），所以浏览器看到的和出片完全一样。随机的几样（集中线、速度线）带 seed，
  同一个 seed 每次画得一样，「换一批」换 seed。
"""

from __future__ import annotations

import functools
import io
import json
import math
import random
import re

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _num(v, lo: float, hi: float, what: str) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what}要是数字") from None
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"{what}要在 {lo:g}～{hi:g} 之间")
    return v


def _color(v, what: str) -> str:
    if not isinstance(v, str) or not _COLOR.match(v):
        raise ValueError(f"{what}要写成 #RRGGBB")
    return v.upper()


# ---------- 背景当成一层 ----------
K_RANGE = (0.1, 8.0)  # 相对「铺满」的倍数：最小缩到十分之一，最大放大 8 倍


def default_bgt(W: int, H: int, iw: int, ih: int, fit: str | None, portrait: bool) -> dict:
    """没调过时背景是怎么放的（编辑器从这里开始调）：铺满 = 1 倍居中；整张放进去 = 缩到放得下；竖屏素材 = 高度顶满、中心在画面 70% 处
    （和 cover.background 原来的排法一样）。"""
    fs = max(W / iw, H / ih)
    if fit == "contain":
        return {"k": min(W / iw, H / ih) / fs, "cx": W / 2, "cy": H / 2, "rot": 0.0, "flip": False}
    if fit is None and portrait:
        fw = int(iw * H / ih)
        return {"k": (H / ih) / fs, "cx": int(W * 0.70 - fw / 2) + fw / 2, "cy": H / 2, "rot": 0.0, "flip": False}
    return {"k": 1.0, "cx": W / 2, "cy": H / 2, "rot": 0.0, "flip": False}


def clean_bgt(v, W: int, H: int) -> dict | None:
    """检查编辑器发来的背景位置；None / 空的 = 没调过。"""
    if not v:
        return None
    if not isinstance(v, dict):
        raise ValueError("背景的位置格式不对")
    return {"k": _num(v.get("k", 1), *K_RANGE, "背景的大小"), "cx": _num(v.get("cx", W / 2), -4 * W, 5 * W, "背景的位置"),
            "cy": _num(v.get("cy", H / 2), -4 * H, 5 * H, "背景的位置"), "rot": _num(v.get("rot", 0), -3600, 3600, "背景的旋转"),
            "flip": bool(v.get("flip"))}


def place(canvas: Image.Image, im: Image.Image, t: dict) -> Image.Image:
    """把 im 按 bgt 放到 canvas 上（canvas 是垫底的那张，原地改，也返回它）。缩小时先 LANCZOS 缩到差不多大（仿射变换直接缩小会有锯齿），
    再一次仿射变换做缩放、旋转、挪位置；露出来的地方透明、看得见底下的垫底。"""
    W, H = canvas.size
    iw, ih = im.size
    s = max(W / iw, H / ih) * float(t["k"])
    src = ImageOps.mirror(im) if t.get("flip") else im
    if s < 1:
        src = src.resize((max(1, round(iw * s)), max(1, round(ih * s))), Image.LANCZOS)
    rx, ry = src.width / iw / s, src.height / ih / s  # 封面上挪一个像素，原图上挪几个像素
    a = math.radians(float(t.get("rot") or 0))
    cs, sn = math.cos(a), math.sin(a)
    cx, cy = float(t["cx"]), float(t["cy"])
    # 封面上 (X, Y) → 转回去 → 原图上的点：u = dX·cos + dY·sin，v = −dX·sin + dY·cos（顺时针转 rot 度的逆变换）
    data = (cs * rx, sn * rx, -(cx * cs + cy * sn) * rx + src.width / 2,
            -sn * ry, cs * ry, (cx * sn - cy * cs) * ry + src.height / 2)
    layer = src.convert("RGBA").transform((W, H), Image.AFFINE, data, resample=Image.BICUBIC, fillcolor=(0, 0, 0, 0))
    canvas.paste(layer, (0, 0), layer)
    return canvas


# ---------- 背景滤镜 ----------
# 每项 (名字, 最小, 最大, 不调时的值)。编辑器的滑块按这个画，页面算颜色矩阵的公式和 fx_matrix 一样
BGFX_KEYS = {
    "b": ("亮度", 0.5, 1.6, 1.0),
    "c": ("对比度", 0.5, 1.6, 1.0),
    "s": ("饱和度", 0.0, 2.0, 1.0),
    "t": ("色温", -1.0, 1.0, 0.0),
    "sep": ("怀旧", 0.0, 1.0, 0.0),
    "blur": ("虚化", 0.0, 30.0, 0.0),
}
# 一点就换的几种（写了的项，没写的是不调）；名字后面的 tip 是鼠标悬停的说明
BG_PRESETS = {
    "none": {"name": "原图", "tip": "不加滤镜"},
    "vivid": {"name": "鲜艳", "tip": "颜色更饱满、对比更强（直播画面偏灰时用）", "s": 1.45, "c": 1.1},
    "bright": {"name": "明亮", "tip": "整体提亮一点", "b": 1.15, "c": 1.05, "s": 1.1},
    "warm": {"name": "暖色", "tip": "偏黄偏红，温暖", "t": 0.6, "s": 1.1},
    "cool": {"name": "冷色", "tip": "偏蓝，清冷", "t": -0.6, "s": 1.05},
    "mono": {"name": "黑白", "tip": "去掉颜色、对比加强", "s": 0.0, "c": 1.2},
    "retro": {"name": "复古", "tip": "旧照片的黄褐色", "sep": 0.55, "c": 1.05, "b": 0.97},
    "fade": {"name": "褪色", "tip": "淡一点、灰一点，像胶片", "c": 0.82, "b": 1.06, "s": 0.8},
    "soft": {"name": "背景虚化", "tip": "背景糊掉，字更显眼", "blur": 8.0},
}
TEMP_K = 0.15  # 色温 1 = 红 ×1.15、蓝 ×0.85


def clean_bgfx(v) -> dict | None:
    """检查背景滤镜；只留不是默认值的项，都默认 = None（不加滤镜）。"""
    if not v:
        return None
    if not isinstance(v, dict):
        raise ValueError("背景滤镜的格式不对")
    out = {}
    for k, (name, lo, hi, dflt) in BGFX_KEYS.items():
        if k in v and v[k] is not None:
            x = round(_num(v[k], lo, hi, f"背景滤镜的{name}"), 3)
            if abs(x - dflt) > 1e-6:
                out[k] = x
    return out or None


def _mul(A: list[list[float]], B: list[list[float]]) -> list[list[float]]:
    return [[sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def fx_matrix(fx: dict | None) -> tuple | None:
    """背景滤镜的颜色几项合成一个 3×4 矩阵（Pillow convert 用的 12 个数，偏移按 0～255 算）；都不调返回 None。
    顺序：饱和度 → 怀旧 → 色温 → 亮度 → 对比度，中间不截断（编辑器 cover_edit.html 的 fxMatrix 同样的公式）。"""
    fx = fx or {}
    g = {k: float(fx.get(k, d[3])) for k, d in BGFX_KEYS.items()}
    if all(abs(g[k] - BGFX_KEYS[k][3]) < 1e-9 for k in ("b", "c", "s", "t", "sep")):
        return None
    M = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    o = [0.0, 0.0, 0.0]

    def step(A, a=(0.0, 0.0, 0.0)):
        nonlocal M, o
        M = _mul(A, M)
        o = [sum(A[i][k] * o[k] for k in range(3)) + a[i] for i in range(3)]

    s = g["s"]  # W3C Filter Effects 的 saturate
    step([[0.213 + 0.787 * s, 0.715 - 0.715 * s, 0.072 - 0.072 * s],
          [0.213 - 0.213 * s, 0.715 + 0.285 * s, 0.072 - 0.072 * s],
          [0.213 - 0.213 * s, 0.715 - 0.715 * s, 0.072 + 0.928 * s]])
    p = g["sep"]
    if p:
        S = [[0.393, 0.769, 0.189], [0.349, 0.686, 0.168], [0.272, 0.534, 0.131]]
        step([[(1 - p) * (i == j) + p * S[i][j] for j in range(3)] for i in range(3)])
    t = g["t"]
    step([[1 + TEMP_K * t, 0, 0], [0, 1, 0], [0, 0, 1 - TEMP_K * t]])
    b = g["b"]
    step([[b, 0, 0], [0, b, 0], [0, 0, b]])
    c = g["c"]
    step([[c, 0, 0], [0, c, 0], [0, 0, c]], (128 * (1 - c),) * 3)
    return (M[0][0], M[0][1], M[0][2], o[0], M[1][0], M[1][1], M[1][2], o[1], M[2][0], M[2][1], M[2][2], o[2])


def apply_bgfx(canvas: Image.Image, fx: dict | None) -> Image.Image:
    """背景滤镜：先调颜色（一个颜色矩阵），再虚化。返回新图（没加滤镜返回原图）。"""
    if not fx:
        return canvas
    m = fx_matrix(fx)
    if m:
        canvas = canvas.convert("RGB", m)
    r = float(fx.get("blur") or 0)
    if r > 0:
        canvas = canvas.filter(ImageFilter.GaussianBlur(r))
    return canvas


# ---------- 特效图层 ----------
# 每种：名字、说明、参数 [键, 名字, 最小, 最大, 步长, 默认]、颜色默认、不透明默认。编辑器按这份画滑块（接口给页面），改了这里两边都跟着变。
# 位置（cx / cy）是占封面宽 / 高的比例，编辑器里选中以后在画面上点 / 拖就挪过去。
FX_KINDS = {
    "focus": {"name": "集中线", "tip": "漫画里的集中线：四周往中间收的黑线，中间留一块空的放人（选中后在画面上点一下 / 拖动挪中心）",
              "params": [["cx", "中心左右", 0, 1, 0.01, 0.5], ["cy", "中心上下", 0, 1, 0.01, 0.5], ["r", "中间留空", 0.05, 1.2, 0.01, 0.55],
                         ["n", "密度", 30, 400, 1, 160], ["w", "粗细", 0.3, 3, 0.05, 1.0]],
              "color": "#000000", "opacity": 0.9, "seed": True},
    "speed": {"name": "速度线", "tip": "一道道往同一个方向划过的细线，表示很快、冲过去；中间可以留一条空的",
              "params": [["angle", "方向（度）", -90, 90, 1, 0], ["n", "密度", 20, 300, 1, 90], ["w", "粗细", 0.3, 3, 0.05, 1.0],
                         ["len", "长短", 0.1, 1, 0.01, 0.45], ["clear", "中间留空", 0, 0.9, 0.01, 0.35]],
              "color": "#FFFFFF", "opacity": 0.85, "seed": True},
    "rays": {"name": "放射光", "tip": "从一点往外一明一暗放射的光（像综艺的背景），中心附近淡掉（选中后在画面上点一下 / 拖动挪中心）",
             "params": [["cx", "中心左右", 0, 1, 0.01, 0.5], ["cy", "中心上下", 0, 1, 0.01, 0.5], ["n", "条数", 6, 48, 1, 16],
                        ["rot", "转一点", 0, 1, 0.01, 0], ["fade", "中心淡掉", 0, 1, 0.01, 0.35]],
             "color": "#FFFFFF", "opacity": 0.22, "seed": False},
    "vignette": {"name": "暗角", "tip": "四个角压暗（或者换成白色：四周发白），视线集中到中间",
                 "params": [["r", "从哪开始", 0.05, 0.95, 0.01, 0.45], ["soft", "过渡", 0.5, 4, 0.05, 1.6]],
                 "color": "#000000", "opacity": 0.7, "seed": False},
}
SS = 2  # 线条类先按 2 倍大画、再缩小（Pillow 画多边形没有抗锯齿）


def fx_defaults(kind: str) -> dict:
    d = FX_KINDS[kind]
    out = {"type": "fx", "kind": kind, **{p[0]: p[5] for p in d["params"]}, "color": d["color"], "opacity": d["opacity"]}
    if d["seed"]:
        out["seed"] = 1
    return out


def clean_fx(L: dict, i: int) -> dict:
    """检查一层特效（clean_layers 用），只留认识的参数；缺的用默认值。"""
    kind = L.get("kind")
    if kind not in FX_KINDS:
        raise ValueError(f"第 {i} 层的特效不认识（只有{'、'.join(d['name'] for d in FX_KINDS.values())}）")
    d = FX_KINDS[kind]
    out = {"type": "fx", "kind": kind}
    for k, name, lo, hi, _, dflt in d["params"]:
        out[k] = _num(L.get(k, dflt), lo, hi, f"第 {i} 层（{d['name']}）的{name}")
    out["color"] = _color(L.get("color") or d["color"], f"第 {i} 层（{d['name']}）的颜色")
    out["opacity"] = _num(L.get("opacity", d["opacity"]), 0, 1, f"第 {i} 层（{d['name']}）的不透明度")
    if d["seed"]:
        out["seed"] = int(_num(L.get("seed", 1), 0, 2 ** 31 - 1, f"第 {i} 层的随机数"))
    return out


def _focus(W: int, H: int, p: dict) -> Image.Image:
    rnd = random.Random(p.get("seed", 1))
    w2, h2 = W * SS, H * SS
    m = Image.new("L", (w2, h2), 0)
    d = ImageDraw.Draw(m)
    cx, cy = p["cx"] * w2, p["cy"] * h2
    far = math.hypot(max(cx, w2 - cx), max(cy, h2 - cy)) + 20 * SS  # 画到画面外面
    rx, ry = max(1.0, p["r"] * w2 / 2), max(1.0, p["r"] * h2 / 2)
    base = math.hypot(W, H) * SS * 0.0055 * p["w"]  # 外头那端的半宽
    n = int(p["n"])
    for i in range(n):
        a = (i + rnd.random() * 0.9) / n * 2 * math.pi
        ca, sa = math.cos(a), math.sin(a)
        re_ = 1 / math.sqrt((ca / rx) ** 2 + (sa / ry) ** 2)  # 这个方向上留空的椭圆边
        rin = re_ * (1 + rnd.random() ** 2 * 0.7)  # 线头参差不齐
        hw = base * (0.2 + rnd.random() ** 1.5)
        ox, oy = cx + ca * far, cy + sa * far
        d.polygon([(cx + ca * rin, cy + sa * rin), (ox - sa * hw, oy + ca * hw), (ox + sa * hw, oy - ca * hw)], fill=255)
    return m.reduce(SS)


def _speed(W: int, H: int, p: dict) -> Image.Image:
    rnd = random.Random(p.get("seed", 1))
    w2, h2 = W * SS, H * SS
    m = Image.new("L", (w2, h2), 0)
    d = ImageDraw.Draw(m)
    a = math.radians(p["angle"])
    ux, uy, vx, vy = math.cos(a), math.sin(a), -math.sin(a), math.cos(a)
    along = abs(w2 * ux) + abs(h2 * uy)  # 顺着线的方向画面有多长
    across = abs(w2 * vx) + abs(h2 * vy)  # 横过去有多宽
    gap = p["clear"] * across / 2
    base = H * SS * 0.003 * p["w"]
    cx, cy = w2 / 2, h2 / 2
    for _ in range(int(p["n"])):
        side = 1 if rnd.random() < 0.5 else -1
        off = side * (gap + rnd.random() * (across / 2 - gap))
        ln = along * p["len"] * (0.4 + rnd.random() * 0.9)
        at = (rnd.random() - 0.5) * (along + ln * 0.5)
        hw = base * (0.25 + rnd.random() ** 1.3 * 1.3)
        mx, my = cx + ux * at + vx * off, cy + uy * at + vy * off
        d.polygon([(mx - ux * ln / 2, my - uy * ln / 2), (mx + vx * hw, my + vy * hw),
                   (mx + ux * ln / 2, my + uy * ln / 2), (mx - vx * hw, my - vy * hw)], fill=255)
    return m.reduce(SS)


def _radial(W: int, H: int, cx: float, cy: float) -> np.ndarray:
    """每个像素离 (cx, cy) 多远（除以到最远那个角的距离，0～1）。"""
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    dist = np.hypot(xx + 0.5 - cx, yy + 0.5 - cy)
    return dist / max(1.0, math.hypot(max(cx, W - cx), max(cy, H - cy)))


def _rays(W: int, H: int, p: dict) -> Image.Image:
    w2, h2 = W * SS, H * SS
    m = Image.new("L", (w2, h2), 0)
    d = ImageDraw.Draw(m)
    cx, cy = p["cx"] * w2, p["cy"] * h2
    far = math.hypot(max(cx, w2 - cx), max(cy, h2 - cy)) + 20 * SS
    n = int(p["n"])
    step = 2 * math.pi / n
    for i in range(n):
        a0 = (i + p["rot"]) * step
        pts = [(cx, cy)] + [(cx + math.cos(a0 + step / 2 * j / 6) * far, cy + math.sin(a0 + step / 2 * j / 6) * far) for j in range(7)]
        d.polygon(pts, fill=255)
    m = m.reduce(SS)
    if p["fade"] > 0:  # 中心附近淡掉：离中心 fade（占到最远角的比例）以内从 0 渐渐到满
        k = np.clip(_radial(W, H, p["cx"] * W, p["cy"] * H) / p["fade"], 0, 1)
        m = Image.fromarray((np.asarray(m, dtype=np.float32) * (k * k * (3 - 2 * k))).astype(np.uint8))
    return m


def _vignette(W: int, H: int, p: dict) -> Image.Image:
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    nx, ny = (xx + 0.5 - W / 2) / (W / 2), (yy + 0.5 - H / 2) / (H / 2)
    dist = np.sqrt(nx * nx + ny * ny) / math.sqrt(2)  # 中心 0、四个角 1（按画面比例拉成椭圆）
    t = np.clip((dist - p["r"]) / max(1e-3, 1 - p["r"]), 0, 1) ** (1 / max(0.05, p["soft"]) * 1.6)
    return Image.fromarray((t * 255).astype(np.uint8))


_DRAW = {"focus": _focus, "speed": _speed, "rays": _rays, "vignette": _vignette}


@functools.lru_cache(maxsize=8)
def _fx_cached(W: int, H: int, spec: str) -> Image.Image:
    p = json.loads(spec)
    mask = _DRAW[p["kind"]](W, H, p)
    a = float(p["opacity"])
    if a < 1:
        mask = mask.point(lambda v: int(v * a + 0.5))
    rgb = tuple(int(p["color"][i:i + 2], 16) for i in (1, 3, 5))
    out = Image.new("RGBA", (W, H), (*rgb, 0))
    out.putalpha(mask)
    return out


def _spec(L: dict) -> str:
    keys = ["kind", "color", "opacity", "seed"] + [p[0] for p in FX_KINDS[L["kind"]]["params"]]
    return json.dumps({k: L[k] for k in keys if k in L}, sort_keys=True)


def fx_image(W: int, H: int, L: dict) -> Image.Image:
    """一层特效画成 W×H 的透明图（同样的参数记着最近 8 张，别改返回的图）。L 要先过 clean_fx。"""
    return _fx_cached(W, H, _spec(L))


def draw_fx(canvas: Image.Image, L: dict) -> None:
    im = fx_image(canvas.width, canvas.height, L)
    canvas.paste(im, (0, 0), im)


def fx_png(W: int, H: int, spec: dict) -> bytes:
    """编辑器要的那一层特效（接口 GET /api/cover/fx）：检查参数、画成 PNG。"""
    if not isinstance(spec, dict):
        raise ValueError("特效参数格式不对")
    L = clean_fx(spec, 1)
    buf = io.BytesIO()
    fx_image(W, H, L).save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def catalog() -> dict:
    """给编辑器页面的：特效有哪几种（参数滑块）、背景滤镜的几项和一点就换的几种、背景能缩放的范围。"""
    return {"fx": FX_KINDS, "bgfx": {k: {"name": v[0], "min": v[1], "max": v[2], "def": v[3]} for k, v in BGFX_KEYS.items()},
            "bg_presets": BG_PRESETS, "temp_k": TEMP_K, "k_range": K_RANGE}
