"""多段拼接：一个候选可以由几段组成，出片时段与段之间用转场接起来。

几段的来源：定稿时合并相邻同话题的候选并剪掉中间无关的部分、审核时手动剪掉一段、跨录播文件拼接
（录播姬断流重连后新开的文件）。候选里：

  parts       [{"s": 起, "e": 止}, ...]，按播出顺序；在别的录播文件里的段带 "rid"（那个文件的工作目录名）。
              没有 parts（或为 null）就是一段 [start, end]。start / end 始终是候选所在文件里那几段的总范围
  transition  {"type": xfade 转场名或 "none"（硬切）, "sec": 时长}；没写用配置里的 render.transition / transition_sec

时间轴：转场时前后两段重叠 T 秒，第 i 段在成片里从 out_i = 前面各段时长之和 − i·T 开始，成片总长 = 各段之和 − (n−1)·T。
字幕在重叠的正中间换：前一段的字幕显示到 out_{i+1} + T/2，后一段的从这里开始（Piece.lo / hi）。

无缝接上：录播姬「根据视频时间 / 文件大小自动分段」切开的前后两个文件中间没丢东西，
前一段一直到它那个文件的结尾、后一段从紧接着的下一个文件的开头开始的，这一处不加转场、两头不淡入淡出，直接接上（ffmpeg concat），
看着和没分段一样；这一处不重叠，成片时长不减。别的接口照旧按候选的转场。断流重连（中间丢了几秒到几十秒）的照旧用转场。
"""

from __future__ import annotations

import heapq
import json
from dataclasses import dataclass

from .session import Recording
from .transcript import covered, heard, in_range, is_noise, load_edited

# ffmpeg 9 xfade 支持的全部转场
XFADE = set("""
fade wipeleft wiperight wipeup wipedown slideleft slideright slideup slidedown circlecrop rectcrop distance
fadeblack fadewhite radial smoothleft smoothright smoothup smoothdown circleopen circleclose vertopen vertclose
horzopen horzclose dissolve pixelize diagtl diagtr diagbl diagbr hlslice hrslice vuslice vdslice hblur fadegrays
wipetl wipetr wipebl wipebr squeezeh squeezev zoomin fadefast fadeslow hlwind hrwind vuwind vdwind
coverleft coverright coverup coverdown revealleft revealright revealup revealdown
""".split())

# 审核界面里给的选项（其余的 xfade 名字写进配置或接口也认）
CHOICES = [
    ("fade", "叠化"), ("fadeblack", "闪黑"), ("fadewhite", "闪白"), ("dissolve", "溶解"), ("hblur", "模糊过渡"),
    ("smoothleft", "平滑左推"), ("slideleft", "左滑"), ("coverleft", "覆盖"), ("wipeleft", "擦除"),
    ("circleopen", "圆形展开"), ("radial", "径向扫过"), ("zoomin", "放大"), ("pixelize", "像素化"), ("none", "硬切"),
]

MIN_PART_SEC = 0.5
JOIN_GAP = 0.3  # 同一个文件里两段离得比这还近：算一段（不然出片时中间白多一个转场）。审核页面的 MERGE_GAP 是同一个数
# 无缝接上（录播姬自动分段）：前一个文件结束到后一个开始（按 XML 里带时区的开录时间 + 时长算）差不到 SEAM_GAP 秒算接着录的
# （断流重连：2026-11 data/work 里 23 处空了 4.7～28 秒，一处 −6.5 秒）；段的结尾离文件结尾、开头离文件开头不到 SEAM_EDGE 秒算到头了
SEAM_GAP = 3.0
SEAM_EDGE = 0.5

# 成片两头的音频淡入 / 淡出（秒）：剪点已经落在句间停顿里（transcript.lead_in / tail_out），再淡一下防爆音；
# 多段硬切（转场 none）时每段两头都淡，用转场的段之间由 acrossfade 接
FADE_IN, FADE_OUT = 0.05, 0.12
AFMT = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"


@dataclass
class Piece:
    rec: Recording
    s: float
    e: float
    out: float = 0.0  # 在成片里从第几秒开始
    lo: float = 0.0  # 这一段的字幕在成片里的显示范围
    hi: float = 0.0
    seam: bool = False  # 和前一段无缝接上（录播姬自动分段切开的，见 seamless）：不加转场、不淡入淡出

    @property
    def dur(self) -> float:
        return self.e - self.s


def parts_of(c: dict) -> list[dict]:
    return c.get("parts") or [{"s": float(c["start"]), "e": float(c["end"])}]


def transition_of(cfg: dict, c: dict) -> tuple[str, float]:
    t = c.get("transition") or {}
    kind = t.get("type") or cfg["render"]["transition"]
    if kind not in XFADE:
        return "none", 0.0
    return kind, max(float(t.get("sec", cfg["render"]["transition_sec"])), 0.0)


def open_part(rec: Recording, part: dict) -> Recording:
    """段所在的录播：没写 rid 或就是本文件 → rec；否则是同一个数据目录下的另一个工作目录。"""
    rid = part.get("rid")
    if not rid or rid == rec.id:
        return rec
    return Recording.from_work(rec.cfg, rec.work.parent / rid)


def file_start(rec: Recording) -> float:
    """录播文件开始录制的绝对时间（epoch 秒；XML 里带时区、带小数的 start_time，没有用文件名，stream.live_start）。"""
    from .stream import live_start

    try:
        return float(live_start(rec) or 0.0)
    except (OSError, ValueError, KeyError):
        return 0.0


def _room(rec: Recording) -> str:
    return str(rec.meta.get("record_info", {}).get("roomid") or rec.id.split("-")[0])


def contiguous(a: Recording, b: Recording) -> bool:
    """b 是紧接着 a 录的（录播姬按时长 / 大小自动分段切开的，中间没丢东西）：同一个房间，a 结束到 b 开始差不到 SEAM_GAP 秒。
    断流重连（中间丢了几秒到几十秒）不算。"""
    if a.id == b.id:
        return False
    try:
        if _room(a) != _room(b):
            return False
        ta, tb = file_start(a), file_start(b)
        if not (ta and tb):
            return False
        # a 中途缺过画面（录播姬和服务器断开重连、时间戳接平了）：a 的真实结束时间要加上缺的那些秒（dmtime.lost），
        # 不然自动分段接着录的被当成断流、多一个转场
        from .dmtime import lost

        gone, err = lost(a)
        return abs(tb - (ta + a.duration + gone)) <= SEAM_GAP + err
    except (OSError, ValueError, KeyError):
        return False


def seamless(a: Piece, b: Piece) -> bool:
    """前后两段能无缝接上：a 一直到它那个文件的结尾、b 从紧接着的下一个文件（contiguous）的开头开始。"""
    if a.rec.id == b.rec.id or b.s > SEAM_EDGE:
        return False
    try:
        return a.e >= a.rec.duration - SEAM_EDGE and contiguous(a.rec, b.rec)
    except (OSError, ValueError, KeyError):
        return False


def runs(pieces: list[Piece]) -> list[list[int]]:
    """无缝接上的几段归成一组（出片时先 concat 成一段，组和组之间再按候选的转场接）：[[0, 1], [2], ...]。"""
    out: list[list[int]] = []
    for i, p in enumerate(pieces):
        if i and p.seam:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def layout(rec: Recording, c: dict) -> tuple[list[Piece], str, float]:
    """候选的各段在成片里的位置。返回（各段, 转场名, 转场秒数）；只有一段、各段之间都无缝接上（seam）时转场是 none。
    无缝接上的那一处不重叠、不加转场（见模块说明），别的接口按候选的转场重叠 T 秒。"""
    parts = parts_of(c)
    kind, T = transition_of(rec.cfg, c)
    pieces = [Piece(open_part(rec, p), float(p["s"]), float(p["e"])) for p in parts]
    for i in range(1, len(pieces)):
        pieces[i].seam = seamless(pieces[i - 1], pieces[i])
    groups = runs(pieces)
    if len(groups) < 2:
        kind, T = "none", 0.0
    if T:  # 转场不能长过最短一段（无缝接上的几段算一段）的一半
        T = min(T, min(sum(pieces[i].dur for i in g) for g in groups) / 2)
    t = 0.0
    for i, pc in enumerate(pieces):
        t_in = T if i and not pc.seam else 0.0  # 和前一段重叠多少
        t_out = T if i < len(pieces) - 1 and not pieces[i + 1].seam else 0.0
        pc.out = t
        pc.lo = t + t_in / 2
        pc.hi = t + pc.dur - t_out / 2
        t += pc.dur - t_out
    return pieces, kind, T


def total(pieces: list[Piece]) -> float:
    return pieces[-1].out + pieces[-1].dur


def segments(pieces: list[Piece], context: str) -> list[dict]:
    """成片的字幕句子，时间换算到成片时间轴（从 0 开始）。

    句子保留完整时长（长句按字数分屏时时间才对），另带 lo / hi 表示这一段在成片里的显示范围，出字幕时再截。
    人工改过的字（transcript_edits.json）已叠加，删掉的句子不要；改过的句子、人工补的句子不再按幻觉规则过滤。
    src / rid：这句在哪个录播文件、文件里从第几秒开始（标题出处引用原话时标直播里的时间、找 AI 修正）。
    """
    out = []
    for p in pieces:
        if not p.rec.has("transcript.json"):  # 跟直播刚开、这个文件第一块转写还没出来：这一段先没有句子（出片前审核页面提示过转写没跟上）
            continue
        a, b = p.s + (p.lo - p.out), p.s + (p.hi - p.out)
        for s in in_range(load_edited(p.rec), a, b):
            if not heard(s, a, b):  # 剪点外的句子只露出一点点（半个字）：不上字幕，免得开头 / 结尾闪一下
                continue
            if s.get("deleted") or (not s.get("edited") and not s.get("added") and is_noise(s, context)):
                continue
            d = p.out - p.s
            x = {**s, "s": s["s"] + d, "e": s["e"] + d, "lo": p.lo, "hi": p.hi, "src": s["s"], "rid": p.rec.id}
            if s.get("w"):  # 逐字时间也换到成片时间轴（长句分屏按它算换屏的时间）
                x["w"] = [[a + d, b + d, t] for a, b, t in s["w"]]
            out.append(x)
    return out


def transcribed_sec(rec: Recording, c: dict) -> float:
    """片段里已经有转写的秒数（每段和它那个文件转写覆盖到的地方取交集）。跟直播时最新的几分钟、第一块还没转写出来的文件都还没有；
    0 = 整条都还没转写（直播中「切刚才的」切得早常这样）：起不了标题、出不了用审核过的字幕的草稿，成片照出（字幕版那段没字幕）。"""
    pieces, _, _ = layout(rec, c)
    return round(sum(max(0.0, min(p.e, covered(p.rec)) - p.s) for p in pieces), 3)


def validate(rec: Recording, parts: list[dict]) -> list[dict]:
    """审核界面提交的 parts：每段至少 MIN_PART_SEC 秒；同一文件里的段按时间先后、不重叠；第一段要在候选所在的文件里。
    返回整理后的 parts（rid 是本文件的去掉）。不合法抛 ValueError。"""
    if not parts:
        raise ValueError("至少要有一段")
    out, last_end = [], {}
    for p in parts:
        s, e = round(float(p["s"]), 3), round(float(p["e"]), 3)
        rid = p.get("rid") or rec.id
        end = _known_end(rec, rid)
        if end is not None and e > end:  # 结尾不超过那个录播文件的长度（不然 ffmpeg 读到的比记的短，后面的段、字幕都往前错）
            e = round(end, 3)
        if e - s < MIN_PART_SEC:
            raise ValueError(f"每段至少 {MIN_PART_SEC} 秒")
        if s < last_end.get(rid, -1.0):
            raise ValueError("同一个录播文件里的几段要按时间先后排、不能重叠")
        last_end[rid] = e
        out.append({"s": s, "e": e} if rid == rec.id else {"rid": rid, "s": s, "e": e})
    if out[0].get("rid"):
        raise ValueError("第一段要在候选所在的录播文件里")
    return out


def _known_end(rec: Recording, rid: str) -> float | None:
    """录完了的录播文件有多长（meta.json 里的）；正在录的（还在变长）、读不到的返回 None（不截）。"""
    try:
        r = open_part(rec, {"rid": rid})
        live = r.work / "live.json"
        if live.exists() and json.loads(live.read_text(encoding="utf-8")).get("status") != "done":
            return None
        return float(r.meta["duration"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def own_range(rec: Recording, parts: list[dict]) -> tuple[float, float]:
    """候选所在文件里那几段的总范围（候选的 start / end）。"""
    own = [p for p in parts if not p.get("rid") or p.get("rid") == rec.id]
    return own[0]["s"], max(p["e"] for p in own)


SLOT_MAX = 256  # 一个槽最多接几张（式子按时间二分，256 张也只套 8 层 if；ffmpeg 的式子最多套 100 层）


def by_time(items: list[dict], leaf) -> str:
    """一个槽里按时间排好、互不重叠的几段 → ffmpeg 式子：按 t 二分找到正在哪一段（套 log2(张数) 层 if，每一帧只比几次），
    再取这一段的 leaf(o)。"""
    def tree(lo: int, hi: int) -> str:
        if hi - lo == 1:
            return leaf(items[lo])
        mid = (lo + hi) // 2
        return f"if(lt(t,{float(items[mid]['at']):.3f}),{tree(lo, mid)},{tree(mid, hi)})"

    return tree(0, len(items))


def moving_slots(items: list[dict]) -> list[list[dict]]:
    """跟着弹幕走的图按时间分槽：按出来的时间排，放进第一个已经空出来（上一张走完了）、还没满 SLOT_MAX 张的槽，没有就开新槽。
    槽数 = 同一时刻最多有几张（满了的槽另开）。"""
    slots: list[list[dict]] = []
    free: list[tuple[float, int]] = []  # (这一槽最后一张走完的时间, 槽号)
    for o in sorted(items, key=lambda o: (float(o["at"]), float(o["until"]))):
        a = float(o["at"])
        i = None
        while free and free[0][0] <= a:
            _, j = heapq.heappop(free)
            if len(slots[j]) < SLOT_MAX:
                i = j
                break
        if i is None:
            slots.append([])
            i = len(slots) - 1
        slots[i].append(o)
        heapq.heappush(free, (float(o["until"]), i))
    return slots


def overlay_chain(overlays: list[dict], first: int, src: str, dst: str, fps: float) -> tuple[list[str], str]:
    """在成片上按时间贴几张图（SC 卡片，sc.overlays）：overlays = [{file, at, until, x, y}]，file 是相对 cwd 的 PNG。
    每张图单独一个输入（-loop 1 循环成 fps 帧的视频流、只到 until），淡入淡出 0.3 秒，enable 只在 [at, until] 里贴。
    first 是第一张图的输入序号；src → dst 是滤镜链的输入 / 输出标签。返回（输入参数, 滤镜链）。

    带 seq 的是弹幕版里跟着弹幕走的表情图：{seq, x, y, enable}，seq 是一个槽的
    ffconcat 图片清单（几张图按时间接起来，空隙放透明图），x / y / enable 是 ffmpeg 式子（by_time）。一个槽一个输入、一个 overlay：
    overlay 拿到一张图就一直用它，直到清单里的下一张，所以一张图只解一次。"""
    args: list[str] = []
    fc: list[str] = []
    labels: list[str] = []
    k = first
    for n, o in enumerate(o for o in overlays if "seq" not in o):
        a, b = float(o["at"]), float(o["until"])
        f = round(min(0.3, (b - a) / 4), 3)
        args += ["-loop", "1", "-framerate", f"{fps:g}", "-t", f"{b + 0.2:.3f}", "-i", o["file"]]
        fc.append(f"[{k}:v]format=rgba,fade=t=in:st={a:.3f}:d={f}:alpha=1,"
                  f"fade=t=out:st={b - f:.3f}:d={f}:alpha=1[sc{n}]")
        labels.append(f"[sc{n}]overlay=x={int(o['x'])}:y={int(o['y'])}:enable='between(t,{a:.3f},{b:.3f})'"
                      f":eof_action=pass")
        k += 1
    for n, o in enumerate(o for o in overlays if "seq" in o):
        args += ["-f", "concat", "-safe", "0", "-i", o["seq"]]
        fc.append(f"[{k}:v]format=rgba[sq{n}]")
        labels.append(f"[sq{n}]overlay=x='{o['x']}':y='{o['y']}':enable='{o['enable']}':eof_action=pass")
        k += 1
    cur = src
    for n, lab in enumerate(labels):
        out = dst if n == len(labels) - 1 else f"scv{n}"
        fc.append(f"[{cur}]{lab}[{out}]")
        cur = out
    if not labels:
        fc.append(f"[{src}]null[{dst}]")
    return args, ";".join(fc)


def burn_chain(burn: str | list[str | None] | None) -> str:
    """要压的 ASS 文件（相对 cwd）→ 滤镜链：几个文件按顺序一层层压（后面的在上面，字幕放最后）；没有就是 null。"""
    files = [f for f in (burn if isinstance(burn, list) else [burn]) if f]
    return ",".join(f"subtitles={f}" for f in files) or "null"


def fades(dur: float, head: bool = True, tail: bool = True) -> list[str]:
    """一段音频两头的淡入淡出滤镜（见 FADE_IN / FADE_OUT；段太短时按段长的四分之一）。"""
    out = []
    if head:
        out.append(f"afade=t=in:st=0:d={min(FADE_IN, dur / 4):.3f}")
    if tail:
        d = min(FADE_OUT, dur / 4)
        out.append(f"afade=t=out:st={max(0.0, dur - d):.3f}:d={d:.3f}")
    return out


def inputs(pieces: list[Piece]) -> list[str]:
    """每段单独一个输入（-ss 在 -i 前面，按索引跳到附近再精确解码），filter_graph / audio_chains 的第 i 个输入是第 i 段。"""
    args: list[str] = []
    for p in pieces:
        args += ["-ss", f"{p.s:.3f}", "-t", f"{p.dur:.3f}", "-i", str(p.rec.src)]
    return args


def audio_chains(pieces: list[Piece], kind: str, T: float, post: str = "", out: str = "a",
                 join: bool = True) -> list[str]:
    """各段音频统一格式、两头淡入淡出（[a0] [a1]……），再接起来（硬切 concat / 转场 acrossfade），post 是接好以后再加的滤镜
    （统一音量的 volume），输出 [out]。没有音轨的段补静音，不然接不上。join=False 只出各段的（filter_graph 硬切时
    音画用同一个 concat 接，每段按较长的那路补齐，音画不会越拼越错开）。"""
    n = len(pieces)
    chains = []
    hard = kind == "none" or n == 1
    for i, p in enumerate(pieces):
        nxt_seam = i < n - 1 and pieces[i + 1].seam  # 无缝接上的那一头不淡（不然分段处声音会低一下）
        if p.rec.meta.get("acodec"):
            fx = ",".join(["aresample=48000", AFMT, "asetpts=PTS-STARTPTS",
                           *fades(p.dur, head=i == 0 or (hard and not p.seam), tail=i == n - 1 or (hard and not nxt_seam))])
            chains.append(f"[{i}:a:0]{fx}[a{i}]")
        else:
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={p.dur:.3f},{AFMT}[a{i}]")
    if not join:
        return chains
    mid = "am" if post else out
    if n == 1:
        chains.append(f"[a0]anull[{mid}]")
    elif kind == "none":
        chains.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[{mid}]")
    else:
        labs = []
        for k, g in enumerate(runs(pieces)):  # 无缝接上的几段先接成一段，组和组之间交叉淡化
            if len(g) == 1:
                labs.append(f"a{g[0]}")
            else:
                chains.append("".join(f"[a{i}]" for i in g) + f"concat=n={len(g)}:v=0:a=1[ag{k}]")
                labs.append(f"ag{k}")
        chains.append("".join(f"[{x}]" for x in labs) + f"acrossfade=n={len(labs)}:d={T:.3f}[{mid}]")
    if post:
        chains.append(f"[am]{post}[{out}]")
    return chains


def filter_graph(pieces: list[Piece], kind: str, T: float, size: tuple[int, int], fps: float,
                 burn: str | list[str | None] | None, overlays: list[dict] | None = None,
                 audio_post: str = "", out: tuple[str, str] = ("v", "a")) -> tuple[list[str], str]:
    """多段拼接的 ffmpeg 输入参数和 filter_complex，输出 [v] [a]（out 换标签：后面还要接片尾时，outro.append）。

    每段单独一个输入（-ss 在 -i 前面，按索引跳到附近再精确解码）；统一帧率、尺寸、像素格式和时间基，
    xfade / acrossfade 才能接上。转场 none 时用 concat 硬切。字幕在拼好之后压，时间按成片算。
    overlays（SC 卡片 / 弹幕版的 SC 侧栏）在拼好之后、压字幕之前贴，字幕永远在最上面。
    burn 可以是几个 ASS（弹幕版：先压弹幕层、再压字幕），见 burn_chain。
    """
    w, h = size
    args = inputs(pieces)
    fc: list[str] = []
    for i in range(len(pieces)):
        fc.append(f"[{i}:v:0]setpts=PTS-STARTPTS,fps={fps:g},scale={w}:{h}:force_original_aspect_ratio=decrease,"
                  f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,settb=AVTB[v{i}]")
    n = len(pieces)
    fc += audio_chains(pieces, kind, T, join=False)
    mid = "am" if audio_post else out[1]
    if kind == "none" or n == 1:
        fc.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vc][{mid}]")
    else:
        vl, al = [], []
        groups = runs(pieces)
        for k, g in enumerate(groups):  # 无缝接上的几段（录播姬自动分段）先音画一起接成一段，组和组之间再加转场
            if len(g) == 1:
                vl.append(f"v{g[0]}")
                al.append(f"a{g[0]}")
            else:
                fc.append("".join(f"[v{i}][a{i}]" for i in g) + f"concat=n={len(g)}:v=1:a=1[gv{k}][ga{k}]")
                vl.append(f"gv{k}")
                al.append(f"ga{k}")
        last = vl[0]
        for k in range(1, len(groups)):
            lab = "vc" if k == len(groups) - 1 else f"x{k}"
            fc.append(f"[{last}][{vl[k]}]xfade=transition={kind}:duration={T:.3f}:offset={pieces[groups[k][0]].out:.3f}[{lab}]")
            last = lab
        fc.append("".join(f"[{x}]" for x in al) + f"acrossfade=n={len(al)}:d={T:.3f}[{mid}]")
    if audio_post:
        fc.append(f"[am]{audio_post}[{out[1]}]")
    last = "vc"
    if overlays:
        more, chain = overlay_chain(overlays, n, "vc", "vo", fps)
        args += more
        fc.append(chain)
        last = "vo"
    fc.append(f"[{last}]{burn_chain(burn)}[{out[0]}]")
    return args, ";".join(fc)
