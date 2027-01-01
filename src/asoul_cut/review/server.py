"""人工确认界面（本地 Web）：浏览候选、调整起止、剪掉一段、合并 / 拆分、改字幕、通过 / 驳回、选标题、出片；
还有设置页、运行状态页、风格页（看 / 改 / 上传选片和起标题的风格，styles.py）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from .. import categories, correct, cover, coverfx, cut, dmread, feedback, fonts, llm, media, modules, outage, overview, pipeline, prompts, render, roomlog, runtime, sc, speech, store, stream, styles, title, topics
from .. import setup as setupmod
from .. import stickers as stickermod
from .. import retx as retxmod
from .. import rush as rushmod
from .. import health, outro, proof, retime, subdraft
from .. import storage as storagemod
from ..asr import live_chunk_sec
from ..config import ROOT, resolve_path
from ..danmaku import Danmaku, live_events
from ..highlight import snapshot
from ..flv import audio_only
from ..session import BrokenFile, Recording, load_json
from ..transcript import added_segs, apply_edits, clean_lift, load_edit_doc, other_style, sub_lift, sub_outline, sub_size
from ..voiceprint import apply_lineup, lineup_of
from .fileresp import FileResponse  # 浏览器断开了就不再读文件（播录播原片时不然会把几十 GB 的录播空读到结尾）

STATIC = Path(__file__).parent / "index.html"
TIMELINE = Path(__file__).parent / "timeline.html"
SETUP = Path(__file__).parent / "setup.html"
STATUS = Path(__file__).parent / "status.html"
STYLES = Path(__file__).parent / "styles.html"
STORAGE = Path(__file__).parent / "storage.html"
FAQ = Path(__file__).with_name("faq.html")  # 常见问题和修法
STICKERS = Path(__file__).parent / "stickers.html"
COVER_EDIT = Path(__file__).parent / "cover_edit.html"
# 页面共用的样式和脚本：主题（ui/）、左侧导航
UI_FILES = {
    "theme.css": (Path(__file__).parents[1] / "ui" / "theme.css", "text/css"),
    "theme.js": (Path(__file__).parents[1] / "ui" / "theme.js", "text/javascript"),
    "icon.svg": (Path(__file__).parents[1] / "ui" / "icon.svg", "image/svg+xml"),
    "shell.js": (Path(__file__).parent / "shell.js", "text/javascript"),
    "stickerlib.js": (Path(__file__).parent / "stickerlib.js", "text/javascript"),  # 表情库页面和封面编辑器共用的分组、收藏
    "coverstyle.js": (Path(__file__).parent / "coverstyle.js", "text/javascript"),  # 审核页面和封面编辑器共用的封面字体列表、配色
}


# 录播原文件的类型 → (Content-Type, 审核页面怎么播)：flv / mpegts 用 mpegts.js，native 交给浏览器的 <video>；不认识的页面只放预览视频
MEDIA_TYPES = {
    ".flv": ("video/x-flv", "flv"), ".ts": ("video/mp2t", "mpegts"), ".m2ts": ("video/mp2t", "mpegts"),
    ".mp4": ("video/mp4", "native"), ".m4v": ("video/mp4", "native"), ".mov": ("video/quicktime", "native"),
    ".webm": ("video/webm", "native"), ".mkv": ("video/x-matroska", "native"),
}


_novideo: dict[str, bool] = {}


def no_video(src: Path) -> bool:
    """录播文件是不是只有声音。只看 .flv 开头 2 MB；
    开头够长、看得出来了才记住（刚开始录的文件下次再看）。"""
    key = str(src)
    if key in _novideo or src.suffix.lower() != ".flv":
        return _novideo.get(key, False)
    got = audio_only(src)
    if got or (src.exists() and src.stat().st_size > 2 << 20):
        _novideo[key] = got
    return got


MANUAL = ROOT / "docs" / "manual"  # 使用说明书（index.html + images/）


class KeysBody(BaseModel):
    volcengine: str = ""
    aliyun: str = ""
    site: str = ""  # cn 国内站 / intl 国际站（百炼）


class PathBody(BaseModel):
    path: str = ""
    port: int | None = None  # 录播姬接收端的端口（只有「录播姬」那一栏传）


class ScCardBody(BaseModel):
    # 成片里贴不贴 SC 卡片。key、group 都不给：「这段回应的」这一组全贴 / 全不贴（这一组单独勾过的清掉），null = 整条恢复默认
    # （一张都不贴）；group = "sent"：「这段时间发出的」这一组全贴 / 全不贴；
    # key 给了：只改这一条 SC，null = 这一条跟回这一组的设置
    on: bool | None = None
    key: str | None = None
    group: str | None = None


class ScManualBody(BaseModel):
    # 人认一条 SC 是在这条片段里念的（规则没对上的）：key 是 SC，rid 是哪个录播文件（不给 = 候选自己的），
    # read 是那个文件里开始念的秒数（null = 去掉认过的）。认了不等于贴卡片，要贴另外勾
    key: str
    rid: str | None = None
    read: float | None = None


class ScMosaicBody(BaseModel):
    # SC 卡片的头像和名字打不打码（内容不打）。key 不给：整条全打 / 全不打（单独设过的清掉），null = 恢复默认（不打）；
    # key 给了：只改这一条 SC，null = 这一条跟回整条的设置
    on: bool | None = None
    key: str | None = None


class CoverBody(BaseModel):
    # 换封面画面（pick：第几张候选画面，从 0 数）/ 换成传过的自己的背景图（bg：文件名，fit：fill 铺满 / contain 整张放进去；
    # bg = "" 换回候选画面）/ 按这个封面字重画（text，"" = 封面上不带字）；都不给 = 原样重画
    pick: int | None = None
    text: str | None = None
    bg: str | None = None
    fit: str | None = None


class CoverEditBody(BaseModel):
    # 封面编辑器存的：图层（格式见 cover.py「图层」那一节）、压暗、用第几张候选画面；
    # bg：用传过的哪张自己的背景图（"" = 用候选画面，不给 = 照现在的），fit：它的铺法
    layers: list
    shade: str | None = None
    pick: int | None = None
    bg: str | None = None
    fit: str | None = None
    bgt: dict | None = None
    bgfx: dict | None = None


class FontFavBody(BaseModel):
    # 收藏 / 取消收藏一个字体（fonts.py 的编号）
    key: str
    on: bool = True


class LayoutBody(BaseModel):
    layout: str | None = None  # 封面样式：""（大字）/ "quote"（摞原话）/ null（跟随设置里的默认）


class CoverRestoreBody(BaseModel):
    id: str  # 封面历史里的哪一版（cover.history 给的 id）


class TypoBody(BaseModel):
    # 封面字的字体（fonts.py 的编号）/ 字号倍数 / 配色（cover.PALETTES）：写了哪项改哪项，null = 这一项恢复默认
    font: str | None = None
    scale: float | None = None
    palette: str | None = None


class StickerAct(BaseModel):
    # 表情库：delete / move（paths → group）/ rename（paths[0] → name）/ mkdir / rename_group（group → name）/ drop_group
    # / pin（收藏一套：key = 「lib:组名」或「meme:账号/系列」，on = 收藏 / 取消）
    action: str
    paths: list[str] = []
    group: str = ""
    name: str = ""
    key: str = ""
    on: bool = True


class DmCardBody(BaseModel):
    # 成片里贴不贴念到的弹幕的气泡（整条一起）：true / false，null = 恢复默认（dmread.card，默认不贴）
    on: bool | None = None


class RetimeBody(BaseModel):
    act: str  # follow = 跟着字幕挪，keep = 不挪（retime.answer）


class CategoryBody(BaseModel):
    category: str | None = None  # categories.CATEGORIES 里的；None = 恢复自动（模型 / 规则定的）
    sub: str | None = None  # 歌舞的小标签：唱 / 跳；空 = 不分


class NotesBody(BaseModel):
    """这一条的说明文字（notes.py）：[{rid?, s, e, text, pos}]，s / e 是录播文件里的秒数；整个换掉，空列表 = 不要了。"""
    notes: list


class DmOptsBody(BaseModel):
    """这一条出弹幕版用的设置（danmaku_render.OPT_KEYS 里的几项，只传要改的）；null = 恢复默认（设置页里的）。
    时间偏移（offset）例外：改的是这场直播共用的（本场的偏移），offset = null 是这一条跟本场，见 dm_opts 接口。"""
    opts: dict | None = None


class DmOffsetBody(BaseModel):
    """这场直播的弹幕时间偏移（秒，正数推后）；null = 这场不单独设了，回到设置页的全局值。"""
    offset: float | None = None


class DanmakuSetBody(BaseModel):
    """设置页：弹幕版的默认设置（danmaku_render.OPT_KEYS 那几项）。"""
    opts: dict


class ColorsSetBody(BaseModel):
    """设置页：字幕样式名 → 描边色（"#RRGGBB"，null = 恢复默认）。"""
    colors: dict[str, str | None]


class EncoderSetBody(BaseModel):
    """设置页：出片编码（auto / libx264 / h264_nvenc / h264_amf / h264_qsv，encoder.CHOICES）。"""
    codec: str


class NotifyBody(BaseModel):
    """设置页：通知（飞书 / 企业微信 / 钉钉群机器人）。不传的项不改。"""
    webhooks: list[str] | None = None
    secret: str | None = None
    events: list[str] | None = None
    min_free_gb: float | None = None


class CollectionBody(BaseModel):
    """做成合集：这场直播里的几条候选（rid/cid），按播出顺序拼成一条。"""
    keys: list[str]
    title: str = ""


class SubTimingBody(BaseModel):
    """设置页：字幕每句说完多停几秒（0～2）。"""
    lead_out: float


class SubLookBody(BaseModel):
    """设置页：字幕的字体（字体编号，"" = 默认）、字号（1080p 横屏时的像素）、描边粗细、往上抬多少（画面高的百分之几）；给了哪项改哪项。"""
    font: str | None = None
    size: float | None = None
    outline: float | None = None
    lift: float | None = None


class PreviewBody(BaseModel):
    """设置页第 6 步「审核页面的预览」。"""
    fps: int = 30
    threads: int = 4
    low: bool = True
    hwaccel: str = ""


class FinishDefaultsBody(BaseModel):
    """设置页「出片默认」：不写的项不改。"""
    subs: bool | None = None
    danmaku: bool | None = None
    sc: bool | None = None
    shade: str | None = None  # 封面压暗：none / bottom / top / auto（cover.GLOBAL_SHADES）
    title_form: str | None = None  # 没选过标题时默认用哪种写法（title.FORMS）
    cover_form: str | None = None  # 没改过封面字时大字封面默认用哪种写法（title.COVER_FORMS）
    outro: str | None = None  # 片尾：片尾文件夹里的文件名，"" = 不加（[render] outro）


class OnBody(BaseModel):
    """开 / 关一项（设置页的统一音量、字幕草稿，审核页面的「这场标完了」）。"""
    on: bool


class DescPartsBody(BaseModel):
    parts: list[str]


class DraftBody(BaseModel):
    """审核页面「字幕草稿」那一行：这条用哪个来源出草稿（subdraft.SOURCES：review 审核过的字幕 / asr 重新送火山识别），
    force：重新识别时不用缓存的识别结果、再送一次。"""
    source: str
    force: bool = False


class EncoderTestBody(BaseModel):
    """设置页「检测」：只试这一个显卡编码；不给 = 这台电脑有显卡的那几种都试。"""
    codec: str | None = None


class PrepareBody(BaseModel):
    path: str  # 录播 FLV 的完整路径
    style: str | None = None  # 这一场用的风格；None / "" = 之前选过的或设置里的默认
    clip: bool = False  # 已经剪好的片段：只出字幕和说话人，不分话题、不选片（pipeline.prepare 的 clip）
    ai: bool = True     # False = 整场录播不用 AI 挑片段：只转写、认说话人，片段自己切


class RetxBody(BaseModel):
    reselect: bool = False  # 转完重新选片（候选都没人审核过、动过时才重选）
    part: bool = False      # 跟直播中只重转已经转完的部分（retx.run_part），后面的照常跟


class StyleBody(BaseModel):
    name: str
    old_name: str = ""  # 改名前的名字（新建时空着）
    note: str = ""
    highlight_prompt: str = ""
    highlight: str = ""
    title_prompt: str = ""
    title: str = ""
    boundary: str = ""
    hotwords: list[str] | str = []


class StyleRef(BaseModel):
    key: str = ""
    name: str = ""  # 复制成什么名字（copy）、删哪个（delete）、传哪个（upload）
    note: str = ""  # 上传时这一版的说明


class Patch(BaseModel):
    status: str | None = None
    start: float | None = None
    end: float | None = None
    chosen_title: str | None = None
    cover_text: str | None = None
    desc: str | None = None
    skip_source: bool | None = None  # true = 人确认过这条不写标题出处，false = 恢复检查
    note: str | None = None
    sub_style: str | None = None
    parts: list[dict] | None = None  # 多段：[{"s", "e", "rid"?}]，只剩一段时回到普通候选
    transition: dict | None = None  # {"type", "sec"}
    reject_reason: str | None = None  # 驳回原因（feedback.REASONS 的代码；"" = 不写），只有驳回的候选留着
    # 持续切（出点跟着直播走）的候选：false = 人自己改了出点，不跟了、出点用这次给的；不写 = 改的是别的（入点、剪掉一段），出点照旧归服务器延
    live_follow: bool | None = None
    # 出片那一行三个开关这一条单独选的：{subs?, danmaku?, sc?}，true / false = 单独选，null = 回到跟全局（render.finish_choice）
    finish_opts: dict | None = None
    # 字幕往上抬画面高的百分之几（0～75）这一条单独调的；null = 回到跟全局（[subtitle] lift，transcript.sub_lift）
    sub_lift: float | None = None
    # 片尾这一条单独选的：片尾文件夹里的文件名，"" = 这一条不加，null = 回到跟全局（[render] outro，outro.choice）
    outro: str | None = None


class MergeBody(BaseModel):
    key: str  # 要并进来的后一条候选：rid/cid
    keep_gap: bool = False  # 话题隔了一段又接上：中间那段不要（各段照旧分开）；不写 = 接成一段（并入下一条）


class EditBody(BaseModel):
    s: float  # 原句开始时间
    orig: str  # 原文（转写里的）
    text: str | None = None
    deleted: bool | None = None
    member: str | None = None  # 这句单独标的说话人："" = 不标，"auto" = 去掉单句标注


class LabelBody(BaseModel):
    items: list[dict]  # 要标的句子：转写里的 {s, orig}，人工补的 {line: 编号}
    member: str  # 成员；"" = 不标，"auto" = 去掉单句标注


class ProofBody(BaseModel):
    items: list[dict]  # 要校对的句子：转写里的 {s, orig}，人工补的 / 拆并过的 {line: 编号}
    what: list[str] = ["pron"]  # 查什么：pron 他 / 她 / 它，typo 错字漏字
    cid: str | None = None  # 在哪条候选里点的（只为了把用量记在它名下）


class ProofModelBody(BaseModel):
    """设置页第 9 步：AI 校对用哪个模型（[models] 里的名字），"" = 清掉、不用了。"""
    model: str


class ProofNoBody(BaseModel):
    s: float | None = None  # 转写里的句子：原句开始时间 + 原文
    orig: str | None = None
    line: str | None = None  # 人工补的 / 拆并过的句子：编号
    t: str  # 不要的那条建议（建议改成的整句）


class LineBody(BaseModel):
    s: float | None = None  # 文件里的秒数
    e: float | None = None
    text: str | None = None  # 改的时候清空 = 删掉这句
    member: str | None = None  # "auto" = 不单独标
    deleted: bool | None = None  # 替掉原句的句子（拆开 / 合并 / 改过起止的）：true 删掉（只标记）、false 恢复


class LineRef(BaseModel):
    """字幕时间轴指一句：转写里的 {s, orig}，或者补的 / 替过原句的 {line: 编号}。"""
    s: float | None = None
    orig: str | None = None
    line: str | None = None

    def item(self) -> dict:
        if self.line:
            return {"line": self.line}
        if self.s is None or self.orig is None:
            raise HTTPException(400, "要指明是哪一句（s + orig，或者 line）")
        return {"s": self.s, "orig": self.orig}


class TimesBody(BaseModel):
    item: LineRef
    s: float
    e: float


class SplitBody(BaseModel):
    item: LineRef
    at_char: int | None = None  # 拆在文字的第几个字符前面（改字框里的光标）
    at_time: float | None = None  # 或者按时间（播放位置），对到最近的字缝


class JoinBody(BaseModel):
    a: LineRef
    b: LineRef


class RestoreBody(BaseModel):
    item: LineRef


class SpeakerBody(BaseModel):
    spk: str  # 说话人编号（「块起点秒:编号」）
    member: str  # 成员；"" = 不标，"auto" = 去掉整批标注


class LineupBody(BaseModel):
    members: list[str]  # 本场成员；空 = 去掉，声纹在库里所有成员里认


class TopicMark(BaseModel):
    start: float  # 话题开始时间（文件内秒）
    verdict: str | None = None  # store.VERDICTS 里的，空 = 撤销
    note: str = ""
    title: str = ""
    fix_start: float | None = None  # 人听出来的分界应该在哪（文件内秒）


class SplitMark(BaseModel):
    t: float


class CheckBody(BaseModel):
    title: str = ""
    desc: str = ""


class NewCand(BaseModel):
    start: float
    end: float
    title: str = "手动添加"


class NewSpan(BaseModel):  # 新建片段，时间是开播后的（可以跨几个录播文件）
    start: float
    end: float
    title: str = "手动添加"


class LiveCut(BaseModel):
    back: float = 60.0  # 从正在录到的地方往前切多少秒
    title: str = ""


class LiveFollow(BaseModel):
    on: bool  # true = 持续切（出点跟着直播走），false = 停在现在录到的地方


class PlayerReport(BaseModel):
    """审核页面报告浏览器播不播得了原片（后台要不要整场补预览看它）。"""
    rid: str = ""  # 哪个录播文件
    ok: bool | None = None  # 原片播起来了 / 播不了（换成了预览视频）
    why: str = ""  # 播不了的原因（mpegts 的报错）
    prefer: str | None = None  # 人选的播放器：src 原片 / preview 预览视频


class OutageBody(BaseModel):
    provider: str


class TaskAct(BaseModel):
    src: str
    key: str  # 任务 key；跟随直播是工作目录名
    action: str  # first / cancel / pause / resume；跟随直播还有 adopt / skip（同一场之前录好的文件补不补）


class QuitBody(BaseModel):
    """退出程序：now 马上退（正在做的停在半截）；current 等正在做的做完（排着的取消）；all 排着的也做完再退。"""
    mode: str = "now"


class CleanBody(BaseModel):
    ids: list[str]  # 场次（写其中任意一个录播文件的编号）
    kinds: list[str]  # previews / clips / audio（storage.KINDS）
    missing_src: bool = False  # 录播文件已经不在的场次也清（清了就没法重新生成）
    dry_run: bool = False  # 只算会清多少，不删


class TrashBody(BaseModel):
    ids: list[str]  # 删除整场：场次（写其中任意一个录播文件的编号；没有 meta.json 的目录写目录名）
    dry_run: bool = False


class TrashKeys(BaseModel):
    keys: list[str] = []  # 回收站里的哪几份（storage.trash_list 的 key）
    all: bool = False  # 彻底删除：整个回收站


class FillBody(BaseModel):
    dry_run: bool = False  # 只列会处理哪几个，不排队


# 打开一场时后台补预览（ensure_previews）。测试里关掉（tests/conftest.py）：不然每个调 /api/streams 的用例都会在后台对假录播跑 ffmpeg
AUTO_PREVIEW = True
# 持续切：录播文件不再变长以后再等多久就不跟了。接收端记了下播的等这么久；没记的再加上 review.merge_gap_sec（同一场断流重连最晚这么久接上，
# 接上了就接到新文件里接着跟）。跟直播的任务暂停着收不了尾时 live.json 一直是 running，靠它停下
FOLLOW_IDLE_SEC = 60.0


class Closing(RuntimeError):
    """正在优雅退出（等正在做的做完就关掉程序）时不接新任务；接口回 409。"""


# 一场里没处理的录播文件（stream.Part.state）哪几种能在审核页面一键「处理」：没处理过的、处理了没出候选的（还在录、正在跟的不算）
FILLABLE = ("raw", "partial")
EXIT_WHY = "退出前取消了"  # 优雅退出时取消排着的任务写的那句话


def reveal_file(path: Path) -> None:
    """在这台电脑的文件管理器里选中这个文件（是文件夹就打开它）。测试里换成假的。"""
    path = path.resolve()
    if os.name == "nt":
        subprocess.Popen(f'explorer /select,"{path}"' if path.is_file() else f'explorer "{path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)] if path.is_file() else ["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent if path.is_file() else path)])


class Jobs:
    """任务队列：一个接一个做。src 是运行日志里的来源（出片 / 处理录播 / 预览）：
    任务里 print 的东西和 job["log"] 新增的每行都记进运行日志，带上任务 key（log(s, level) 能指定级别，不给就按字猜）。
    排着的能在「运行状态」页取消、挪到最前面（act）；开始了的不打断（渲染做到一半停下会留半截），做完才停。
    closing 不是空的（正在优雅退出）时 submit 不接新任务，抛 Closing（内容就是给人看的原因）。"""

    def __init__(self, src: str = "审核页面", on_error=None):
        """on_error(job, 异常)：任务出错时调（云端服务没钱 / 失败的记进 outage，见 create_app 的 job_failed）。"""
        self.src = src
        self.on_error = on_error
        self.closing = ""
        self.q = runtime.TaskQueue()
        self.fns: dict[str, object] = {}
        self.jobs: dict[str, dict] = {}
        self.running = 0
        threading.Thread(target=self._worker, daemon=True).start()

    def submit(self, key: str, fn, redo: dict | None = None, what: str = "") -> dict:
        """redo：这个任务再做一次要的参数（云端服务出问题、人点「继续」时照着补做）；what：给人看的这是在做什么。"""
        with self.q.cv:
            job = self.jobs.get(key)
            if job and job["state"] in ("queued", "running"):
                return job
            if self.closing:
                raise Closing(self.closing)
            job = {"key": key, "state": "queued", "log": [], "created": time.time(),
                   **({"redo": redo} if redo else {}), **({"what": what} if what else {})}
            self.jobs[key] = job
            self.fns[key] = fn
            self.q.put(job)
        return job

    def ahead(self, job: dict) -> int:
        """排着的前面还有几个（排在它前面的 + 正在做的）。"""
        with self.q.cv:
            i = self.q.index(job)
            return (i if i >= 0 else len(self.q.items)) + self.running

    def act(self, key: str, action: str, why: str = "在「运行状态」里取消了") -> str:
        """运行状态页上的按钮：cancel 取消排着的、first 挪到最前面。
        做不了 raise（LookupError 没有这个任务，ValueError 现在不能这么做）。
        why：取消时记进任务日志和运行日志的那句话（优雅退出时取消排着的写「退出前取消了」）。"""
        with self.q.cv:
            job = self.jobs.get(key)
            if job is None:
                raise LookupError("没有这个任务（可能已经做完了）")
            if action not in ("cancel", "first"):
                raise ValueError("只有跟随直播能暂停；出片、处理录播开始了就做完才停")
            if job["state"] != "queued" or self.q.index(job) < 0:
                raise ValueError("已经开始做了，停不下来，等它做完" if job["state"] == "running" else "它已经不在排队了")
            if action == "first":
                self.q.first(job)
                return "挪到最前面了：正在做的那个做完就轮到它"
            self.q.remove(job)
            self.fns.pop(key, None)
            job.update(state="cancelled", ended=time.time())
            job["log"].append(why)
        runtime.LOG.add(f"{why}（还没开始做）", self.src, key=key)
        return "取消了，这个任务不做了"

    def _take(self, j: dict) -> None:
        j.update(state="running", started=time.time())
        self.running = 1

    def _worker(self):
        runtime.set_source(self.src)
        while True:
            job = self.q.get(on_take=self._take)
            if job is None:
                return
            fn = self.fns.pop(job["key"])
            runtime.set_source(self.src, job["key"])

            def log(s, level=None, job=job):
                job["log"].append(s)
                runtime.LOG.add(s, self.src, level, key=job["key"])

            bound = runtime.bind_job(job)  # 里面 runtime.progress 报的「现在在哪一步」记进这个任务（job["now"]）
            try:
                self._run(job, fn, log)
            finally:
                runtime.unbind_job(bound)
                with self.q.cv:
                    self.running = 0
            job["ended"] = time.time()
            runtime.set_source(self.src)

    def _run(self, job: dict, fn, log) -> None:
        try:
            fn(log)
            job["state"] = "done"
        except Exception as e:  # noqa: BLE001 — 错误要回显到界面
            job["state"] = "error"
            job["log"].append(f"{e}")
            hit = outage.of_exc(e)
            if hit:  # 云端服务没钱 / 失败：页面上说清楚是哪家、怎么办
                job["outage"] = {"provider": hit["provider"], "kind": hit["kind"],
                                 "label": f"{outage.service(hit['provider'])}{outage.KINDS[hit['kind']]}"}
            if self.on_error:
                try:
                    self.on_error(job, e)
                except Exception:  # noqa: BLE001 — 记 outage 出错不能把队列带崩
                    traceback.print_exc()
            runtime.LOG.add(f"{e}", self.src, "err", job["key"])
            traceback.print_exc()


class TagsBody(BaseModel):
    """这条片段的标签，空 = 恢复 AI 给的。"""
    tags: list[str] = []


class RedoBody(BaseModel):
    """只重转这几段：[[起, 止], …]，这个录播文件的秒数。"""
    ranges: list[list[float]] = []


def create_app(cfg: dict, hook_svc=None) -> FastAPI:
    """hook_svc：同一个进程里的录播姬接收端（hook.Service，asoul-cut start 时传进来）；None 时「运行状态」去问接收端的端口。"""
    app = FastAPI(title="asoul-cut review")
    app.add_middleware(runtime.SourceMiddleware, src="审核页面")  # 网页请求里 print 的东西记成「审核页面」

    @app.middleware("http")
    async def same_site_only(request: Request, call_next):
        """会改东西的请求只认审核界面自己的页面发的：别的网站里藏个表单或 fetch
        也能往 127.0.0.1 发 POST（浏览器不拦这种简单请求），按 Origin / Sec-Fetch-Site 挡掉。命令行、测试不带这两个头，照常。"""
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            cross = origin is not None and urlparse(origin).netloc != request.headers.get("host")
            if cross or request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
                return JSONResponse({"detail": "只能在切片工具自己的页面上操作"}, status_code=403)
        return await call_next(request)

    from .. import webauth

    # 最外面一层（后加的在外面）：别的电脑 / 手机先输访问密码，没设访问密码的一律挡掉；这台电脑自己照旧（webauth.py）
    app.add_middleware(webauth.Guard, cfg=cfg, name="切片工具")
    root = resolve_path(cfg["paths"]["work_dir"])
    def job_failed(job: dict, e: BaseException) -> None:
        """出片 / 处理录播的任务出错：云端服务没钱 / 失败的记进 outage（带再做一次要的参数 redo），
        运行状态页提醒，点「继续」时照着补做。别的错照旧只在任务里显示。"""
        hit = outage.of_exc(e)
        if not hit:
            return
        redo = job.get("redo") or {}
        outage.report(cfg, hit["provider"], hit["kind"], hit["message"], model=hit["model"],
                      affected={"key": job["key"], "type": redo.get("type", "job"), "what": job.get("what") or job["key"],
                                **({"redo": redo} if redo else {})})

    jobs = Jobs("出片", on_error=job_failed)
    preps = Jobs("处理录播", on_error=job_failed)  # 处理整场录播（转写 + 定位，几分钟）单独一个队列：不挡住渲染
    # 候选的低清预览：跟直播收尾时不再做（会挡住排队的下一场），打开这场时在这里后台按条补，单独一个队列不挡出片
    previews = Jobs("预览")
    cache: dict[str, tuple[float, object]] = {}
    # 直播中整场的弹幕热度（大场二十几万条弹幕算一次约 1 秒）：点一条片段要用好几次，几秒里不重复算
    DM_LIVE_SEC = 5.0
    dm_live: dict[str, tuple[float, object]] = {}
    dm_lock = threading.Lock()

    def rec(rid: str) -> Recording:
        d = root / rid
        if not (d / "meta.json").exists():
            raise HTTPException(404, f"没有 {rid}")
        return Recording.from_work(cfg, d)

    def cached(rid: str, name: str, loader):
        """按文件修改时间缓存转写 / 弹幕，避免每次请求都重新解析。"""
        r = rec(rid)
        if name == "segs":
            f = r.p("transcript.json")
        else:
            f = r.p("danmaku.json")
            if not f.exists():  # 实时模式收尾前还没有 danmaku.json，看录播姬正在写的 XML
                f = r.src.with_suffix(".xml")
        key = f"{rid}:{name}"
        st = f.stat()
        if name == "dm" and f.suffix == ".xml":
            with dm_lock:  # 还在录：弹幕一直在变，几个请求一起来时只算一遍，几秒里接着用刚算的
                got = dm_live.get(rid)
                if not got or time.time() - got[0] > DM_LIVE_SEC:
                    dm = loader(r)
                    got = dm_live[rid] = (time.time(), dm)  # 从算完开始数
                return got[1]
        if name == "dm":
            dm_live.pop(rid, None)  # 录完、有 danmaku.json 了：直播中算的那份不要了
        # 录制中的文件 NTFS 不一定及时更新修改时间，大小一起比
        stamp = (st.st_mtime, st.st_size)
        if name == "dm":  # 弹幕按画面换算的分段（dmsync 量好的 dm_steps.json）改了也重新读
            try:
                ds = (r.work / "dm_steps.json").stat()
                stamp += (ds.st_mtime_ns, ds.st_size)
            except OSError:
                pass
        if key not in cache or cache[key][0] != stamp:
            cache[key] = (stamp, loader(r))
        return cache[key][1]

    speech_cache: dict[str, tuple] = {}

    def speech_index(r: Recording) -> speech.Index | None:
        """这个文件每句是谁说的（speech.Index，算说话占比用）：叠了人工改字、标的说话人、本场成员，
        按 transcript.json / transcript_edits.json 的修改时间和本场成员缓存。还没有转写（或正好在写、读不出来）返回 None。"""
        if not r.has("transcript.json"):
            return None

        def stamp(f: Path):
            try:
                st = f.stat()
            except OSError:
                return None
            return st.st_mtime_ns, st.st_size

        lu = lineup_of(r)
        key = (stamp(r.p("transcript.json")), stamp(r.work / "transcript_edits.json"), tuple(lu))
        hit = speech_cache.get(r.id)
        if hit and hit[0] == key:
            return hit[1]
        try:
            tr = cached(r.id, "segs", lambda x: load_json(x.p("transcript.json")))
            doc = load_edit_doc(r)
        except (OSError, ValueError):
            return hit[1] if hit else None
        segs = apply_edits(apply_lineup(tr["segments"], tr.get("speakers"), lu, cfg),
                           doc.get("edits", []), doc.get("speakers"), added_segs(doc.get("added")))
        ix = speech.Index(segs, speech.members_of(cfg), lu[0] if len(lu) == 1 else None)
        speech_cache[r.id] = (key, ix)
        return ix

    def load_dm(r: Recording) -> Danmaku:
        if r.has("danmaku.json"):
            return Danmaku.load(r)
        # 实时模式：增量读录播姬正在写的 XML（每次只读新增部分），时长取到最新一条弹幕
        events = live_events(r.src.with_suffix(".xml"))[0]
        from ..dmtime import fix_events

        events = fix_events(r, events)  # 录播中途缺过画面：按断点换成画面时间
        return Danmaku(events, max([r.meta["duration"]] + [e["t"] for e in events[-1:]]), cfg, rec=r)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return STATIC.read_text(encoding="utf-8")

    @app.get("/ui/{name}")
    def ui_file(name: str):
        if name not in UI_FILES:
            raise HTTPException(404)
        f, media = UI_FILES[name]
        return FileResponse(f, media_type=media, headers={"Cache-Control": "no-cache"})

    # ---------- 看直播（单独的进程 asoul-cut watch，点了才起来、单独一个命令行窗口；左边导航「看直播」从这里跳过去） ----------

    @app.get("/watch")
    def watch_page(request: Request):
        from .. import watch

        if watch.probe(cfg, ttl=0) is not None:
            return RedirectResponse(webauth.sibling(request.scope, cfg["watch"]["port"], watch.url(cfg)) + "/")
        rd = cfg["hook"].get("recorder_dir")
        tip = ("在这里看正在录的直播，不用再开 B 站网页：读的是录播目录里正在写的文件，不从 B 站再拉一份流、不影响录制和切片；"
               "比录到的晚两三秒；最近录的文件（断流分成的几个）一个个列着，选哪个看哪个、能往回拖。")
        return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>看直播</title>
<script src="/ui/theme.js"></script><link rel="stylesheet" href="/ui/theme.css"><script src="/ui/shell.js"></script></head>
<body><div class="shell"><nav class="rail" id="rail" data-page="watch"></nav><main style="max-width:680px;margin:48px auto;padding:0 20px;line-height:1.8">
<h2>看直播</h2><p>{tip}</p>
<p class="dim">看直播是单独的一个服务，平时不开、不占资源；点下面的按钮启动，单独一个命令行窗口，
关掉它 = 停止看直播（双击 start_watch.cmd 也一样），看直播页面上也能停。</p>
{"" if rd else '<p class="dim">还没设置录播目录：先到「设置」页「录播姬」那一步填。</p>'}
<p><button class="primary" id="go"{"" if rd else " disabled"}>启动看直播</button> <span id="msg" class="dim"></span></p>
</main></div><script>
document.getElementById('go').onclick = async e => {{
  const b = e.currentTarget, m = document.getElementById('msg'); b.disabled = true; m.textContent = '启动中，几秒就好…';
  try {{
    const r = await fetch('/api/watch/launch', {{ method: 'POST' }}); const d = await r.json().catch(() => ({{}}));
    if (r.ok) {{ m.textContent = d.message; location.href = d.url; return; }}
    m.textContent = d.detail || `出错了（HTTP ${{r.status}}）`;
  }} catch (err) {{ m.textContent = `连不上切片工具：${{err.message}}`; }}
  b.disabled = false;
}};
</script></body></html>""")

    @app.post("/api/watch/launch")
    def watch_launch(request: Request):
        local_only(request, "看直播服务只能在这台电脑上启动")
        from .. import watch

        if not cfg["hook"].get("recorder_dir"):
            raise HTTPException(400, "先在「设置」页「录播姬」那一步填录播目录（看的就是那里正在录的文件）")
        try:
            return {"message": watch.launch(cfg), "url": webauth.sibling(request.scope, cfg["watch"]["port"], watch.url(cfg)) + "/"}
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"看直播服务没起来：{type(e).__name__}：{e}") from None

    @app.get("/manual")
    def manual_dir():
        return RedirectResponse("/manual/")  # 结尾带斜杠，页面里的 images/… 才对得上

    @app.get("/manual/", response_class=HTMLResponse)
    def manual():
        """完整的图文使用说明书。"""
        f = MANUAL / "index.html"
        if not f.is_file():
            raise HTTPException(404, "没找到 docs/manual/index.html")
        return f.read_text(encoding="utf-8")

    @app.get("/manual/images/{name}")
    def manual_image(name: str):
        f = MANUAL / "images" / name
        if "/" in name or "\\" in name or not f.is_file():
            raise HTTPException(404)
        return FileResponse(f, headers={"Cache-Control": "no-cache"})

    @app.get("/timeline", response_class=HTMLResponse)
    def timeline_page():
        """话题时间轴：边看回放边显示当前话题，给分段打标记。"""
        return TIMELINE.read_text(encoding="utf-8")

    # ---------- 设置页面（后端在 setup.py） ----------

    def local_only(request: Request, why: str = "设置只能在这台电脑上改") -> None:
        """改设置只许本机，或者输过访问密码的设备（[web] listen 听了局域网时，没输密码的别人改不了你的 key；webauth.trusted）。"""
        if not webauth.trusted(request.scope):
            raise HTTPException(403, why)

    def said(fn, *args) -> dict:
        try:
            return {"ok": True, "message": fn(*args)}
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from None

    # ---------- 运行状态（各服务在不在跑、正在做的事、日志；汇总在 runtime.py） ----------

    app.state.hook = hook_svc
    app.state.quit = None  # 谁启动的服务谁设：调它整个程序优雅退出（runtime.serve_all / serve）
    app.state.queues = {"出片": jobs, "处理录播": preps, "预览": previews}
    started = time.time()

    def describe(key: str) -> str:
        """任务 key 换成好认的名字：rid/cid… → 「c04 候选标题」，prepare/rid → 「主播 直播标题」。"""
        if key.startswith("prepare/"):
            r = rec(key.removeprefix("prepare/"))
            info = r.meta.get("record_info", {})
            return " ".join(x for x in (info.get("name"), info.get("title")) if x)
        rid, _, rest = key.partition("/")
        cid = rest.split("/")[0]
        if cid == "previews":
            info = rec(rid).meta.get("record_info", {})
            return "补预览：" + " ".join(x for x in (info.get("name"), info.get("title")) if x)
        if not cid or cid in ("topics", "categories"):
            return "规则补类别" if cid == "categories" else ""
        c = store.get(rec(rid), cid)
        return f"{cid} {c.get('chosen_title') or c.get('title') or ''}".strip()

    # ---------- 优雅退出 ----------
    # 退出前在「运行状态」里看到还有什么在做，可以一个个取消 / 暂停再退，或者：
    # current = 不接新任务、排着的取消、等正在做的做完自动退；all = 排着的也做完再退；now = 马上退。
    # 补预览不等：做完手上这一条就停（剩下的下次打开这场再补），排着的直接取消。跟随直播不等：退出时停下、下次启动从断点接着跟。
    # 命令行窗口里按 Ctrl+C 也走 current，再按一次马上退（runtime.graceful_sigint）。
    exiting = {"mode": "", "since": 0.0, "by": "", "cancelled": []}
    exit_lock = threading.Lock()
    EXIT_REFUSE = "正在退出（等正在做的做完就关掉程序），不接新任务了；要接着用，在「运行状态」里点「不退了」"
    EXIT_MODES = {"current": "做完正在做的再退出", "all": "排着的也做完再退出"}

    @app.exception_handler(Closing)
    def closing_409(request: Request, exc: Closing):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(BrokenFile)
    def broken_500(request: Request, exc: BrokenFile):
        """工作文件断电写坏了：页面上直接说是哪个文件、去哪看（原来是一句 Internal Server Error）。"""
        return JSONResponse({"detail": str(exc)}, status_code=500)

    def safe_doc(r: Recording) -> tuple[dict, str]:
        """candidates.json；写坏了的当这个文件没有候选、返回为什么（场次列表、一场的页面照样打开，只有这个文件的候选先不显示）。"""
        try:
            return store.load(r), ""
        except (OSError, ValueError) as e:
            return {"candidates": []}, str(e)

    def exit_waiting(mode: str = "") -> list[dict]:
        """优雅退出还在等的：各队列正在做的；all 模式连排着的（补预览排着的不等）。mode 不给就按现在的。"""
        mode = mode or exiting["mode"]
        out = []
        for src, q in app.state.queues.items():
            with q.q.cv:
                js = [j for j in q.jobs.values()
                      if j["state"] == "running" or (j["state"] == "queued" and mode == "all" and src != "预览")]
            for j in js:
                try:
                    name = describe(j["key"]) or j["key"]
                except Exception:  # noqa: BLE001 — 只是起个好认的名字
                    name = j["key"]
                out.append({"src": src, "key": j["key"], "state": j["state"], "title": name})
        return out

    def exit_view() -> dict:
        return {"mode": exiting["mode"], "label": EXIT_MODES.get(exiting["mode"], ""), "since": exiting["since"],
                "by": exiting["by"], "cancelled": list(exiting["cancelled"]),
                "waiting": exit_waiting() if exiting["mode"] in EXIT_MODES else []}

    def exit_watch() -> None:
        """后台一直看：要等的都做完了就退出；中途点了「不退了」就不管了。"""
        runtime.set_source("系统")
        while True:
            with exit_lock:
                if not exiting["mode"]:
                    return
                left = exit_waiting()
                if not left:
                    exiting["mode"] = "done"
            if not left:
                runtime.emit("要等的都做完了，退出程序", "系统")
                app.state.quit()
                return
            time.sleep(0.5)

    def begin_exit(mode: str, by: str = "网页") -> dict:
        """开始退出。mode：now / current / all（见上面）。返回 {message, waiting, cancelled}。"""
        fn = app.state.quit
        if not fn:
            raise RuntimeError("这个审核页面不是用 start_live.cmd 或 asoul-cut 命令启动的，没法从网页退出")
        if mode not in ("now", *EXIT_MODES):
            raise ValueError(f"不认识的退出方式：{mode}")
        if mode == "now":
            left = exit_waiting("current")  # 停在半截的：正在做的
            runtime.emit(f"{by}：马上退出" + (f"（{len(left)} 个没做完的停在半截：{'、'.join(x['title'] for x in left)}）"
                                         if left else ""), "系统", "warn" if left else "info")
            threading.Timer(0.3, fn).start()  # 先把这个请求回完
            return {"message": "正在退出，命令行窗口会自己关掉；要再用就重新双击 start_live.cmd", "waiting": [], "cancelled": []}
        cancelled = []
        with exit_lock:
            fresh = exiting["mode"] in ("", "done")
            exiting.update(mode=mode, by=by, **({"since": time.time(), "cancelled": []} if fresh else {}))
            for q in app.state.queues.values():
                q.closing = EXIT_REFUSE
        for src, q in app.state.queues.items():
            if mode == "all" and src != "预览":
                continue
            for key, j in list(q.jobs.items()):
                if j["state"] != "queued":
                    continue
                try:
                    q.act(key, "cancel", why=EXIT_WHY)
                except (LookupError, ValueError):  # 刚好开始做了
                    continue
                try:
                    name = describe(key) or key
                except Exception:  # noqa: BLE001
                    name = key
                cancelled.append(f"{src}：{name}")
        exiting["cancelled"] += cancelled
        left = exit_waiting()
        runtime.emit(f"{by}：{EXIT_MODES[mode]}" + (f"，等 {len(left)} 个：{'、'.join(x['title'] for x in left)}" if left else "")
                     + (f"；取消了排着的 {len(cancelled)} 个" if cancelled else ""), "系统")
        if fresh:
            threading.Thread(target=exit_watch, daemon=True, name="exit-watch").start()
        msg = (f"等 {len(left)} 个做完就退出（{'、'.join(x['title'] for x in left)}），这期间不接新任务" if left
               else "没有要等的，正在退出")
        return {"message": msg, "waiting": left, "cancelled": cancelled}

    def cancel_exit(by: str = "网页") -> dict:
        with exit_lock:
            if exiting["mode"] in ("", "done"):
                raise ValueError("没有在退出" if not exiting["mode"] else "已经在退出了，来不及了")
            exiting["mode"] = ""
            for q in app.state.queues.values():
                q.closing = ""
            n = len(exiting["cancelled"])
        runtime.emit(f"{by}：不退了，接着用", "系统")
        return {"message": "不退了，可以接着用" + (f"；退出前取消的 {n} 个没有放回去，要做的话重新点一下" if n else "")}

    app.state.exit = {"begin": begin_exit, "cancel": cancel_exit, "view": exit_view}

    @app.get("/status", response_class=HTMLResponse)
    def status_page():
        return STATUS.read_text(encoding="utf-8")

    @app.get("/api/runtime")
    def runtime_info():
        d = runtime.snapshot(cfg, app.state.hook, app.state.queues, started, describe)
        d["exiting"] = exit_view()  # 正在优雅退出：等哪几个做完、退出前取消了哪些
        d["can_quit"] = app.state.quit is not None
        d.setdefault("alerts", {})
        # 体检（health.py）：最近的录播有没有要人管的问题，左侧导航「运行状态」上标出来（5 分钟算一次）
        try:
            d["alerts"]["health"] = health.summary(cfg)
        except Exception:  # noqa: BLE001 — 体检出错不挡运行状态
            d["alerts"]["health"] = {"bad": 0, "warn": 0}
        return d

    @app.get("/api/health")
    def health_check(days: float = health.RECENT_DAYS):
        """运行状态页「可能出了什么问题」：最近 days 天的录播文件和这台电脑的问题，每条带怎么修（health.check_all）。"""
        d = health.check_all(cfg, days=min(max(days, 0.5), 30))
        health._memo.update(at=time.time(), d={"bad": d["n_bad"], "warn": d["n_warn"]}, root=cfg["paths"]["work_dir"])
        return d

    @app.get("/api/usage")
    def usage_info():
        """运行状态页「费用」和「这台电脑」：模型调用的估算费用（usage.py）、电脑配置和资源占用（sysinfo.py）。"""
        from .. import sysinfo, usage

        return {"usage": usage.summary(cfg), "system": sysinfo.snapshot()}

    @app.get("/api/logs")
    def logs(after: int = 0, src: str = "", key: str = "", limit: int = 1000):
        """运行日志，按 id 增量拉：after = 上次拿到的 last；src = 来源（空或「全部」= 不筛）；key = 只看某个任务的。"""
        return runtime.LOG.since(after, src, key, min(max(limit, 1), runtime.MAX))

    @app.get("/api/logs/runs")
    def log_runs():
        """日志上面的下拉框：之前每次启动的日志、每天的日志文件（重启以后内存里的没了，从文件读）。"""
        return runtime.runs()

    @app.get("/api/logs/history")
    def log_history(run: str, src: str = "", key: str = "", q: str = "", limit: int = runtime.HISTORY_MAX):
        """之前某次启动（run = 启动的编号）或某一天（run = YYYY-MM-DD）的日志，按来源 / 任务 / 关键词筛，多了只给最后的 limit 条。"""
        try:
            return runtime.history(run, src, key, q, min(max(limit, 1), runtime.HISTORY_MAX))
        except LookupError as e:
            raise HTTPException(404, str(e)) from None

    @app.post("/api/runtime/open-logs")
    def open_logs(request: Request):
        local_only(request)  # 别的网站跨站发来的已经被 same_site_only 挡掉了
        try:
            return {"ok": True, "message": f"已打开日志文件夹：{runtime.open_logs()}"}
        except (RuntimeError, OSError) as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/runtime/task")
    def task_act(b: TaskAct, request: Request):
        """「正在做的事」上的按钮：排着的「先做这个」（first）/「取消」（cancel），正在跟的直播「暂停」（pause）/「继续」（resume），
        同一场之前录好、没处理的录播文件「补上」（adopt）/「不用」（skip，key 是工作目录名）。
跟随任务在接收端：同一进程直接调，单独开着的转给它的端口。"""
        local_only(request)  # 别的网站跨站发来的已经被 same_site_only 挡掉了
        try:
            if b.src == "跟随直播":
                svc = app.state.hook
                msg = svc.hook.act(b.key, b.action) if svc is not None else runtime.hook_act(cfg, b.key, b.action)
            else:
                q = app.state.queues.get(b.src)
                if q is None:
                    raise LookupError(f"没有「{b.src}」这个队列")
                msg = q.act(b.key, b.action)
        except LookupError as e:
            raise HTTPException(404, str(e).strip("'\"")) from None
        except (ValueError, RuntimeError) as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True, "message": msg}

    # ---------- 云端服务没钱 / 失败（outage）：提醒、「已充值，继续」、补做受影响的 ----------

    @app.get("/api/outages")
    def outages_list():
        return outage.active(cfg)

    def resume_follow(work: str) -> str:
        svc = app.state.hook
        return svc.runner.act(work, "resume") if svc is not None else runtime.hook_act(cfg, work, "resume")

    def redo(item: dict) -> str:
        """照着 affected 里记的补做一项，返回一句话。跟直播的：停下了就接着跟，还在跟的会自己接着选片。"""
        sp = item.get("redo") or {}
        kind = sp.get("type") or item.get("type")
        if kind == "follow":
            try:
                return resume_follow(item["work"])
            except ValueError:  # 还在跟（只是选片先停着）：清掉 outage 以后它下一块转写完自己接着问
                return f"{item.get('what', '')}：还在跟，接着选片"
        if kind == "finish":
            submit_finish(rec(sp["rid"]), sp["cid"], bool(sp.get("force", True)), sp.get("model"), sp.get("prompt"),
                          sp.get("style"), sp.get("version"), sp.get("sc", True))
            return f"重新排上了：{item.get('what', '')}"
        if kind == "prepare":
            clip = bool(sp.get("clip"))
            submit_prepare(Recording.open(cfg, Path(sp["src"]), clip=clip), sp.get("style"), clip, bool(sp.get("ai", True)))
            return f"重新排上了：{item.get('what', '')}"
        if kind == "draft":
            submit_draft(rec(sp["rid"]), sp["cid"], bool(sp.get("force")))
            return f"重新排上了：{item.get('what', '')}"
        if kind == "retx":
            submit_retx(rec(sp["rid"]), bool(sp.get("reselect")), bool(sp.get("part")))
            return f"重新排上了：{item.get('what', '')}"
        if kind == "titles":
            r = rec(sp["rid"])
            jobs.submit(f"{r.id}/{sp['cid']}/titles",
                        lambda log: titles_now(r, sp["cid"], sp.get("model"), sp.get("prompt"), sp.get("style")),
                        redo=sp, what=item.get("what", ""))
            return f"重新排上了：{item.get('what', '')}"
        raise ValueError(f"不知道怎么补做：{item.get('what') or item.get('key')}")

    @app.post("/api/outages/resume")
    def outages_resume(body: OutageBody, request: Request):
        """「已充值，继续」：先试一下这家服务（几乎不花钱），通了去掉提醒、把受影响的补做（跟直播从断点接着跟、
        出片 / 起标题 / 处理录播重新排上）；还不通就说哪里还不行，提醒留着。"""
        local_only(request)
        try:
            ok = outage.probe(cfg, body.provider)
        except RuntimeError as e:
            return {"ok": False, "message": f"{outage.service(body.provider)}还是不行：{e}"}
        rec_ = outage.clear(cfg, body.provider) or {}
        done, failed = [], []
        for item in rec_.get("affected", []):
            try:
                done.append(redo(item))
            except Exception as e:  # noqa: BLE001 — 一项补做不了不挡别的
                failed.append(f"{item.get('what') or item.get('key')}：{e}")
        svc = app.state.hook
        if svc is not None:  # 程序重启过、affected 里没记上的，也一起接着跟
            done += [f"接着跟：{n}" for n in svc.runner.resume_blocked(body.provider)]
        runtime.emit(f"{ok}；补做 {len(done)} 项" + (f"，{len(failed)} 项没做成" if failed else ""), "审核页面")
        return {"ok": True, "message": ok, "redone": done, "failed": failed}

    @app.post("/api/outages/dismiss")
    def outages_dismiss(body: OutageBody, request: Request):
        """不补做、只去掉提醒（比如已经自己处理过了）。停下的跟直播还在「正在做的事」里，可以单独点「继续」。"""
        local_only(request)
        outage.clear(cfg, body.provider)
        return {"ok": True}

    @app.post("/api/runtime/quit")
    def quit_app(request: Request, body: QuitBody | None = None):
        """退出程序：停掉审核页面和接收端，正在跟的直播下次启动从断点继续。
        body.mode：now（默认，老页面不带 body）马上退；current 等正在做的做完再退（排着的取消）；all 排着的也做完再退。"""
        local_only(request)  # 别的网站跨站发来的已经被 same_site_only 挡掉了
        try:
            d = begin_exit((body.mode if body else "now") or "now", "网页上点了「退出程序」")
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, **d}

    @app.post("/api/runtime/quit/cancel")
    def quit_cancel(request: Request):
        """「不退了」：等着做完再退出的时候反悔，接着接新任务（退出前取消的排队任务不放回去）。"""
        local_only(request)
        try:
            return {"ok": True, **cancel_exit("网页上点了「不退了」")}
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page():
        return SETUP.read_text(encoding="utf-8")

    @app.get("/api/setup")
    def setup_status():
        return setupmod.status(cfg)

    @app.put("/api/setup/keys")
    def setup_keys(body: KeysBody, request: Request):
        local_only(request)
        setupmod.save_keys(cfg, body.volcengine, body.aliyun, body.site)
        return {"ok": True, "message": "key 已保存到 secrets.toml"}

    @app.post("/api/setup/test/{which}")
    def setup_test(which: str, request: Request):
        local_only(request)
        return said(setupmod.test_key, cfg, which)

    @app.post("/api/setup/pick-folder")
    def setup_pick_folder(request: Request):
        local_only(request)
        try:
            return {"path": setupmod.pick_folder("选录播姬的工作目录（录播姬设置里能看到）")}
        except (RuntimeError, OSError, Exception) as e:  # noqa: BLE001 — 弹不出来就让人手填
            raise HTTPException(400, f"弹不出选文件夹的对话框，手动填路径：{e}") from None

    @app.put("/api/setup/recorder")
    def setup_recorder(body: PathBody, request: Request):
        local_only(request)
        return said(setupmod.save_recorder, cfg, body.path, body.port)

    @app.put("/api/setup/danmaku")
    def setup_danmaku(body: DanmakuSetBody, request: Request):
        """弹幕版的默认设置（弹幕区大小、两个开关、不透明度、字号、同屏条数），写进 config.toml 的 [render.danmaku]。"""
        local_only(request)
        return said(setupmod.save_danmaku, cfg, body.opts)

    @app.put("/api/setup/colors")
    def setup_colors(body: ColorsSetBody, request: Request):
        """字幕配色：各样式的描边色（"#RRGGBB"，null = 恢复默认），写进 config.toml 的 [subtitle.colors]。"""
        local_only(request)
        return said(setupmod.save_colors, cfg, body.colors)

    @app.put("/api/setup/sub-timing")
    def setup_sub_timing(body: SubTimingBody, request: Request):
        """字幕每句说完多停几秒（[subtitle] lead_out），写进这台电脑的 config.toml。"""
        local_only(request)
        return said(setupmod.save_sub_timing, cfg, body.lead_out)

    @app.get("/api/setup/sub-fonts")
    def setup_sub_fonts():
        """字幕能选的字体（fonts.sub_listing：这台电脑装的能写中文的 + 字体文件夹里放的，可变字体不列）。"""
        return fonts.sub_listing(cfg)

    @app.put("/api/setup/sub-look")
    def setup_sub_look(body: SubLookBody, request: Request):
        """字幕的字体、字号、描边粗细、往上抬多少（[subtitle] font / size / outline / lift），写进这台电脑的 config.toml。"""
        local_only(request)
        return said(setupmod.save_sub_look, cfg, body.font, body.size, body.outline, body.lift)

    @app.put("/api/setup/draft")
    def setup_draft(body: OnBody, request: Request):
        """出片时另出字幕草稿（[subtitle] draft）开 / 关，写进这台电脑的 config.toml。"""
        local_only(request)
        return said(setupmod.save_draft, cfg, body.on)

    @app.put("/api/setup/desc-source")
    def setup_desc_source(body: OnBody, request: Request):
        local_only(request)
        return said(setupmod.save_desc_source, cfg, body.on)

    @app.put("/api/setup/desc-parts")
    def setup_desc_parts(body: DescPartsBody, request: Request):
        local_only(request)
        return said(setupmod.save_desc_parts, cfg, body.parts)

    @app.put("/api/setup/encoder")
    def setup_encoder(body: EncoderSetBody, request: Request):
        """出片编码（CPU / 显卡，auto 自动挑），写进这台电脑 config.toml 的 [render] video_codec。"""
        local_only(request)
        return said(setupmod.save_encoder, cfg, body.codec)

    @app.put("/api/setup/notify")
    def setup_notify(body: NotifyBody, request: Request):
        """通知设置写进这台电脑 config.toml 的 [notify]（机器人地址、签名、发哪几种、磁盘提醒的线）。"""
        local_only(request)
        return said(setupmod.save_notify, cfg, body.webhooks, body.secret, body.events, body.min_free_gb)

    @app.post("/api/setup/notify/test")
    def setup_notify_test(request: Request):
        """「发一条试试」：给每个机器人马上发一条测试通知。"""
        local_only(request)
        try:
            return setupmod.test_notify(cfg)
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/api/setup/preview")
    def setup_preview(body: PreviewBody, request: Request):
        """审核页面低清预览的帧率、线程数、低优先级、显卡解码（[render] preview_*），写进这台电脑的 config.toml。"""
        local_only(request)
        return said(setupmod.save_preview, cfg, body.fps, body.threads, body.low, body.hwaccel)

    @app.put("/api/setup/proof")
    def setup_proof(body: ProofModelBody, request: Request):
        """AI 校对用哪个模型（[llm] proof）：没有默认，用户自己选过才能用。"""
        local_only(request)
        return said(setupmod.save_proof_model, cfg, body.model)

    @app.put("/api/setup/finish")
    def setup_finish_defaults(body: FinishDefaultsBody, request: Request):
        """出片默认（字幕 / 弹幕 / SC 三个开关、封面压暗）的全局值，写进这台电脑的 config.toml（[render.finish]、[cover] shade）。"""
        local_only(request)
        return said(setupmod.save_finish, cfg, body.subs, body.danmaku, body.sc, body.shade, body.title_form, body.cover_form,
                    body.outro)

    # ---------- 片尾（outro.py：出片时接在最后的自己的视频，防撞片尾） ----------

    @app.get("/api/outros")
    def outros_list():
        """片尾文件夹里的视频（时长、尺寸、有没有声音）和全局选的哪个。"""
        return {"dir": str(outro.folder(cfg)), "files": outro.listing(cfg), "global": outro.global_name(cfg)}

    @app.post("/api/outros")
    async def outros_upload(request: Request, name: str = ""):
        """传一个片尾视频（请求体就是视频文件，name 是原来的文件名）：放进片尾文件夹（同名的不覆盖、加「 (2)」），不改全局。"""
        import tempfile

        from starlette.concurrency import run_in_threadpool

        local_only(request)
        try:
            fname = outro.safe_name(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        d = outro.ensure_dir(cfg)
        fd, tmp = tempfile.mkstemp(prefix=".up-", suffix=Path(fname).suffix, dir=d)
        size = 0
        try:
            with os.fdopen(fd, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > outro.MAX_BYTES:
                        raise HTTPException(400, f"文件太大（片尾最大 {outro.MAX_BYTES >> 20} MB）")
                    f.write(chunk)
            if not size:
                raise HTTPException(400, "是空文件")
            got = await run_in_threadpool(outro.save, cfg, fname, Path(tmp))  # ffprobe 核对是不是视频
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        finally:
            Path(tmp).unlink(missing_ok=True)
        return {"file": got, "files": outro.listing(cfg), "global": outro.global_name(cfg)}

    @app.post("/api/outros/open")
    def outros_open(request: Request):
        """在这台电脑上打开片尾文件夹（没有就建）：自己把视频拷进去，回页面点「刷新」就能选。"""
        local_only(request)
        try:
            d = outro.ensure_dir(cfg)
            reveal_file(d)
        except OSError as e:
            raise HTTPException(400, f"打不开片尾文件夹：{e}") from None
        return {"dir": str(d)}

    @app.put("/api/setup/loudnorm")
    def setup_loudnorm(body: OnBody, request: Request):
        """出片统一音量开 / 关（[render] loudnorm），写进这台电脑的 config.toml。"""
        local_only(request)
        return said(setupmod.save_loudnorm, cfg, body.on)

    @app.post("/api/setup/encoder/test")
    def setup_encoder_test(request: Request, body: EncoderTestBody | None = None):
        """「检测」：每种显卡编码真压 1 秒测试画面（几秒钟，会用一下显卡），返回新的状态（同 /api/setup 的 encoder）。"""
        local_only(request)
        try:
            return setupmod.test_encoder(cfg, (body or EncoderTestBody()).codec)
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/setup/finish")
    def setup_finish(request: Request):
        local_only(request)
        return setupmod.finish(cfg)

    # ---------- 风格（选片偏好 + 标题语气 + 发挥尺度 + 热词，styles.py） ----------

    @app.get("/styles", response_class=HTMLResponse)
    def styles_page():
        return STYLES.read_text(encoding="utf-8")

    @app.get("/api/styles")
    def style_list():
        return {"default": styles.default_ref(cfg), "styles": [styles.public(st) for st in styles.listing(cfg)],
                "dir": str(styles.local_dir(cfg))}

    @app.get("/api/styles/detail")
    def style_detail(key: str):
        st = styles.find(cfg, key)
        if not st:
            raise HTTPException(404, f"没有风格「{key}」")
        return {"style": styles.public(st), "full": styles.full(cfg, st)}

    @app.post("/api/styles/render")
    def style_render(body: StyleBody):
        """还没保存的改动：拼出模型实际看到的完整提示词（预览）。"""
        try:
            st = {**styles.normalize(body.model_dump(exclude={"old_name"})), "source": "local", "key": body.name}
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"full": styles.full(cfg, st)}

    @app.post("/api/styles/save")
    def style_save(body: StyleBody, request: Request):
        local_only(request)
        try:
            st = styles.save_local(cfg, body.model_dump(exclude={"old_name"}), old=body.old_name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if body.old_name and body.old_name != body.name and styles.default_ref(cfg) == body.old_name:
            setupmod.edit(setupmod.config_path(cfg), {"style": {"default": body.name}})  # 默认的那个改了名：跟着改
            setupmod.reload(cfg)
        return {"ok": True, "style": styles.public(st), "message": f"已保存「{st['name']}」（存在本机）"}

    @app.post("/api/styles/copy")
    def style_copy(body: StyleRef, request: Request):
        local_only(request)
        try:
            st = styles.copy_to_local(cfg, body.key, body.name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "style": styles.public(st), "message": f"复制成了本机的「{st['name']}」，改完点保存"}

    @app.post("/api/styles/delete")
    def style_delete(body: StyleRef, request: Request):
        local_only(request)
        if styles.default_ref(cfg) == body.name:
            raise HTTPException(400, "这是现在的默认风格，先把别的设成默认再删")
        try:
            styles.delete_local(cfg, body.name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "message": f"已删除本机的「{body.name}」"}

    @app.post("/api/styles/default")
    def style_default(body: StyleRef, request: Request):
        local_only(request)
        st = styles.find(cfg, body.key)
        if not st:
            raise HTTPException(400, f"没有风格「{body.key}」")
        setupmod.edit(setupmod.config_path(cfg), {"style": {"default": st["key"]}})
        setupmod.reload(cfg)
        return {"ok": True, "message": f"默认风格改成了「{st['key']}」：之后处理的录播、起的标题默认用它"}

    # ---------- 存储空间（每场占了多少、清掉能重新生成的预览 / 成片 / 转写音频；后端在 storage.py） ----------

    def busy_of(rids: list[str]) -> str:
        """这几个录播文件有任务排着或在做：返回原因，清理时跳过这场。"""
        ids = set(rids)
        for name, q in app.state.queues.items():
            for j in list(q.jobs.values()):
                if j["state"] in ("queued", "running") and j["key"].removeprefix("prepare/").split("/")[0] in ids:
                    return f"有「{name}」任务在排队或在做，等它做完再清"
        return ""

    @app.get("/faq", response_class=HTMLResponse)
    def faq_page():
        """常见问题和修法：按症状找，每条写为什么、怎么修、在哪点。"""
        return FAQ.read_text(encoding="utf-8")

    @app.get("/storage", response_class=HTMLResponse)
    def storage_page():
        """存储空间：工作目录用了多少、每场多少，选几场清掉能重新生成的文件。"""
        return STORAGE.read_text(encoding="utf-8")

    # ---------- 表情库（stickers.py）：封面编辑器里贴的表情、emoji、图片，摞原话封面自动贴的成员表情 ----------

    @app.get("/stickers", response_class=HTMLResponse)
    def stickers_page():
        """表情库：看已经导入的表情、批量导入（图片 / 文件夹 / zip）、分组、改名、删除。"""
        return STICKERS.read_text(encoding="utf-8")

    @app.get("/api/stickers")
    def sticker_list():
        """自己导的组（groups）+ 收藏的几组（pins）。"""
        d = stickermod.listing(cfg)
        members = [m for m in cfg["subtitle"]["colors"] if m != "通用"] + ["A-SOUL"]
        return {**d, "members": members, "auto": bool(cfg["cover"].get("auto_sticker", True)),
                "pins": stickermod.pins(cfg),
                "colors": {k: v for k, v in cfg["subtitle"]["colors"].items() if k != "通用"},
                "max_side": stickermod.MAX_SIDE, "max_file": stickermod.MAX_FILE}

    @app.post("/api/stickers/upload")
    async def sticker_upload(request: Request, group: str = "", name: str = "", zip_groups: bool = False):
        """导入一个文件（请求体就是文件本身）：图片直接加进 group，zip 把里面的图都加进来（zip_groups：按压缩包里的文件夹分组）。"""
        from starlette.concurrency import run_in_threadpool

        local_only(request)
        data = await request.body()
        if not data:
            raise HTTPException(400, "是空文件")
        try:
            return await run_in_threadpool(stickermod.import_bytes, cfg, group or "图片", name, data, zip_groups)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/stickers/act")
    def sticker_act(b: StickerAct, request: Request):
        local_only(request)
        try:
            if b.action == "delete":
                return {"n": stickermod.remove(cfg, b.paths)}
            if b.action == "move":
                return {"n": stickermod.move(cfg, b.paths, b.group)}
            if b.action == "rename":
                return {"path": stickermod.rename(cfg, (b.paths or [""])[0], b.name)}
            if b.action == "mkdir":
                return {"group": stickermod.make_group(cfg, b.name)}
            if b.action == "rename_group":
                return {"group": stickermod.rename_group(cfg, b.group, b.name)}
            if b.action == "drop_group":
                return {"n": stickermod.drop_group(cfg, b.group)}
            if b.action == "pin":
                return {"pins": stickermod.set_pin(cfg, b.key, b.on)}
        except (ValueError, OSError) as e:
            raise HTTPException(400, str(e)) from None
        raise HTTPException(400, f"不认识的操作：{b.action}")

    @app.get("/api/stickers/img/{path:path}")
    def sticker_img(path: str, w: int = 0):
        """表情库里的图：w > 0 给缩略图（PNG），不给就是原图。"""
        if w > 0:
            png = stickermod.thumb(cfg, path, min(w, 1024))
            if png is None:
                raise HTTPException(404, "表情库里没有这张图")
            return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=60"})
        f = stickermod.resolve(cfg, path)
        if not f:
            raise HTTPException(404, "表情库里没有这张图")
        return FileResponse(f, headers={"Cache-Control": "max-age=60"})

    @app.get("/cover-edit", response_class=HTMLResponse)
    def cover_edit_page():
        """封面编辑器（审核页面「② 标题与出片」里「编辑封面」打开）：拖字、改字号颜色、贴表情 / emoji / 图片，存了重画 cover.jpg。"""
        return COVER_EDIT.read_text(encoding="utf-8")

    def sub_font_view() -> dict:
        """审核页面叠在视频上的字幕用哪个字体：{key, ass, bold, weight, url, name}（url "" = 默认的微软雅黑，浏览器用系统字体）。"""
        sf = fonts.sub_font(cfg)
        return {k: sf[k] for k in ("key", "ass", "bold", "weight", "url", "name")}

    def font_response(fc: fonts.Face | None) -> Response:
        if not fc:
            raise HTTPException(404, "这台电脑上没有这个字体")
        try:
            data = fonts.face_bytes(fc)
        except (OSError, ValueError, IndexError) as e:
            raise HTTPException(404, f"字体文件读不了：{e}") from None
        return Response(data, media_type="font/otf" if fonts.is_cff(data) else "font/ttf", headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/cover/font")
    def cover_font():
        """默认的封面字体文件（老的编辑器页面用；字体集拆出第一个）。"""
        return font_response(fonts.default_face(cfg))

    @app.get("/api/cover/fonts")
    def cover_fonts():
        """封面字能选的字体：默认的 + 字体文件夹里放的 + 这台电脑装的能写中文的（fonts.listing，第一次一两秒，之后按修改时间记着）；
        favs 是收藏的（列表最上面）。"""
        return {**fonts.listing(cfg), "favs": fonts.favs(cfg)}

    @app.post("/api/cover/fonts/fav")
    def cover_font_fav(body: FontFavBody, request: Request):
        """收藏 / 取消收藏一个字体：收藏的排在字体列表最上面（审核页面和编辑器都是），存在字体文件夹的 .prefs.json。"""
        local_only(request)
        try:
            return {"favs": fonts.set_fav(cfg, body.key, body.on)}
        except (OSError, ValueError) as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/cover/fx")
    def cover_fx(spec: str):
        """封面编辑器里一层特效（集中线、速度线、放射光、暗角）画成整张透明 PNG：和出片时画的是同一张（coverfx.py）。spec 是那一层的 JSON。"""
        try:
            png = coverfx.fx_png(cfg["cover"]["width"], cfg["cover"]["height"], json.loads(spec))
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e)) from None
        return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/cover/fonts/file")
    def cover_font_file(key: str = ""):
        """一个字体给浏览器（编辑器按同一个字体画字）：字体集（.ttc）拆出这一个；key "" = 默认的封面字体。"""
        return font_response(fonts.resolve(cfg, key) if key else fonts.default_face(cfg))

    @app.get("/api/cover/fonts/preview")
    def cover_font_preview(key: str = "", text: str = "", color: str = "#333333"):
        """字体列表里那一行的预览图：用这个字体写 text（最多 10 个字），透明底 PNG。"""
        try:
            png = fonts.preview_png(cfg, key, text, color)
        except (OSError, ValueError) as e:
            raise HTTPException(404, str(e)) from None
        return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=3600"})

    @app.post("/api/cover/fonts/open")
    def cover_fonts_open(request: Request):
        """在这台电脑上打开字体文件夹（没有就建）：把下载的字体放进去，回页面点「刷新」就能选。"""
        local_only(request)
        try:
            d = fonts.ensure_dir(cfg)
            reveal_file(d)
        except (OSError, ValueError) as e:
            raise HTTPException(400, f"打不开字体文件夹：{e}") from None
        return {"dir": str(d)}

    @app.get("/api/storage")
    def storage_info():
        return storagemod.streams(cfg, busy_of)

    @app.post("/api/storage/clean")
    def storage_clean(b: CleanBody, request: Request):
        """清选中的场次（dry_run 只算会清多少）。正在跟直播、有任务在做的跳过；录播文件不在了的不勾 missing_src 也跳过。"""
        local_only(request)  # 别的网站跨站发来的已经被 same_site_only 挡掉了
        try:
            res = storagemod.clean(cfg, b.ids, b.kinds, missing_src=b.missing_src, dry_run=b.dry_run, busy=busy_of)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if not b.dry_run and res["files"]:
            runtime.LOG.add(f"存储空间：清了 {len(res['streams'])} 场 {res['files']} 个文件，腾出 {storagemod.gb(res['bytes'])}"
                            f"（{'、'.join(storagemod.KINDS[k]['label'] for k in res['kinds'])}）", "审核页面")
        return res

    @app.post("/api/storage/trash")
    def storage_trash(b: TrashBody, request: Request):
        """删除整场：这场所有录播文件的工作目录挪进回收站，能恢复。
        正在跟直播、有任务在做的跳过；有文件正被占用挪不动的整场不动。录播姬目录里的录播不动。"""
        local_only(request)
        res = storagemod.trash(cfg, b.ids, dry_run=b.dry_run, busy=busy_of)
        if not b.dry_run and res["streams"]:
            cache.clear()  # 按录播编号缓存的转写 / 弹幕：恢复以后按文件时间重新读
            runtime.LOG.add(f"存储空间：删除了 {len(res['streams'])} 场（挪进回收站，{storagemod.gb(res['bytes'])}）："
                            + "、".join(x["title"][:20] for x in res["streams"]), "审核页面")
        return res

    @app.post("/api/storage/restore")
    def storage_restore(b: TrashKeys, request: Request):
        """把回收站里的几份挪回工作目录（工作目录里已经有同名的不覆盖）。"""
        local_only(request)
        out = []
        for key in b.keys:
            try:
                out.append({"key": key, **storagemod.restore(cfg, key)})
            except ValueError as e:
                out.append({"key": key, "error": str(e), "restored": [], "conflicts": [], "left": 0})
        if any(x["restored"] for x in out):
            runtime.LOG.add(f"存储空间：从回收站恢复了 {sum(len(x['restored']) for x in out)} 个录播文件的工作目录", "审核页面")
        return {"results": out}

    @app.post("/api/storage/purge")
    def storage_purge(b: TrashKeys, request: Request):
        """彻底删除回收站里的几份（all = 整个回收站），删了找不回来。"""
        local_only(request)
        if not b.all and not b.keys:
            raise HTTPException(400, "选一下要彻底删除哪几份")
        try:
            res = storagemod.purge(cfg, b.keys, everything=b.all)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if res["removed"]:
            runtime.LOG.add(f"存储空间：彻底删除了回收站里的 {res['removed']} 份，腾出 {storagemod.gb(res['bytes'])}", "审核页面")
        return res

    # ---------- 处理录好的录播（和 asoul-cut prepare 一样） ----------

    @app.get("/api/raw")
    def raw_list():
        """录播姬目录里的录播，标出处理过没有。"""
        return {"recorder_dir": cfg["hook"]["recorder_dir"], "files": setupmod.raw_files(cfg),
                "ai": modules.llm_ready(cfg, "highlight")}

    @app.post("/api/raw/pick")
    def raw_pick(request: Request, clip: bool = False):
        local_only(request)
        try:
            if clip:  # 剪好的片段：不从录播目录开始找
                return {"path": setupmod.pick_file("选剪好的片段", "视频|" + ";".join(f"*{x}" for x in MEDIA_TYPES))}
            return {"path": setupmod.pick_file("选要处理的录播", "录播|" + ";".join(f"*{x}" for x in MEDIA_TYPES), cfg["hook"]["recorder_dir"])}
        except Exception as e:  # noqa: BLE001 — 弹不出来就让人手填
            raise HTTPException(400, f"弹不出选文件的对话框，手动填路径：{e}") from None

    @app.post("/api/raw/prepare")
    def raw_prepare(body: PrepareBody, request: Request):
        """处理一场录好的录播：转写 → 弹幕 → 话题 → AI 定位 → 预览（要花 API 费用，两小时约两块钱），排进单独的队列。"""
        from ..modules import missing

        local_only(request)
        src = Path(body.path.strip().strip('"'))
        if src.suffix.lower() not in MEDIA_TYPES or not src.is_file():
            raise HTTPException(400, f"不是录播文件（能用的格式：{'、'.join(MEDIA_TYPES)}）：{src}")
        if body.style and not styles.find(cfg, body.style):
            raise HTTPException(400, f"没有风格「{body.style}」")
        miss = missing(cfg, "no_ai" if body.clip or not body.ai else "prepare")
        if miss:
            raise HTTPException(400, "开工前检查没通过，先在「设置」里补上：" + "；".join(miss))
        r = Recording.open(cfg, src, clip=body.clip)
        # 正在跟的不能同时处理：两边一起写音频、转写、候选。跟直播出错 / 停下等恢复的可以，
        # 处理录播会按现在的文件重新量时长、补上没转完的（pipeline._after_follow）
        if following_now(r):
            raise HTTPException(409, "这个录播正在跟直播：等它跟完再处理；要换成处理录播，先在「运行状态」里取消它的跟直播")
        style, note = body.style, ""
        # 已经挑过片段的：不重挑（会冲掉审核结果），风格也不改，起标题时还能临时换
        if style is not None and r.has("candidates.json") and (style or styles.default_ref(cfg)) != styles.of_rec(r):
            style, note = None, f"这场已经挑过片段了，风格还是「{styles.of_rec(r)}」（起标题时可以临时换）"
        job = submit_prepare(r, style, body.clip, body.ai)
        return {**job, "rid": r.id, "note": note}

    def submit_prepare(r: Recording, style: str | None, clip: bool = False, ai: bool = True) -> dict:
        kw = {**({"clip": True} if clip else {}), **({} if ai else {"ai": False})}
        return preps.submit(f"prepare/{r.id}", lambda log: pipeline.prepare(r, log=log, style=style, **kw),
                            redo={"type": "prepare", "src": str(r.src), "style": style, **kw},
                            what=f"{'剪好的片段' if clip else '处理录播'} {r.src.name}")

    def following_now(r: Recording) -> bool:
        """接收端正在跟这个录播文件（排着、跟着、暂停着）。跟直播出错停了、等恢复的不算。"""
        st = app.state.hook.status() if app.state.hook is not None else runtime.probe_hook(cfg)
        busy = ("queued", "waiting", "running", "paused")
        return bool(st) and any(j.get("state") in busy and Path(j.get("src", "")).resolve() == r.src.resolve()
                                for j in st.get("jobs", []))

    def rec_busy(r: Recording) -> str:
        """「处理录播」队列里正在动这个文件的任务（处理录播、重新转写、按 offset 补齐……），没有返回空字符串。"""
        for j in list(preps.jobs.values()):
            if j["state"] in ("queued", "running") and (j["key"].endswith(f"/{r.id}") or r.id in (j.get("rids") or ())):
                return j.get("what") or j["key"]
        return ""

    # ---------- 重新转写（retx.py）：录播文件还在，转写出了问题就整份重新转一遍、替换现在的，旧的留着能换回 ----------

    @app.get("/api/recs/{rid}/retx")
    def retx_plan(rid: str):
        """现在这份转写、留着的旧的、会怎么转、大概花多少、候选有几条人动过、正不正在跟 / 在处理。
        跟直播中多一个 part：只重转已经转完的部分（转到哪、大概花多少、为什么不能转、有没有转好了在等跟直播那边换上的）。"""
        r = rec(rid)
        busy = rec_busy(r)
        live = following_now(r)
        if not busy and not live:  # 重转好的那段没等到跟直播换上、它就停了：这里换上
            try:
                retxmod.apply_pending(r, log=lambda s: runtime.emit(f"[{r.id}] {s.strip()}", "审核页面", "info"))
            except Exception as e:  # noqa: BLE001 — 换不上不挡看面板
                runtime.emit(f"[{r.id}] 重转好的那段没换上：{e}", "审核页面", "warn")
        p = retxmod.plan(r)
        if live and p.get("part") is None:  # 接收端排着 / 暂停着、live.json 还没写到
            p["part"] = retxmod._part_plan(r, load_json(r.p("transcript.json")) if r.has("transcript.json") else {})
        return {**p, "following": live, "busy": busy}

    @app.post("/api/recs/{rid}/retx")
    def retx_run(rid: str, body: RetxBody, request: Request):
        """后台重新转写这个文件（「处理录播」队列）；reselect：转完重新选片（候选都没人动过时）；
        part：跟直播中只重转已经转完的部分（自己的火山，转好交给跟直播那边换上）。返回任务。"""
        from ..modules import missing

        local_only(request)
        r = rec(rid)
        live = following_now(r) or retxmod._following(r)
        if body.part:
            if not live:
                raise HTTPException(409, "这个录播没在跟直播：用「重新转写」整份重新转")
            t = load_json(r.p("transcript.json")) if r.has("transcript.json") else {}
            why = retxmod._part_plan(r, t)["why"]
            if why:
                raise HTTPException(400, why)
            if r.has(retxmod.PART):
                raise HTTPException(409, "上次重转好的那段还在等跟直播那边换上（它手上这一块转完就换）")
        elif following_now(r):
            raise HTTPException(409, "这个录播正在跟直播：整份重新转写要等它跟完；现在可以先「重转已转完的部分」")
        busy = rec_busy(r)
        if busy:
            raise HTTPException(409, f"这个录播正在做别的（{busy}），做完再重新转写")
        miss = missing(cfg, "prepare" if body.reselect and not body.part else "transcribe")
        if miss:
            raise HTTPException(400, "开工前检查没通过，先在「设置」里补上：" + "；".join(miss))
        return submit_retx(r, body.reselect and not body.part, body.part)

    def submit_retx(r: Recording, reselect: bool, part: bool = False) -> dict:
        key = f"retx/{r.id}"

        def run(log):
            rep = retxmod.run_part(r, log=log) if part else retxmod.run(r, reselect=reselect, log=log)
            j = preps.jobs.get(key)
            if j is not None:
                j["result"] = rep

        job = preps.submit(key, run, redo={"type": "retx", "rid": r.id, "reselect": reselect, "part": part},
                           what=f"{'重转已转完的部分' if part else '重新转写'} {r.src.name}")
        job["rids"] = [r.id]  # 调 offset、补齐（tx_busy）看到这个文件正在重新转写就先不动
        return job

    @app.post("/api/recs/{rid}/retx/undo")
    def retx_undo(rid: str, request: Request):
        """换回上一份留着的转写（只是换文件，马上好）；现在这份也留一份，能再换回来。"""
        local_only(request)
        r = rec(rid)
        busy = rec_busy(r)
        if busy:
            raise HTTPException(409, f"这个录播正在做别的（{busy}），做完再换")
        try:
            return retxmod.undo(r, log=lambda s: runtime.emit(f"[{r.id}] {s.strip()}", "审核页面", "info"))
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/vendor/mpegts.js")
    def mpegts_js():
        """网页播 FLV 用的 mpegts.js：本机放了 assets/vendor/mpegts.js 就用本机的；没有就给一段空脚本，
        页面看到没加载出 mpegts 就去 CDN 拿（不回 404：审核页面每打开一条都要加载，控制台里一串红字像出了错）。"""
        f = resolve_path("assets/vendor/mpegts.js")
        if not f.exists():
            return Response("/* 本机没有 assets/vendor/mpegts.js，页面去 CDN 拿 */", media_type="text/javascript",
                            headers={"Cache-Control": "no-store"})  # 之后放了文件马上能用上
        # 每次问一下有没有变（没变回 304）：更新包换了文件以后浏览器别接着用缓存的旧版
        return FileResponse(f, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    def stream_of(rid: str) -> list[tuple[Recording, float]]:
        g = stream.group_of(cfg, rid, live=True)  # 正在跟直播、还没出候选的文件也算（页面上能先看到这一场）
        if not g:
            raise HTTPException(404, f"没有 {rid}")
        return g

    def stream_others(rid: str) -> tuple[list[tuple[Recording, float]], list]:
        """stream_of，再加上这场里没列出来的录播文件（stream.Part：没处理的、处理了没出候选的、还在录的）。"""
        for g, others in stream.streams(cfg, live=True):
            if any(r.id == rid for r, _ in g):
                return g, others
        raise HTTPException(404, f"没有 {rid}")

    def shown(c: dict) -> bool:
        return c.get("status") != "merged"  # 并进别的候选的不显示（拆分时恢复）

    # 后台截预览出错的：{rid/cid: (起, 止, 错误)}。同样的起止不再自动重试（不然页面每次轮询都排一次），
    # 改了起止或者点「重新生成预览」才再做
    preview_failed: dict[str, tuple] = {}

    def need_preview(r: Recording, c: dict) -> bool:
        # 持续切的出点每 20 秒往后延一次：截了也马上作废，停下来再补
        if not shown(c) or c.get("dropped") or c.get("live_follow") or render.preview_ok(r, c):
            return False
        bad = preview_failed.get(f"{r.id}/{c['id']}")
        return not (bad and bad[:2] == (c["start"], c["end"]))

    # 后台整场补预览只在用得上的时候做：页面报告（POST /api/player）人选的播放器（prefer）和这个浏览器播不了哪些录播文件（bad）。
    # 只记在内存里：重启后按默认（原片）来，页面每次打开会再报一次。用不上的时候只补页面正在等的那条（GET /api/recs/{rid}/previews?cid=）
    player: dict = {"prefer": "src", "bad": {}}
    preview_all: set[str] = set()  # 人点了「截全部预览」的录播文件：这一轮整场截，截完去掉

    def previews_wanted(r: Recording) -> bool:
        """要不要后台整场补这个录播文件的预览：人选了看预览、浏览器播不了这个文件、格式页面不认识（只能看预览），
        或者录播文件不在（不跑 ffmpeg，每条直接记「找不到录播文件」，页面上说清楚）。"""
        return (player["prefer"] == "preview" or r.id in player["bad"]
                or r.src.suffix.lower() not in MEDIA_TYPES or not r.src.exists())

    def ensure_previews(r: Recording, only: str = "") -> dict | None:
        """这个录播文件里没落选、还没有可用预览的候选，排进预览队列后台一条条做（已经排着就不重复排）。
        一条出错只记一行、接着做下一条；做的时候候选又改了起止的，下次打开这场再补。
        只在用得上预览时整场补（previews_wanted）；用不上时、「存储空间」里清过预览的录播（storage.lazy_previews，不然清完一打开又是一两个 G）
        只补页面上点开的那条（only）。"""
        if not AUTO_PREVIEW or previews.closing:  # 正在退出：不再排新的预览
            return None
        lazy = storagemod.lazy_previews(r)
        if not only and r.id not in preview_all and (lazy or not previews_wanted(r)):
            return None

        def want(c: dict) -> bool:
            # 做着做着页面报告原片又能播了：剩下的不整场补了，只做点开的那条；人点了「截全部预览」的都做
            return need_preview(r, c) and (c["id"] == only or r.id in preview_all or (not lazy and previews_wanted(r)))

        if not any(want(c) for c in store.load(r)["candidates"]):
            return None

        def run(log):
            try:
                _run(log)
            finally:
                preview_all.discard(r.id)

        def _run(log):
            if not r.src.exists():  # 录播文件挪走了 / 别人发来的工作目录：一条都做不了，说清楚，别给 ffmpeg 的原始报错
                why = f"找不到录播文件 {r.src.name}（挪走或删了？）"
                todo = [c for c in store.load(r)["candidates"] if want(c)]
                for c in todo:
                    preview_failed[f"{r.id}/{c['id']}"] = (c["start"], c["end"], why)
                log(f"{why}：这场 {len(todo)} 条预览都做不了")
                return
            # 每做完一条重新看还剩哪些要做：做着做着又出了新候选、人点了「截全部预览」、页面报告原片又能播了，都跟着变
            tried, i = set(), 0
            while True:
                left = [c for c in store.load(r)["candidates"] if want(c) and (c["id"], c["start"], c["end"]) not in tried]
                if not left:
                    return
                if previews.closing:  # 正在退出：手上这条做完就停，剩下的下次打开这场再补
                    log(f"正在退出：剩下 {len(left)} 条预览下次打开这场再补")
                    return
                c, i = left[0], i + 1
                tried.add((c["id"], c["start"], c["end"]))
                log(f"生成预览 {i}/{i + len(left) - 1}：{c['id']} {c.get('title', '')[:20]}")
                try:
                    p = render.render_preview(r, c)
                except Exception as e:  # noqa: BLE001 — 一条截不出来不挡别的
                    preview_failed[f"{r.id}/{c['id']}"] = (c["start"], c["end"], str(e)[:200])
                    log(f"  {c['id']} 预览没生成：{e}")
                    continue
                store.update(r, c["id"], lambda x, p=p: x.update(preview=p))

        return previews.submit(f"{r.id}/previews", run)

    @app.get("/api/recs")
    def recs():
        """录播列表：同一场直播的多个文件合成一条，id 用第一个文件的。正在跟直播、还没出候选的也列
        ，live = 有文件正在跟。"""
        out = []
        for g, others in stream.streams(cfg, live=True):
            first, t0 = g[0]
            info = first.meta.get("record_info", {})
            got = [safe_doc(r) for r, _ in g]
            docs = [d for d, _ in got]
            cands = [c for doc in docs for c in doc["candidates"] if not c.get("dropped") and shown(c)]
            last, t1 = g[-1]
            out.append({
                "id": first.id, "name": info.get("name", ""), "title": first.src.stem if first.clip else info.get("title", first.src.stem),
                "start_time": info.get("start_time", ""), "duration": t1 - t0 + last.duration, "files": len(g),
                "clip": first.clip,  # 导入的剪好的片段：下拉框里写「剪好的片段」+ 文件名
                "total": len(cands), "approved": sum(c.get("status") == "approved" for c in cands),
                "partial": any(doc.get("partial") for doc in docs) or any(stream.following(r) for r, _ in g),
                "live": any(stream.following(r) for r, _ in g),
                # 这场里没处理的录播文件（录播姬目录里有、没处理过 / 处理了没出候选；还在录的不算），下拉框里写出来
                "unprocessed": sum(p.state() in FILLABLE for p in others),
                "broken": sum(bool(e) for _, e in got),  # 候选文件写坏了（断电）的文件数，下拉框里写出来
            })
        return out

    @app.get("/api/streams/{rid}")
    def stream_detail(rid: str):
        """一场直播（rid 是其中任意一个文件）的全部候选，按开播后的时间排好。

        每个候选带上 rid（属于哪个文件，操作候选的接口都按它走）、part（第几个文件）、
        offset（这个文件相对开播晚了多少秒；候选的 start / end 仍是文件内的时间）、key（rid/id，全场唯一）。
        """
        from ..stream import live_start

        g, others = stream_others(rid)
        t0 = g[0][1]
        parts, cands, updated, partial, labeled = [], [], [], False, True
        for n, (r, t) in enumerate(g, 1):
            try:
                follow_live(r, g)  # 持续切的出点延到现在录到的地方、断流重连接到新文件（页面直播中每 20 秒拉一次这里）
            except (OSError, ValueError):
                pass
            doc, bad = safe_doc(r)
            broken = [bad] if bad else []
            labeled = labeled and bool(doc.get("labeled"))
            off = round(t - t0, 3)
            # abs_start：这个文件开始录制的绝对时间（epoch 秒，XML 里带时区的 start_time，没有用文件名），列表里换成北京时间显示
            # 时长用 r.duration：正在录的文件 meta 里是开始跟随时探测的几秒，页面新建片段、总览的时间轴都按它算
            # retitles：没断流改了标题 / 分区（roomlog，t 是文件内秒数），总览上标出来；title0 是这个文件开录时的标题
            # following：正在跟直播（文件还在变长）；covered：这时转写跟到第几秒（跟完的是 null，整个文件都转写过）
            # src：审核页面怎么直接播原文件（flv / mpegts / native；文件不在、不认识的格式是 ""，只放预览视频）
            live = stream.following(r)
            try:
                tdoc = cached(r.id, "segs", lambda x: load_json(x.p("transcript.json"))) if r.has("transcript.json") else None
            except (OSError, ValueError) as e:
                tdoc = None
                broken.append(str(e))
            # cont：和上一个文件是接着录的（录播姬自动分段切开的，中间没丢东西）：两边接上的段出片时无缝接上、不加转场
            if r.has("transcript_edits.json"):
                try:
                    load_json(r.p("transcript_edits.json"))
                except (OSError, ValueError) as e:
                    broken.append(str(e))
            # broken：这个文件哪几个工作文件写坏了（断电），页面上提示一次
            parts.append({"rid": r.id, "part": n, "offset": off, "duration": r.duration, "style": styles.of_rec(r), "broken": broken,
                          "cont": n > 1 and cut.contiguous(g[n - 2][0], r),
                          # unheard：有声音、补漏也没转出字的段（转写列表里在那儿标一行「重转这一段」，asr.redo_range）
                          "unheard": (tdoc or {}).get("unheard") or [],
                          "abs_start": round(live_start(r), 3) or None, "title0": roomlog.title_at(r),
                          "retitles": [{"t": ch["t"], "title": ch["title"], "area": ch.get("child") or ch.get("parent") or "",
                                        "src": ch.get("src", "")} for ch in roomlog.changes(r)],
                          "following": live, "covered": round(covered_of(r), 2) if live else None, "fps": r.meta.get("fps"),
                          # rush：在等的加急转写（「现在转写这段」点了、还没转到）{upto, at}，没有是 null
                          "rush": rushmod.state(r, covered_of(r)) if live else None,
                          "src": MEDIA_TYPES.get(r.src.suffix.lower(), ("", ""))[1] if r.src.exists() else "",
                          "novideo": no_video(r.src)})
            # 预览文件没了（删了、拷到别的电脑没带 previews/）就当没有：页面显示「后台生成中」，不放一个打不开的播放器
            cands += [{**c, "rid": r.id, "part": n, "offset": off, "key": f"{r.id}/{c['id']}", "cat": categories.view(c),
                       "preview": c["preview"] if c.get("preview") and (r.work / c["preview"].get("file", "")).is_file() else None}
                      for c in doc["candidates"] if shown(c)]
            partial = partial or bool(doc.get("partial")) or stream.following(r)
            updated.append(doc.get("updated", ""))
        cands.sort(key=lambda c: c["offset"] + c["start"])
        overview.assign(cands, {p["rid"]: p["offset"] for p in parts})  # 总览里的泳道（重叠的分到不同行）
        # 说话占比（speech.py）：每条里各人说了几秒，左边列表的环形图、按成员筛选 / 排序用；跨文件的段按各自文件的转写
        ixs: dict[str, speech.Index | None] = {}

        def index_of(rid_: str):
            if rid_ not in ixs:
                try:
                    ixs[rid_] = speech_index(rec(rid_))
                except HTTPException:  # 段指着的文件不在了
                    ixs[rid_] = None
            return ixs[rid_]

        for c in cands:
            c["speech"] = speech.share(index_of, speech.parts_of(c, c["rid"]))
        for r, _ in g:  # 还没预览的后台补上（跟直播收尾时不做了）
            ensure_previews(r)
        rc = cfg["render"]
        return {"id": g[0][0].id, "parts": parts, "candidates": cands, "partial": partial,
                # 没用 AI 挑片段（处理录播时选的，或者没填大模型的 key）：页面上说去哪自己切
                "no_ai": any(r.no_ai for r, _ in g) or (not modules.llm_ready(cfg, "highlight") and any(p["following"] for p in parts)),
                "updated": max(updated),
                "sub_styles": cfg["subtitle"]["colors"], "sub_default": render.default_sub_style(g[0][0]),
                "sub_other": other_style(cfg), "sub_outline": sub_outline(cfg),  # 页面上叠的字幕照成片的描边粗细画
                "sub_size": sub_size(cfg), "sub_font": sub_font_view(),  # 和成片一样的字号、字体
                "sub_lift": sub_lift(cfg),  # 字幕往上抬的全局值（每条单独调的在候选的 sub_lift）
                "desc_source": title.source_on(cfg),  # 简介里写不写标题出处（关了页面上的简介框也不带那行）
                # 封面样式（cover.LAYOUTS，每条在「② 标题与出片」里选；没选的跟设置里的默认）
                "cover_layouts": cover.LAYOUTS, "cover_layout_tips": cover.LAYOUT_TIPS,
                "cover_layout_default": cfg["cover"].get("layout") if cfg["cover"].get("layout") in cover.LAYOUTS else "",
                # 标题、封面字的写法（title.FORMS / COVER_FORMS）：每条候选标着是哪种；大字封面默认用哪种（[cover] text_form）
                "title_forms": {k: v[0] for k, v in title.FORMS.items()}, "cover_forms": title.COVER_FORMS,
                "cover_text_form": cover.text_form(cfg), "title_default_form": title.default_form(cfg),
                "lineup": lineup_of(g[0][0]),
                # 这场里没列出来的录播文件（录播姬目录里没处理的、处理了没出候选的、还在录的）：顶上提示、一键排进处理录播（/fill）
                "unprocessed": [{**p.view(), "offset": round(p.start - t0, 3)} for p in others],
                "follow_wait": follow_wait_sec(),  # 持续切：断流以后等多久重新开播（页面上说「几分钟内接上会接着跟」）
                "categories": [{"name": k, "desc": categories.DESC[k], "subs": categories.SUBS.get(k, [])}
                               for k in categories.CATEGORIES], "cat_unset": categories.UNSET,
                "transitions": cut.CHOICES,
                "reasons": [[k, v] for k, v in feedback.REASONS.items()],  # 驳回原因（可选一个）
                "labeled": labeled,  # 这场标完了（每个文件都标了才算；选片评测 asoul-cut eval 用）
                "live_chunk": live_chunk_sec(cfg),  # 跟直播时转写每块多少秒（页面估计还要多久转写到片段结尾）
                # 成片的几种版本：页面上「字幕」「弹幕」两个开关按 subs / danmaku 挑版本
                "versions": [{"key": k, "label": v["label"], "subs": v["subs"], "danmaku": bool(v.get("danmaku"))}
                             for k, v in render.VERSIONS.items()],
                # 出片那一行三个开关的全局默认（设置页「出片默认」）；每条单独选的在候选的 finish_opts
                "finish_defaults": render.finish_defaults(cfg),
                # 片尾：全局接哪个（"" = 不加）、片尾文件夹里有哪些；每条单独选的在候选的 outro
                "outro_default": outro.global_name(cfg), "outros": [f.name for f in outro.files(cfg)],
                "transition_default": {"type": rc["transition"] if rc["transition"] in cut.XFADE else "none",
                                       "sec": rc["transition_sec"]}}

    @app.get("/api/streams/{rid}/heat")
    def stream_heat(rid: str, points: int = 1500):
        """整场的弹幕热度（几个录播文件按开播后的时间接起来，每 step 秒取最大），审核页面顶上的候选总览垫在下面。"""
        g = stream_of(rid)

        def dm_of(r):
            try:
                return cached(r.id, "dm", load_dm)
            except (OSError, ValueError, KeyError):
                return None

        return overview.stream_heat(g, dm_of, max(100, min(points, 4000)))

    find_cache: dict[str, tuple] = {}

    def find_segs(r: Recording) -> list[dict]:
        """搜索用的转写句子：叠了人工改字、补的句、标的说话人、本场成员（和审核页面右边转写一样），按两个文件的修改时间和本场成员缓存。"""
        def stamp(f: Path):
            try:
                st = f.stat()
            except OSError:
                return None
            return st.st_mtime_ns, st.st_size

        key = (stamp(r.work / "transcript.json"), stamp(r.work / "transcript_edits.json"), tuple(lineup_of(r)))
        hit = find_cache.get(r.id)
        if hit and hit[0] == key:
            return hit[1]
        tr = cached(r.id, "segs", lambda x: load_json(x.p("transcript.json")))
        doc = load_edit_doc(r)
        segs = apply_edits(apply_lineup(tr["segments"], tr.get("speakers"), list(key[2]), cfg),
                           doc.get("edits", []), doc.get("speakers"), added_segs(doc.get("added")))
        find_cache[r.id] = (key, segs)
        return segs

    @app.get("/api/streams/{rid}/search")
    def stream_search(rid: str, q: str = ""):
        """按字幕 / 弹幕找这场直播里的时间点：这场每个录播文件的转写（叠了人工改字）和弹幕。
        每条带 rid（哪个文件）、off（这个文件相对开播晚了多少秒，页面显示开播后的时间）、at（跳到这个文件的第几秒）；
        notx：还没有转写的文件（只搜了弹幕）。也按拼音找：每条带 lv（0 原字 / 1 拼音相同 / 2 拼音缩写 / 3 读音相近）
        和 hl（原文里标哪几段），按档次再按时间排；lv 是每档一共几处。"""
        from .. import search

        qy = search.Query(q)
        if not qy:
            return {"items": [], "total": {}, "lv": {}, "terms": [], "notx": []}
        g = stream_of(rid)
        t0 = g[0][1]
        delay = float(cfg["danmaku"]["delay_sec"])
        items: list[dict] = []
        notx: list[str] = []
        for r, t in g:
            off = round(t - t0, 3)
            segs: list[dict] = []
            if r.has("transcript.json"):
                try:
                    segs = find_segs(r)
                except (OSError, ValueError, KeyError):
                    segs = []
            else:
                notx.append(r.id)
            try:
                evs = cached(r.id, "dm", load_dm).events
            except (OSError, ValueError, KeyError):
                evs = []
            for x in search.tx_hits(segs, qy) + search.dm_hits(evs, qy, delay):
                items.append({**x, "rid": r.id, "off": off})
        keep, total, lvn = search.trim(items)
        return {"items": keep, "total": total, "lv": lvn, "terms": qy.terms, "notx": notx}

    @app.post("/api/streams/{rid}/categories")
    def fill_categories(rid: str):
        """用规则补类别（这场直播的每个录播文件）：补上回应SC 候选、认出歌名的标歌舞·唱、弹幕刷跳舞的标歌舞·跳；
排进任务队列，返回任务。"""
        g = stream_of(rid)

        def run(log):
            for r, _ in g:
                log(f"{r.id}：")
                categories.fill(r, log=log, add_sc=True)
            return "好了"

        return jobs.submit(f"{g[0][0].id}/categories", run)

    @app.put("/api/recs/{rid}/cands/{cid}/category")
    def set_category(rid: str, cid: str, body: CategoryBody):
        """人工改类别（存候选的 cat_manual，优先于模型 / 规则的；null = 恢复自动）。"""
        def apply(c: dict):
            try:
                categories.set_manual(c, body.category, body.sub)
            except ValueError as e:
                raise HTTPException(400, str(e)) from None

        try:
            c = store.update(rec(rid), cid, apply)
        except KeyError:
            raise HTTPException(404, f"没有 {cid}") from None
        return {**c, "cat": categories.view(c)}

    @app.put("/api/recs/{rid}/cands/{cid}/retime")
    def answer_retime(rid: str, cid: str, body: RetimeBody):
        """转写时间变了（调 offset、重新转写）、这条候选人动过所以没跟着挪（候选的 retime，retime.py）：
        act = follow 照字幕挪的秒数把起止挪过去，keep = 不挪；都把提示去掉。"""
        if body.act not in ("follow", "keep"):
            raise HTTPException(400, "act 只能是 follow / keep")
        r = rec(rid)
        try:
            return store.update(r, cid, lambda c: retime.answer(c, body.act, r.id))
        except KeyError:
            raise HTTPException(404, f"没有 {cid}") from None

    @app.get("/api/recs/{rid}")
    def rec_detail(rid: str):
        r = rec(rid)
        return {"id": rid, "meta": r.meta, **store.load(r),
                "sub_styles": cfg["subtitle"]["colors"], "sub_default": render.default_sub_style(r),
                "sub_other": other_style(cfg)}

    @app.get("/api/recs/{rid}/transcript")
    def transcript(rid: str, t0: float, t1: float):
        """转写句子，叠加了人工改字：改过的带 orig（原文）和 edited，删掉的带 deleted；
        有 AI 建议的带 ai（建议改成的整句）、ai_ops（逐字 diff）、ai_src：人点「AI 校对…」扫出来的（proof，transcript_proof.json）
        盖过整场 AI 修正的（all，transcript_ai.json）；界面上逐句显示成 diff，点「通过」才改字幕、点「不改」不再显示。
        字幕时间轴要的：拆开 / 合并 / 改过起止的句子带 src、op（transcript.added_segs）；每句出片时怎么显示——
        scr（一屏放不下、出片时在这几个时间换下一屏）、he（说完多停到几秒，transcript.hold）。"""
        r = rec(rid)
        if not r.has("transcript.json"):  # 实时跟随刚开始、第一块还没转写完，先给空的，页面过一会儿再拿
            return []
        tr = cached(rid, "segs", lambda x: load_json(x.p("transcript.json")))
        doc = load_edit_doc(r)
        pad = 60  # 替原句的句子可能被拖出这一段一点，原句多拿一点，好认出哪些被替掉了
        segs = [{"i": i, **s} for i, s in enumerate(tr["segments"]) if s["e"] > t0 - pad and s["s"] < t1 + pad]
        out = apply_edits(apply_lineup(segs, tr.get("speakers"), lineup_of(r), cfg),
                          doc.get("edits", []), doc.get("speakers"), added_segs(doc.get("added")))
        out = [s for s in out if s["e"] > t0 and s["s"] < t1]
        fixes = correct.load(r)
        for s in out:
            ai = correct.ai_text(s, fixes)
            if ai and ai != s["t"] and not s.get("src"):
                s["ai"] = ai
        proof.attach(r, out)
        _screen_info(r, out)
        return out

    @app.get("/api/proof/models")
    def proof_models():
        """AI 校对选了哪个模型、能选哪些和实测结果（「AI 校对…」菜单每次打开都问一次：刚在设置页选好的马上认）。"""
        return proof.models(cfg)

    @app.post("/api/recs/{rid}/proof")
    def proof_scan(rid: str, body: ProofBody):
        """AI 校对指定的那几句（审核页面转写栏「AI 校对…」，人点了才跑）：只给建议、存 transcript_proof.json，不改字幕。"""
        r = rec(rid)
        try:
            return proof.scan(r, body.cid, body.items, body.what, log=print)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except llm.LLMError as e:
            hit = outage.of_exc(e)
            if hit:  # 云端服务没钱 / 失败：运行状态页提醒；校对是人点的，弄好以后自己再点一次
                outage.report(cfg, hit["provider"], hit["kind"], hit["message"], model=hit["model"])
                raise HTTPException(502, f"{e}。{outage.help_text(hit['kind'], hit['provider'])}，弄好后再点一次「AI 校对」") from e
            raise HTTPException(502, str(e)) from e

    @app.post("/api/recs/{rid}/proof/no")
    def proof_no(rid: str, body: ProofNoBody):
        """一条 AI 建议点了「不改」：记下来，这条建议不再显示、再校对也不再提。"""
        if not body.line and (body.s is None or body.orig is None):
            raise HTTPException(400, "要说是哪一句")
        proof.dismiss(rec(rid), {"line": body.line} if body.line else {"s": body.s, "orig": body.orig}, body.t)
        return {"ok": True}

    def _screen_info(r: Recording, segs: list[dict]) -> None:
        """给审核页面的字幕微调和播放器上叠的字幕：出片时每句怎么显示——dt 上屏的字（句中标点换成空格）；一屏放不下的 scr = [[开始秒, 这一屏的字], …]；
        he 说完多停到几秒（transcript.hold）；nosub = 出片时不上字幕（复读提示词、唱歌前奏里的幻觉，和 cut.segments 同一个规则，人改过、补的不算）。"""
        from ..transcript import display_text, hold, hold_args, is_noise, screen_chars, split_for_display

        n = screen_chars(int(r.meta.get("width") or 1920), int(r.meta.get("height") or 1080), sub_size(cfg))
        lead, chain = hold_args(cfg)
        ctx = cfg["asr"].get("context", "")
        shown = [s for s in segs if not s.get("deleted")]
        for s in shown:
            if not s.get("edited") and not s.get("added") and is_noise(s, ctx):
                s["nosub"] = True
            s["dt"] = display_text(s["t"])
            parts = split_for_display(s, n)
            if len(parts) > 1:
                s["scr"] = [[round(p["s"], 3), display_text(p["t"])] for p in parts]
        # 出片时不上字幕的句子不算（不然前一句的多停被它挡住，和成片不一样）
        for x in hold([{"s": s["s"], "e": s["e"], "k": k} for k, s in enumerate(shown) if not s.get("nosub")], lead, chain):
            if x["e"] > shown[x["k"]]["e"] + 1e-6:
                shown[x["k"]]["he"] = round(x["e"], 3)

    @app.get("/api/recs/{rid}/wave")
    def wave(rid: str, t0: float, t1: float, step: float = 0.01):
        """字幕时间轴的波形：[t0, t1] 每 step 秒一格的峰值（0～255）。读转写时存的 audio.wav，没有就用 ffmpeg 从录播里解这一段。"""
        from .. import waveform

        try:
            return waveform.peaks(rec(rid), t0, t1, max(0.005, min(float(step), 0.2)))
        except Exception as e:  # noqa: BLE001 — 波形只是辅助，读不出来页面照样能用
            raise HTTPException(500, f"读不出波形：{str(e)[:200]}") from e

    def _line_call(fn, *args):
        try:
            return fn(*args)
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'\"")) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.put("/api/recs/{rid}/times")
    def line_times(rid: str, body: TimesBody):
        """字幕时间轴上拖一句的两头：改起止（转写原句换成一句替它的，原文不动，「还原」能回去）。"""
        return {"line": _line_call(store.retime_line, rec(rid), body.item.item(), body.s, body.e)}

    @app.post("/api/recs/{rid}/split")
    def line_split(rid: str, body: SplitBody):
        """把一句拆成两句：at_char（改字框光标）或 at_time（播放位置，对到最近的字缝），见 store.split_line。"""
        if body.at_char is None and body.at_time is None:
            raise HTTPException(400, "要给拆开的位置（at_char 或 at_time）")
        return {"lines": _line_call(store.split_line, rec(rid), body.item.item(), body.at_char, body.at_time)}

    @app.post("/api/recs/{rid}/join")
    def line_join(rid: str, body: JoinBody):
        """把两句合成一句（见 store.join_lines）。"""
        return {"line": _line_call(store.join_lines, rec(rid), body.a.item(), body.b.item())}

    @app.post("/api/recs/{rid}/restore")
    def line_restore(rid: str, body: RestoreBody):
        """还原：拆开 / 合并 / 改过起止的句子改回转写原来的句子（原来的改字、标的说话人还在）。"""
        return {"n": _line_call(store.restore_line, rec(rid), body.item.item())}

    @app.get("/api/recs/{rid}/media")
    def media_file(rid: str):
        """录播原文件，话题时间轴和审核页面直接播（FLV 用 mpegts.js，mp4 这类浏览器自己能播的直接放）；支持 Range，
        拖进度条按录播姬写的关键帧索引跳。录制中的文件也能播（录播姬每写一批都回头更新时长和关键帧索引）。"""
        r = rec(rid)
        if not r.src.exists():
            raise HTTPException(404, f"录播文件不在了：{r.src}")
        return FileResponse(r.src, media_type=MEDIA_TYPES.get(r.src.suffix.lower(), ("application/octet-stream", ""))[0],
                            headers={"Cache-Control": "no-store"})  # 正在录的文件一直在变长，别让浏览器缓存旧的长度

    @app.get("/api/recs/{rid}/topics")
    def get_topics(rid: str):
        """话题时间线（asoul-cut topics 或时间轴页面里生成过才有），带上人工标记（feedback）。"""
        r = rec(rid)
        f = r.p("topics.json")
        out = load_json(f) if f.exists() else {"closed": [], "open": []}
        return {**out, "exists": f.exists(), "feedback": store.topic_feedback(r), "verdicts": store.VERDICTS}

    @app.post("/api/recs/{rid}/topics/run")
    def run_topics(rid: str):
        """生成 / 重新生成话题时间线（调云端模型，两小时直播约一分钟），排进任务队列。"""
        r = rec(rid)
        if not r.has("transcript.json"):
            raise HTTPException(400, "还没有转写")
        return jobs.submit(f"{rid}/topics", lambda log: topics.run_topics(r, force=True, log=log))

    @app.put("/api/recs/{rid}/topics/feedback")
    def topic_feedback(rid: str, body: TopicMark):
        try:
            return store.set_topic_feedback(rec(rid), body.start, body.verdict, body.note, body.title, body.fix_start)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/api/recs/{rid}/topics/splits")
    def add_split(rid: str, body: SplitMark):
        return store.set_split(rec(rid), body.t, add=True)

    @app.delete("/api/recs/{rid}/topics/splits")
    def del_split(rid: str, t: float):
        return store.set_split(rec(rid), t, add=False)

    @app.put("/api/recs/{rid}/edits")
    def edit(rid: str, body: EditBody):
        """改一句字幕（存进 transcript_edits.json，不动转写原文）；改回原文且没删 = 还原。"""
        return {"edit": store.set_edit(rec(rid), body.s, body.orig, body.text, body.deleted, body.member)}

    @app.put("/api/recs/{rid}/labels")
    def labels(rid: str, body: LabelBody):
        """一次给几句单独标说话人（审核页面选中几句按数字键），字不动。"""
        return {"n": store.set_labels(rec(rid), body.items, body.member)}

    @app.post("/api/recs/{rid}/lines")
    def add_line(rid: str, body: LineBody):
        """补一句转写漏掉的话（存进 transcript_edits.json 的 added），出片时和别的句子一样上字幕。"""
        if body.s is None or body.e is None or body.text is None:
            raise HTTPException(400, "要有开始、结束时间和字")
        try:
            return {"line": store.add_line(rec(rid), body.s, body.e, body.text, body.member)}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.put("/api/recs/{rid}/lines/{lid}")
    def set_line(rid: str, lid: str, body: LineBody):
        """改一句人工补的话（字清空 = 删掉）。"""
        try:
            return {"line": store.set_line(rec(rid), lid, body.text, body.s, body.e, body.member, body.deleted)}
        except KeyError:
            raise HTTPException(404, f"没有补的这句 {lid}") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.delete("/api/recs/{rid}/lines/{lid}")
    def del_line(rid: str, lid: str):
        try:
            store.set_line(rec(rid), lid, text="")
        except KeyError:
            raise HTTPException(404, f"没有补的这句 {lid}") from None
        return {"line": None}

    @app.put("/api/streams/{rid}/lineup")
    def lineup(rid: str, body: LineupBody):
        """标本场成员（这场直播的每个录播文件都存一份）：声纹自动认人只在这几位里挑，标说话人的菜单也只列这几位。
        存下的各成员相似度够用，不用重算声纹；已经出过的字幕草稿下次出片时重新识别、认人。"""
        bad = [m for m in body.members if m not in cfg["subtitle"]["colors"] or m == "通用"]
        if bad:
            raise HTTPException(400, f"不认识的成员：{'、'.join(bad)}")
        stream_of(rid)  # 没有这一场 404
        # 和 lineup_of 读的时候同一种归组（只转写过的文件也算），不然「不限」漏掉的文件会被别的文件跟回去
        g = stream.group_of(cfg, rid, all_recs=True) or stream_of(rid)
        return {"lineup": [store.set_lineup(r, body.members) for r, _ in g][0]}

    def tx_busy(files: list[Recording]) -> bool:
        ids = {f.id for f in files}
        for j in list(preps.jobs.values()):
            if j["state"] not in ("queued", "running"):
                continue
            if j["key"] in {f"prepare/{i}" for i in ids} or ids & set(j.get("rids") or ()):
                return True
        return False

    @app.post("/api/recs/{rid}/redo_range")
    def redo_range(rid: str, body: RedoBody):
        """录完的文件只重转这几段（ranges，这个文件的秒数；asr.redo_range）：火山漏了一段、有声音没转出字、转得乱七八糟的一小段，
        不用整份重新转写。放「处理录播」队列（job）。"""
        from .. import asr as asrmod

        r = rec(rid)
        if not body.ranges:
            raise HTTPException(400, "要说重转哪几段")
        why = asrmod.can_self(cfg)
        if why:
            raise HTTPException(400, f"这台电脑转不了：{why}")
        if stream.following(r):
            raise HTTPException(409, "这个录播还在跟直播：跟直播中用片段上的「现在转写这段」，跟完再重转这一段")
        if tx_busy([r]):
            raise HTTPException(409, "这个录播正在处理（转写 / 按 offset 补齐中），做完再重转")
        key = f"redo/{r.id}"

        def run(log):
            got = asrmod.redo_range(r, body.ranges, log=log)
            j = preps.jobs.get(key)
            if j is not None:
                j["result"] = got

        job = preps.submit(key, run, what=f"重转一段转写 {r.src.name}")
        job["rids"] = [r.id]
        return {"job": job["key"]}

    @app.post("/api/streams/{rid}/collection")
    def make_collection(rid: str, body: CollectionBody):
        """合集：这场直播里勾上的几条候选按播出顺序拼成一条新候选（source = collection），
        每条一章：出片时每章开头贴几秒章节标题，章节之间用默认转场。原来的候选不动（记上 in_collection），合集自己审、起标题、出片。"""
        g = stream_of(rid)
        t0 = g[0][1]
        offs = {r.id: t - t0 for r, t in g}
        recs = {r.id: r for r, _ in g}
        chosen = []
        for key in dict.fromkeys(body.keys):
            rid_x, _, cid = key.partition("/")
            if rid_x not in recs:
                raise HTTPException(400, f"{key} 不是这场直播的")
            try:
                c = store.get(recs[rid_x], cid)
            except KeyError:
                raise HTTPException(404, f"没有 {key}") from None
            if c.get("status") == "merged" or c.get("source") == "collection":
                raise HTTPException(400, f"{key} 不能放进合集（并进别的了 / 本身就是合集）")
            chosen.append((rid_x, c))
        if len(chosen) < 2:
            raise HTTPException(400, "合集至少要两条")
        # 每条的各段换成直播里的时间，按播出顺序排；同一个文件里重叠的连成一段
        spans = []
        for rid_x, c in chosen:
            for p in cut.parts_of(c):
                prid = p.get("rid") or rid_x
                spans.append((offs.get(prid, 0.0) + float(p["s"]), prid, float(p["s"]), float(p["e"]), rid_x, c))
        spans.sort(key=lambda x: x[0])
        parts, chapters, seen = [], [], set()
        for _, prid, s, e, rid_x, c in spans:
            key = f"{rid_x}/{c['id']}"
            if parts and parts[-1]["rid"] == prid and s <= parts[-1]["e"]:  # 接着上一段（挨着、重叠）：连成一段，这一章从段的中间开始
                at = max(0.0, s - parts[-1]["s"])
                parts[-1]["e"] = max(parts[-1]["e"], e)
            else:
                parts.append({"rid": prid, "s": s, "e": e})
                at = 0.0
            if key not in seen:
                seen.add(key)
                chapters.append({"part": len(parts) - 1, "at": round(at, 2), "key": key,
                                 "title": (c.get("chosen_title") or c.get("title") or "")[:40]})
        home = recs[parts[0]["rid"]]
        try:
            parts = cut.validate(home, parts)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        # 后一条整个被前一条盖住（章节开头一样）就不单独成章
        chapters = list({(ch["part"], ch["at"]): ch for ch in reversed(chapters)}.values())[::-1]
        start, end = cut.own_range(home, parts)
        titles = [ch["title"] for ch in chapters if ch["title"]]
        cats = [c.get("cat_manual") or c.get("category") for _, c in chosen if c.get("cat_manual") or c.get("category")]
        rc = cfg["render"]
        with store.locked(home):
            doc = store.load(home)
            n = max([int(x["id"][1:]) for x in doc["candidates"] if str(x.get("id", ""))[1:].isdigit()] + [0]) + 1
            new = {
                "id": f"c{n:02d}", "start": start, "end": end, "start_line": None, "end_line": None,
                "parts": parts if len(parts) > 1 else None,
                "transition": {"type": rc["transition"] if rc["transition"] in cut.XFADE else "none", "sec": rc["transition_sec"]},
                "title": (body.title.strip() or ("合集：" + "、".join(titles[:3]) + ("等" if len(titles) > 3 else "")))[:60],
                "summary": "；".join(c.get("summary", "") for _, c in chosen if c.get("summary"))[:500],
                "reason": f"人工做的合集（{len(chosen)} 条）", "category": max(set(cats), key=cats.count) if cats else "",
                "llm_score": 0, "score": 0, "source": "collection", "status": "pending",
                "collection": [f"{r}/{c['id']}" for r, c in chosen], "chapters": chapters,
                "signals": {"peak_heat": 0, "dm_count": 0, "money": 0, "ritual": 0, "top": [], "sc": []},
            }
            doc["candidates"].append(new)
            doc["candidates"].sort(key=lambda x: x["start"])
            store.save(home, doc)
        key = f"{home.id}/{new['id']}"
        for rid_x, c in chosen:
            store.update(recs[rid_x], c["id"], lambda x, key=key: x.update(in_collection=key))
        return {**new, "key": key, "rid": home.id}

    @app.put("/api/streams/{rid}/labeled")
    def labeled(rid: str, body: OnBody):
        """「这场标完了」（这场直播的每个录播文件都标）：候选都审过、AI 漏掉的好片段也补成了新建片段，选片评测拿它算漏切。"""
        for r, _ in stream_of(rid):
            store.set_labeled(r, body.on)
        return {"labeled": body.on}

    @app.put("/api/recs/{rid}/speakers")
    def speaker(rid: str, body: SpeakerBody):
        """按说话人编号整批标成员（存进 transcript_edits.json 的 speakers），渲染时按成员配色。"""
        return {"speakers": store.set_speaker(rec(rid), body.spk, body.member)}

    @app.get("/api/recs/{rid}/heat")
    def heat(rid: str, t0: float, t1: float):
        dm: Danmaku = cached(rid, "dm", load_dm)
        a, b = max(int(t0), 0), min(int(t1) + 1, len(dm.heat))
        return {"t0": a, "heat": [round(float(x), 2) for x in dm.heat[a:b]],
                "count": [int(x) for x in dm.dm[a:b]]}

    @app.patch("/api/recs/{rid}/cands/{cid}")
    def patch(rid: str, cid: str, body: Patch):
        r = rec(rid)
        before: dict = {}

        def apply(c: dict):
            data = body.model_dump(exclude_none=True)
            before["status"] = c.get("status")
            if "reject_reason" in data:
                try:
                    reason = feedback.check_reason(data.pop("reject_reason"))
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e
                if (data.get("status") or c.get("status")) != "rejected":
                    raise HTTPException(400, "只有驳回的才写驳回原因")
                if reason:
                    c["reject_reason"] = reason
                else:
                    c.pop("reject_reason", None)
            # 持续切中：人改了出点（页面发 live_follow false）就不跟了、出点用这次给的；改的是别的（入点、剪掉一段）出点照旧归服务器延，
            # 页面上那份可能是 20 秒前的，别拿它把延出去的又拉回来
            stop = data.pop("live_follow", None)
            follow = bool(c.get("live_follow")) and stop is not False
            parts = data.pop("parts", None)
            if parts is None and ("start" in data or "end" in data) and c.get("parts"):
                # 只改了起止的多段候选：动本文件里第一段的起点和最后一段的终点
                parts = [dict(x) for x in c["parts"]]
                own = [x for x in parts if not x.get("rid")]
                own[0]["s"] = data.get("start", own[0]["s"])
                own[-1]["e"] = data.get("end", own[-1]["e"])
            if parts is not None:
                try:
                    parts = cut.validate(r, parts)
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e
                for x in parts:
                    if x.get("rid") and not (root / x["rid"] / "meta.json").exists():
                        raise HTTPException(400, f"没有录播 {x['rid']}")
                if follow:
                    parts = _follow_tail(r, c, parts)
                data["start"], data["end"] = cut.own_range(r, parts)
                data["parts"] = parts if len(parts) > 1 else None
            elif follow and "end" in data:
                data["end"] = max(data["end"], c["end"])
            if stop is False:
                c.pop("live_follow", None)
                c.pop("live_follow_end", None)
            if "transition" in data:
                t = data["transition"]
                kind, sec = t.get("type"), float(t.get("sec", cfg["render"]["transition_sec"]))
                if kind != "none" and kind not in cut.XFADE:
                    raise HTTPException(400, f"不认识的转场 {kind}")
                data["transition"] = {"type": kind, "sec": round(min(max(sec, 0.1), 3.0), 2)}
            if ("start" in data or "end" in data) and "ai_range" not in c:
                c["ai_range"] = [c["start"], c["end"]]
            if "start" in data or "end" in data:
                c.pop("live_follow_end", None)  # 持续切为什么自己停了的说明：人改过起止以后不用再说
            if data.get("skip_source") is False:
                data.pop("skip_source")
                c.pop("skip_source", None)
            if "finish_opts" in data:
                try:
                    fo = render.clean_finish_opts(data.pop("finish_opts"))
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e
                own = {**(c.get("finish_opts") or {}), **fo}
                own = {k: v for k, v in own.items() if v is not None}
                if own:
                    c["finish_opts"] = own
                else:
                    c.pop("finish_opts", None)
            if "sub_lift" in body.model_fields_set:  # null = 跟全局（exclude_none 已经把它去掉了，按给没给算）
                data.pop("sub_lift", None)
                if body.sub_lift is None:
                    c.pop("sub_lift", None)
                else:
                    try:
                        c["sub_lift"] = clean_lift(body.sub_lift)
                    except ValueError as e:
                        raise HTTPException(400, str(e)) from e
            if "outro" in body.model_fields_set:  # null = 跟全局，"" = 这一条不加
                data.pop("outro", None)
                if body.outro is None:
                    c.pop("outro", None)
                else:
                    try:
                        c["outro"] = outro.check_name(cfg, body.outro)
                    except ValueError as e:
                        raise HTTPException(400, str(e)) from e
            if isinstance(data.get("cover_text"), str) and not cover.clean_text(data["cover_text"]):
                data["cover_text"] = ""  # 封面字删光了（只剩空格、分行的 / 也算）：封面上不带字（cover.text_of）
            c.update(data)
            if c.get("status") != "pending":  # 落选的候选被审核过，就不再算落选
                c.pop("dropped", None)
            if "status" in data:
                feedback.on_status(c, before["status"])
            if c["end"] <= c["start"]:
                raise HTTPException(400, "结束时间必须晚于开始时间")

        c = store.update(r, cid, apply)
        if {"chosen_title", "desc", "skip_source"} & body.model_fields_set:
            pipeline.sync_manifest_text(r, c)
        return c

    def new_manual(r: Recording, start: float, end: float, title: str, reason: str = "人工添加", **extra) -> dict:
        return store.add_manual(r, start, end, title, reason, **extra)

    @app.post("/api/recs/{rid}/cands")
    def add(rid: str, body: NewCand):
        """新建一条片段（人工添加；审核页面「＋ 新建片段」、话题时间轴「从这里新建片段 / 做成片段」）。时间是这个录播文件里的。"""
        r = rec(rid)
        start, end = round(max(0.0, body.start), 2), round(min(body.end, r.duration), 2)
        if end - start < 1:
            raise HTTPException(400, "结束时间要晚于开始时间（而且在这个录播文件里）")
        return new_manual(r, start, end, body.title)

    @app.post("/api/streams/{rid}/cands")
    def add_span(rid: str, body: NewSpan):
        """新建片段，时间是开播后的（审核页面「＋ 新建片段」，和列表里显示的一样）：落在几个录播文件里就是几段
        ，候选放在第一段所在的文件里。
        前后文件是接着录的（录播姬自动分段）出片时无缝接上，断流重连的（中间丢了一段）用转场接。"""
        g = stream_of(rid)
        t0 = g[0][1]
        parts = []
        for r, t in g:
            off, dur = t - t0, r.duration  # 正在录的文件按现在录到哪里
            s, e = max(0.0, body.start - off), min(dur, body.end - off)
            if e - s >= 1:  # 只沾了不到 1 秒的文件不算（开始时间正好落在上一个文件的最后零点几秒）
                parts.append({"rid": r.id, "s": round(s, 2), "e": round(e, 2)})
        if not parts:
            raise HTTPException(400, "这段时间没录到（不在这场的任何一个录播文件里）：结束要晚于开始")
        first = rec(parts[0]["rid"])
        try:
            parts = cut.validate(first, parts)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        start, end = cut.own_range(first, parts)
        c = new_manual(first, start, end, body.title, **({"parts": parts} if len(parts) > 1 else {}))
        return {**c, "rid": first.id, "key": f"{first.id}/{c['id']}", "files": len({p.get("rid", first.id) for p in parts})}

    @app.post("/api/streams/{rid}/fill")
    def fill_stream(rid: str, body: FillBody, request: Request):
        """这场里没处理的录播文件（接收端没开、Webhook 没触发、录播姬自动分段只处理了几个）排进「处理录播」：
        转写 → 话题 → AI 挑片段（花 API 费用），做完自动接进这一场。还在录的、正在跟直播的、已经在排队的跳过。
        dry_run 只列会处理哪几个。返回 {queued: [文件名], todo: [文件名], skipped: [{name, why}]}。"""
        from ..modules import missing

        local_only(request)
        g, others = stream_others(rid)
        hook = app.state.hook
        todo, skipped = [], []
        for p in others:
            src = p.rec.src if p.rec else p.src
            st = p.state()
            job = hook.runner.jobs.get(str(src.resolve())) if hook is not None else None
            why = ("录播姬还在写，录完了接收端会自动跟" if st == "recording" else "正在跟直播" if st == "following"
                   else busy_of([p.rid]) and "已经在排队或在做" or "")
            if not why and job and job.get("state") in runtime.FOLLOW_ACTIVE:
                why = "接收端排着要跟（「运行状态」里看）"
            if not why and not src.is_file():
                why = "录播文件不在了"
            if why:
                skipped.append({"name": src.name, "why": why})
            else:
                todo.append(src)
        if body.dry_run or not todo:
            return {"queued": [], "todo": [s.name for s in todo], "skipped": skipped}
        ai = not g[0][0].no_ai and modules.llm_ready(cfg, "highlight")  # 这一场没用 AI 挑的，补的几个文件也不用
        miss = missing(cfg, "prepare" if ai else "no_ai")
        if miss:
            raise HTTPException(400, "开工前检查没通过，先在「设置」里补上：" + "；".join(miss))
        style = styles.of_rec(g[0][0])  # 和这场已经处理过的用同一个风格
        queued = []
        for src in todo:
            r = Recording.open(cfg, src)
            submit_prepare(r, None if r.has("candidates.json") else style, ai=ai)
            queued.append(src.name)
        runtime.LOG.add(f"处理录播：{g[0][0].id} 那场里没处理的 {len(queued)} 个录播文件排进了队列", "审核页面")
        return {"queued": queued, "todo": [], "skipped": skipped}

    @app.post("/api/streams/{rid}/live_cut")
    def live_cut(rid: str, body: LiveCut):
        """直播中「切刚才的」：在这场正在录的文件上新建一条片段，从录到的最新处往前 back 秒切到最新处。

        切完在审核页面往前 / 往后看、调入点出点；话题还没聊完的，过一会儿点「出点延到最新」。
        这个文件录得还不够 back 秒（断流重连后新开的）就从文件开头切，返回的 short 是少切了几秒（前面的在上一个文件里）。"""
        from ..stream import live_start

        g = stream_of(rid)
        live = [r for r, _ in g if stream.following(r)]
        if not live:
            raise HTTPException(400, "这场没有正在录的文件（已经下播，或者没在跟直播）：用「＋ 新建片段」填开始、结束时间")
        r = live[-1]
        edge = round(r.duration, 2)  # 正在写的文件按现在录到哪里探测（录播姬每写一批都更新文件头里的时长）
        back = min(max(float(body.back), 5.0), 1800.0)
        start = round(max(0.0, edge - back), 2)
        if edge - start < 3:
            raise HTTPException(400, f"正在录的这个文件才录了 {edge:.0f} 秒（断流重连后新开的？），等一会儿再切")
        st = live_start(r)
        at = st + edge if st else time.time()
        hm = datetime.fromtimestamp(at, timezone(timedelta(hours=8))).strftime("%H:%M")  # 东八区，和页面上的时间一样
        c = new_manual(r, start, edge, body.title or f"直播中切的 {hm}", reason=f"直播中手动切（{hm} 往前 {back:.0f} 秒）",
                       live_cut={"at": round(time.time(), 3), "edge": edge, "back": back})
        return {**c, "rid": r.id, "key": f"{r.id}/{c['id']}", "short": round(max(0.0, back - (edge - start)), 1)}

    def covered_of(r: Recording) -> float:
        """跟直播时转写已经覆盖到文件里的第几秒（transcript.json 的 covered；第一块还没转写完是 0）。"""
        if not r.has("transcript.json"):
            return 0.0
        try:
            return float(cached(r.id, "segs", lambda x: load_json(x.p("transcript.json"))).get("covered") or 0)
        except (OSError, ValueError, TypeError):
            return 0.0

    def untranscribed(r: Recording, c: dict) -> float:
        """片段里转写还没跟上的秒数：跟直播时转写每几分钟一块，最新的几分钟还没有转写（出片那段没字幕、起标题看不到）。跟完的文件是 0。"""
        gap = 0.0
        for p in cut.parts_of(c):
            pr = rec(p["rid"]) if p.get("rid") else r
            if stream.following(pr):
                gap += max(0.0, p["e"] - max(p["s"], covered_of(pr)))
        return round(gap, 1)

    @app.get("/api/recs/{rid}/live")
    def live_state(rid: str):
        """这个录播文件现在录到哪里、转写跟到哪里（审核页面「往后看」「出点延到最新」「跳到最新」时现问，页面上的场次信息每 20 秒才刷新一次）。
        没在跟直播的 following = false、covered = null（整个文件都转写过）。"""
        r = rec(rid)
        follow_live(r)
        live = stream.following(r)
        cov = covered_of(r) if live else None
        return {"following": live, "duration": round(r.duration, 3), "covered": round(cov, 2) if live else None,
                "rush": rushmod.state(r, cov)}

    # ---------- 加急转写（rush.py）：直播中切的片段不等转写攒满一块 ----------
    # 写 asr_rush.json 让跟直播的 follow 提前切一块；

    @app.post("/api/recs/{rid}/cands/{cid}/rush")
    def rush_cand(rid: str, cid: str):
        """这条片段里还没转写到的部分马上转（每段在正在跟直播的文件里、结尾还没转写到的，各请一次转到那段结尾）。
        返回 {done: 都转写过了, files: [{rid, upto, covered}]}。"""
        r = rec(rid)
        c = cand_or_404(r, cid)
        out = []
        for p in cut.parts_of(c):
            pr = rec(p["rid"]) if p.get("rid") else r
            if not stream.following(pr):
                continue
            cov = covered_of(pr)
            if p["e"] <= cov + rushmod.MIN_SEC:
                continue
            try:
                status = load_json(pr.p("live.json")).get("status")
            except (OSError, ValueError):
                status = ""
            if status == "blocked":
                raise HTTPException(409, "跟直播停着（云端服务没钱 / 出问题，在等恢复）：先去「运行状态」点继续，转写接上了再点")
            upto = round(min(p["e"], pr.duration), 2)
            req = rushmod.request(pr, upto)
            runtime.emit(f"[{pr.id}] {cid} 加急转写：转到 {media.fmt_ts(upto)}（现在转写到 {media.fmt_ts(cov)}）", "审核页面", "info")
            out.append({"rid": pr.id, "upto": req["upto"], "covered": round(cov, 2)})
        return {"done": not out, "files": out}

    # ---------- 持续切：出点跟着直播走 ----------
    # 「持续切」= 一直延：候选带 live_follow {at, from 开始跟时的出点, len0 开始跟时各段总长, grew 上次延的时间} 时，
    # 最后一段的结尾延到它那个文件录到的地方，话题聊完了人点「停在这里」（或者自己设了出点）就不跟了。
    # 断流重连（同一场里这个文件后面又录了新文件）：接到新文件里，加一段 {rid, s: 0, e} 接着跟，出片时两段用转场接上。
    # 不另开线程：审核页面、话题时间轴直播中每 20 秒拉一次场次（/api/streams），这时顺手延（follow_live）；没开页面时不延，
    # 下次打开一下子延到最新、该接的新文件也接上，结果一样（出片前先停下来，跟直播重算候选时照样留着它）。
    # 自己停下的记 live_follow_end {at, why}：done 直播录完了（接收端记了下播、没再变长 FOLLOW_IDLE_SEC；没记下播的等断流重连 follow_wait_sec 也没接上）、
    # idle 文件还说在跟、却一直没变长（录播姬停了、跟直播的任务暂停着）、finish 点了出片、parts 最后一段不在这场直播的文件里
    def follow_wait_sec() -> float:
        """断流以后等多久重新开播：同一场的下一个文件最晚在上一个结束后 merge_gap_sec 开始（stream.groups），再多等 FOLLOW_IDLE_SEC（录播姬建文件、接收端接上要一会儿）。"""
        return float(cfg["review"].get("merge_gap_sec", 300)) + FOLLOW_IDLE_SEC

    def _last_rid(c: dict, r: Recording) -> str:
        return (c["parts"][-1].get("rid") if c.get("parts") else None) or r.id

    def _extend_last(c: dict, t: float) -> bool:
        """最后一段的结尾往后延到 t（只延不缩：探测一时失败拿到的旧时长不会把出点拉回去）；最后一段在这条自己的文件里时 end 跟着变。返回改没改。"""
        t = round(t, 2)
        last = c["parts"][-1] if c.get("parts") else None
        if t <= (last["e"] if last else c["end"]) + 0.05:
            return False
        if last:
            last["e"] = t
        if not last or not last.get("rid"):
            c["end"] = t
        return True

    def _stop_follow(c: dict, why: str) -> None:
        c.pop("live_follow", None)
        c["live_follow_end"] = {"at": round(time.time(), 3), "why": why}

    def _order(r: Recording, g: list | None = None) -> list[Recording]:
        """这场直播的录播文件，从早到晚（持续切断流重连后接到后面的文件里）。"""
        return [x for x, _ in (g or stream.group_of(cfg, r.id, live=True) or [(r, 0.0)])]

    def follow_live(r: Recording, g: list | None = None) -> None:
        """这个录播文件里持续切的候选：最后一段延到它那个文件录到的地方；同一场后面又有了新文件（断流重连）就接过去；
        录完了 / 一直没变长就停下。没有持续切的候选不探测文件。g：这场的文件（stream_detail 算好了的，省得再归一次组）。"""
        if not any(c.get("live_follow") for c in store.load(r)["candidates"]):
            return
        g = g or stream.group_of(cfg, r.id, live=True) or [(r, 0.0)]
        order, starts = _order(r, g), {x.id: t for x, t in g}
        at = {x.id: k for k, x in enumerate(order)}
        edges: dict[str, float] = {}
        lives: dict[str, bool] = {}

        def edge(x: Recording) -> float:  # 正在录的现探测（这次每个文件只探测一次）；录完了是收尾时写进 meta.json 的最终时长
            if x.id not in edges:
                edges[x.id] = x.duration
            return edges[x.id]

        def live(x: Recording) -> bool:
            if x.id not in lives:
                lives[x.id] = stream.following(x)
            return lives[x.id]

        now, stopped = time.time(), []
        with store.locked(r):
            doc, changed = store.load(r), False
            for c in doc["candidates"]:
                lf = c.get("live_follow")
                if not lf:
                    continue
                changed = True
                k = at.get(_last_rid(c, r))
                if k is None:  # 最后一段在别的场次的文件里（人并进来的）：没法再跟
                    _stop_follow(c, "parts")
                    stopped.append(c)
                    continue
                if _extend_last(c, edge(order[k])):
                    lf["grew"] = round(now, 3)
                # 断流重连：这个文件后面又有了新文件（录播姬一个房间同时只写一个文件，这个文件不会再长了），接过去接着跟
                for j in range(k + 1, len(order)):
                    nx = order[j]
                    if edge(nx) < cut.MIN_PART_SEC + 0.05:
                        if live(nx):
                            break  # 新文件刚开、还不到半秒：下次再接
                        continue  # 录完了也不到半秒（一闪就断的）：跳过它
                    c["parts"] = [dict(p) for p in cut.parts_of(c)] + [{"rid": nx.id, "s": 0.0, "e": round(edge(nx), 2)}]
                    lf["grew"] = round(now, 3)
                    k = j
                tgt = order[k]
                if live(tgt):
                    idle = now - lf.get("grew", lf.get("at", now))
                else:  # 录完了：从它录完的那一刻算（没开着页面、隔了很久才打开时，别再「等断流重连」好几分钟）
                    idle = now - max(lf.get("at", 0.0), (starts.get(tgt.id) or now) + edge(tgt))
                ended = stream.ended_at(tgt) is not None  # 接收端记了下播：不用等断流重连
                if idle > (FOLLOW_IDLE_SEC if ended else follow_wait_sec()):
                    _stop_follow(c, "done" if ended or not live(tgt) else "idle")
                    stopped.append(c)
            if changed:
                store.save(r, doc)
    def _follow_tail(r: Recording, c: dict, parts: list[dict]) -> list[dict]:
        """持续切中页面发来的 parts（改了入点、剪掉一段）：最后一段的结尾、断流重连后接上的那几段以服务器的为准
        （页面上那份可能是 20 秒前的，别拿它把延出去的又拉回来、把接上的新文件那段丢掉）。"""
        rid_of = lambda x: x.get("rid") or r.id  # noqa: E731
        cur = cut.parts_of(c)
        ks = [k for k, x in enumerate(cur) if rid_of(x) == rid_of(parts[-1])]
        if not ks:
            return parts
        parts[-1]["e"] = max(parts[-1]["e"], cur[ks[-1]]["e"])
        return parts + [dict(x) for x in cur[ks[-1] + 1:]]

    def _follow_target(r: Recording, c: dict) -> Recording:
        """持续切跟着的是最后一段所在的文件（断流重连后接到了后面的文件）。"""
        rid = _last_rid(c, r)
        if rid == r.id:
            return r
        try:
            return rec(rid)
        except HTTPException:
            return r

    @app.put("/api/recs/{rid}/cands/{cid}/live_follow")
    def live_follow(rid: str, cid: str, body: LiveFollow):
        """持续切。on = 出点跟着直播走：马上延到现在录到的地方（断流重连过的接到新文件里），之后页面每次拉场次信息时接着延（follow_live）；
        off = 停在现在录到的地方（之后人再往回调到真正说完的地方）。"""
        r = rec(rid)
        before = cand_or_404(r, cid)
        g = stream_of(rid)
        order = _order(r, g)
        k = next((i for i, x in enumerate(order) if x.id == _last_rid(before, r)), None)
        if body.on:
            if before.get("source") == "collection":
                raise HTTPException(400, "合集不能持续切")
            if k is None:
                raise HTTPException(400, "这条的最后一段不在这场直播的录播文件里，没法跟着直播往后延")
            if not any(stream.following(x) for x in order[k:]):
                raise HTTPException(400, "这个录播文件已经录完了（下播了，或者断流以后没再接上）：出点没法再跟着直播走")
        tgt = order[k] if k is not None else r
        edge, now = (tgt.duration if stream.following(tgt) else 0.0), round(time.time(), 3)

        def apply(c: dict):
            if body.on:
                if not c.get("live_follow"):
                    if "ai_range" not in c:  # 和改起止一样：第一次动就记下 AI 原来的范围（「恢复 AI 的范围」用）
                        c["ai_range"] = [c["start"], c["end"]]
                    ps = cut.parts_of(c)
                    c["live_follow"] = {"at": now, "from": c["end"], "len0": round(sum(p["e"] - p["s"] for p in ps), 2), "grew": now}
            elif c.pop("live_follow", None) is None:
                return  # 本来就没在跟（被自动停了、另一个页面先停了）：出点不动
            c.pop("live_follow_end", None)
            if edge and _extend_last(c, edge) and body.on:
                c["live_follow"]["grew"] = now

        c = store.update(r, cid, apply)
        if body.on:
            follow_live(r, g)  # 断流重连过的：马上接到新文件里
            c = store.get(r, cid)
        return c

    def bridge(g: list[tuple[Recording, float]], rid_a: str, rid_b: str) -> list[dict] | None:
        """同一场里从 rid_a 到 rid_b（后面的）每个接口都是接着录的（cut.contiguous，录播姬自动分段）：返回夹在中间的整个文件各一段；
        不是（断流重连丢了一段、顺序反了）返回 None。"""
        ids = [r.id for r, _ in g]
        if rid_a not in ids or rid_b not in ids or ids.index(rid_b) <= ids.index(rid_a):
            return None
        chain = [r for r, _ in g][ids.index(rid_a):ids.index(rid_b) + 1]
        if not all(cut.contiguous(a, b) for a, b in zip(chain, chain[1:])):
            return None
        return [{"rid": r.id, "s": 0.0, "e": round(r.duration, 3)} for r in chain[1:-1]]

    @app.post("/api/recs/{rid}/cands/{cid}/merge")
    def merge(rid: str, cid: str, body: MergeBody):
        """把同一场直播里后面的一条候选并进这一条：同一个文件里连成一段（中间的内容也留着，不要的再剪掉）；
        跨文件的：中间都是接着录的（录播姬自动分段）也把中间补上（前一个文件到结尾、夹着的文件整个、后一个从开头），出片时无缝接上，
        断流重连的成为两段、出片时用转场接上。被并进来的那条标 merged（不显示），拆分时恢复。"""
        ra = rec(rid)
        a = store.get(ra, cid)
        rid_b, _, cid_b = body.key.partition("/")
        rb = rec(rid_b)
        try:
            b = store.get(rb, cid_b)
        except KeyError as e:
            raise HTTPException(404, f"没有 {body.key}") from e
        g = stream_of(rid)
        off = {x.id: t for x, t in g}
        if rid_b not in off:
            raise HTTPException(400, "不是同一场直播")
        if (rid_b, cid_b) == (rid, cid) or off[rid_b] + b["start"] < off[rid] + a["start"]:
            raise HTTPException(400, "只能并入后面的候选")
        if "merged" in (a.get("status"), b.get("status")):
            raise HTTPException(400, "已经并进别的候选了")
        pa = [{**x, "rid": x.get("rid") or rid} for x in cut.parts_of(a)]
        pb = [{**x, "rid": x.get("rid") or rid_b} for x in cut.parts_of(b)]
        if body.keep_gap:  # 按时间排好，挨着 / 重叠的才连成一段，中间没人要的部分不带上
            joined: list[dict] = []
            for x in sorted(pa + pb, key=lambda x: off.get(x["rid"], 0.0) + float(x["s"])):
                if joined and joined[-1]["rid"] == x["rid"] and float(x["s"]) - joined[-1]["e"] < cut.JOIN_GAP:
                    joined[-1]["e"] = max(joined[-1]["e"], x["e"])
                else:
                    joined.append(dict(x))
            pa, pb = joined, []
        elif pa[-1]["rid"] == pb[0]["rid"]:  # 同一个文件：接成一段
            pa[-1]["e"] = max(pa[-1]["e"], pb[0]["e"])
            pb = pb[1:]
        else:  # 跨文件：中间都是接着录的（录播姬自动分段），就和同一个文件一样把中间补上，出片时无缝接上
            mid = bridge(g, pa[-1]["rid"], pb[0]["rid"])
            if mid is not None:
                pa[-1]["e"] = round(rec(pa[-1]["rid"]).duration, 3)
                pb[0]["s"] = 0.0
                pa += mid
        try:
            parts = cut.validate(ra, pa + pb)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

        def own(c: dict):
            c.setdefault("ai_range", [c["start"], c["end"]])
            c["merged_from"] = (c.get("merged_from") or [{**snapshot(c), "id": cid}]) + [
                {**snapshot(b), "rid": rid_b, "id": cid_b}]
            c["start"], c["end"] = cut.own_range(ra, parts)
            c["parts"] = parts if len(parts) > 1 else None
            c["summary"] = "；".join(x for x in (c.get("summary"), b.get("summary")) if x)
            c.pop("dropped", None)

        out = store.update(ra, cid, own)
        store.update(rb, cid_b, lambda c: c.update(status="merged", merged_into=f"{rid}/{cid}",
                                                   merged_status=c.get("status", "pending")))
        return out

    @app.post("/api/recs/{rid}/cands/{cid}/split")
    def split(rid: str, cid: str):
        """合并出来的候选拆回原来的几条：第一条恢复到这条上，被并进来的恢复原状，定稿时自动合并的另建新候选。"""
        r = rec(rid)
        a = store.get(r, cid)
        snaps = a.get("merged_from")
        if not snaps:
            raise HTTPException(400, "这条不是合并出来的")
        key = f"{rid}/{cid}"
        for sn in snaps[1:]:
            rr = rec(sn.get("rid") or rid)
            with store.locked(rr):
                doc = store.load(rr)
                old = next((c for c in doc["candidates"] if sn.get("id") and c["id"] == sn["id"]
                            and c.get("merged_into") == key), None)
                if old:
                    old["status"] = old.pop("merged_status", "pending")
                    old.pop("merged_into", None)
                else:
                    n = max([int(c["id"][1:]) for c in doc["candidates"] if c["id"][1:].isdigit()] + [0]) + 1
                    doc["candidates"].append({
                        **{k: v for k, v in sn.items() if k not in ("rid", "id")}, "id": f"c{n:02d}", "status": "pending",
                        "score": a.get("score", 0), "signals": a.get("signals", {}),
                    })
                    doc["candidates"].sort(key=lambda c: c["start"])
                store.save(rr, doc)

        def restore(c: dict):
            first = {k: v for k, v in snaps[0].items() if k not in ("rid", "id")}
            for k in ("parts", "merged_from", "ai_range"):
                c.pop(k, None)
            c.update(first)
            if c.get("source") == "merged":
                c["source"] = "llm"

        return store.update(r, cid, restore)

    @app.post("/api/recs/{rid}/cands/{cid}/preview_cut")
    def preview_cut(rid: str, cid: str):
        """成片效果预览（低清，多段按转场拼好、压上字幕），排进渲染队列。"""
        r = rec(rid)
        store.get(r, cid)

        def run(log):
            res = render.render_cut_preview(r, store.get(r, cid), log=log)
            store.update(r, cid, lambda x: x.update(cut_preview=res))

        return jobs.submit(f"{rid}/{cid}/cut", run)

    @app.get("/api/recs/{rid}/previews")
    def preview_state(rid: str, cid: str = ""):
        """后台补预览做到哪了：还缺哪几条、队列里这场的任务状态（审核页面没预览时轮询，好了自动换上）。
        cid = 页面上正在看的那条（清过预览的场次只补它）。"""
        r = rec(rid)
        ensure_previews(r, cid)  # 上一轮做完以后又出了新候选 / 改了起止的，接着排上
        cands = store.load(r)["candidates"]
        missing = [c["id"] for c in cands if need_preview(r, c)]
        failed = {c["id"]: preview_failed[f"{rid}/{c['id']}"][2] for c in cands
                  if f"{rid}/{c['id']}" in preview_failed and not render.preview_ok(r, c)
                  and preview_failed[f"{rid}/{c['id']}"][:2] == (c["start"], c["end"])}
        j = previews.jobs.get(f"{rid}/previews") or {}
        return {"missing": missing, "failed": failed, "state": j.get("state"), "last": (j.get("log") or [""])[-1]}

    @app.post("/api/streams/{rid}/previews")
    def previews_every(rid: str):
        """「截全部预览」（审核页面播放器下面的按钮）：这场每个文件里没落选、还没有可用预览的候选排进后台一条条截。
        平时（处理录播、打开一场）不整场截，
        看预览时现截那一条；清过预览的场次（storage.lazy_previews）人点了也截。"""
        n = 0
        for r, _ in stream_of(rid):
            todo = [c for c in store.load(r)["candidates"] if need_preview(r, c)]
            if todo and AUTO_PREVIEW and not previews.closing:
                preview_all.add(r.id)
                if ensure_previews(r) is not None:
                    n += len(todo)
                else:
                    preview_all.discard(r.id)
        return {"queued": n}

    @app.post("/api/player")
    def player_report(body: PlayerReport):
        """审核页面报告：人选的播放器（prefer）、这个浏览器播不播得了某个录播文件的原片（rid + ok）。
        要看预览了（选了「预览」、原片播不了）就把这个文件的预览排进后台整场补；原片能播的不补（见 previews_wanted）。"""
        if body.prefer in ("src", "preview"):
            player["prefer"] = body.prefer
        r = None
        if body.rid:
            r = rec(body.rid)
            if body.ok is False:
                player["bad"][r.id] = {"at": round(time.time(), 3), "why": body.why[:200]}
            elif body.ok:
                player["bad"].pop(r.id, None)
        if r is not None and previews_wanted(r):
            ensure_previews(r)
        return {"prefer": player["prefer"], "bad": sorted(player["bad"]), "previews": bool(r is not None and previews_wanted(r))}

    @app.get("/api/recs/{rid}/cands/{cid}")
    def cand_get(rid: str, cid: str):
        r = rec(rid)
        try:
            c = store.get(r, cid)
        except KeyError as e:
            raise HTTPException(404, f"没有候选 {cid}") from e
        if c.get("preview") and not (r.work / c["preview"].get("file", "")).is_file():
            c["preview"] = None  # 同 stream_detail：文件没了就当没有
        return c

    @app.post("/api/recs/{rid}/cands/{cid}/preview")
    def preview(rid: str, cid: str):
        r = rec(rid)
        c = store.get(r, cid)
        p = render.render_preview(r, c, force=True)
        preview_failed.pop(f"{rid}/{cid}", None)
        return store.update(r, cid, lambda x: x.update(preview=p))

    @app.get("/api/models")
    def models():
        """起标题可选的模型和 key 来源、提示词、风格（下拉框用）。"""
        return {"title": llm.choices(cfg), "default": cfg["llm"]["title"],
                "prompts": prompts.listing(cfg)["title"],
                "styles": [{"key": st["key"], "name": st["name"], "source": st["source"]} for st in styles.listing(cfg)],
                "style_default": styles.default_ref(cfg)}

    def style_arg(style: str | None) -> str | None:
        """起标题临时换的风格：None / "" = 这一场的风格。"""
        if style and not styles.find(cfg, style):
            raise HTTPException(400, f"没有风格「{style}」")
        return style or None

    def prompt_arg(prompt: str | None) -> str | None:
        """起标题的提示词：None = 配置里的，"" = 内置。"""
        if prompt and prompt != cfg["prompts"].get("title"):
            raise HTTPException(400, f"没有叫 {prompt} 的起标题提示词")
        return prompt

    def model_arg(model: str | None) -> str | None:
        if model and model not in cfg["models"]:
            raise HTTPException(400, f"没有叫 {model} 的模型")
        return model or None

    @app.post("/api/recs/{rid}/cands/{cid}/titles")
    def titles(rid: str, cid: str, model: str | None = None, prompt: str | None = None, style: str | None = None):
        """重新起标题：只换 AI 的候选（titles），人写的最终标题 / 封面字 / 简介（chosen_title / cover_text / desc）一个都不动
        。要用 AI 的在审核页面点「应用」。style：给这一条临时换风格（只影响标题）。"""
        r = rec(rid)
        try:
            return titles_now(r, cid, model, prompt, style)
        except title.NoTranscript as e:  # 整条还没转写（直播中切得早）：说清楚，不调模型
            raise HTTPException(400, str(e)) from e
        except llm.LLMError as e:
            hit = outage.of_exc(e)
            if hit:  # 云端服务没钱 / 失败：记下来，点「继续」时补起这条的标题
                c = store.get(r, cid)
                outage.report(cfg, hit["provider"], hit["kind"], hit["message"], model=hit["model"],
                              affected={"key": f"{rid}/{cid}/titles", "type": "titles",
                                        "what": f"起标题 {cid}「{(c.get('title') or '')[:20]}」",
                                        "redo": {"type": "titles", "rid": rid, "cid": cid, "model": model,
                                                 "prompt": prompt, "style": style}})
                raise HTTPException(502, f"{e}。{outage.help_text(hit['kind'], hit['provider'])}，弄好后在「运行状态」点"
                                         f"「{outage.BUTTON[hit['kind']]}」会补起这条的标题") from e
            raise HTTPException(502, str(e)) from e

    def titles_now(r: Recording, cid: str, model: str | None, prompt: str | None, style: str | None) -> dict:
        c = store.get(r, cid)
        res = title.generate(r, c, force=True, model=model_arg(model), prompt=prompt_arg(prompt), style=style_arg(style))

        return store.update(r, cid, lambda x: x.update(titles=res))

    @app.get("/api/recs/{rid}/cands/{cid}/text")
    def cand_text(rid: str, cid: str):
        """审核页面还没有 AI 标题候选时（直播中切的、整条还没转写）简介框里先填上它：标题和简介不靠 AI 候选，任何时候都能自己写。"""
        r = rec(rid)
        c = store.get(r, cid)
        out = pipeline.clip_text(r, c)
        out["auto_desc"] = pipeline.clip_desc(r, {k: v for k, v in c.items() if k != "desc"}, out["title"])
        return out

    @app.post("/api/recs/{rid}/cands/{cid}/check")
    def check(rid: str, cid: str, body: CheckBody):
        """人改过（或自己起）的标题和简介：查违禁词、出处有没有写清、有没有歪曲事实（只提示）。"""
        r = rec(rid)
        return title.review_check(r, store.get(r, cid), body.title, body.desc)

    @app.post("/api/recs/{rid}/cands/{cid}/finish")
    def finish(rid: str, cid: str, force: bool = True, model: str | None = None, prompt: str | None = None,
               style: str | None = None, version: str | None = None, sc: bool | None = None):
        """出片。version：出哪一版（sub 字幕版 / nosub 无字幕版 / danmaku 弹幕版 / danmaku_nosub 弹幕无字幕版，render.VERSIONS），各存各的文件；
        sc = false 这次不贴 SC 卡片（出片那一行的「SC：不贴」，贴哪几张在「成片里的 SC」里勾）。
        version / sc 不给 = 这条单独选的，没选过按设置页「出片默认」（render.finish_choice）。"""
        r = rec(rid)
        store.get(r, cid)
        try:
            render.check_version(version)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return submit_finish(r, cid, force, model, prompt, style, version, sc)

    def submit_finish(r: Recording, cid: str, force: bool, model: str | None, prompt: str | None, style: str | None,
                      version: str | None, sc_on: bool | None = None) -> dict:
        c = store.get(r, cid)
        ch = render.finish_choice(cfg, c)  # 没给的按这条单独选的 / 全局，排队时就定下来（重新排上时照这次的）
        version = version or render.version_of(ch["subs"], ch["danmaku"])
        sc_on = ch["sc"] if sc_on is None else sc_on
        m, pr, st, ver = model_arg(model), prompt_arg(prompt), style_arg(style), render.check_version(version)
        if c.get("live_follow"):  # 持续切中点了出片：停在现在录到的地方再出（不然排队等着的时候出点还在变）
            tgt = _follow_target(r, c)
            edge = tgt.duration if stream.following(tgt) else 0.0

            def stop(x: dict):
                if x.get("live_follow"):
                    if edge:
                        _extend_last(x, edge)
                    _stop_follow(x, "finish")

            c = store.update(r, cid, stop)

        def run(log):
            gap = untranscribed(r, store.get(r, cid))  # 排队等到开始做的时候再看：这会儿转写可能已经跟上了
            if gap >= 1:
                log(f"注意：这条里有 {gap:.0f} 秒转写还没跟上（跟直播时每 {live_chunk_sec(cfg) / 60:.0f} 分钟转写一块），"
                    "那一段出片没有字幕，起标题也看不到那段说了什么；转写跟上以后重新渲染就有了", "warn")
            return pipeline.finish_clip(r, cid, force=force, log=log, title_model=m, title_prompt=pr, title_style=st,
                                        version=ver, sc_on=sc_on)

        return jobs.submit(f"{r.id}/{cid}", run,
                           redo={"type": "finish", "rid": r.id, "cid": cid, "force": force, "model": model, "prompt": prompt,
                                 "style": style, "version": ver, "sc": sc_on},
                           what=f"出片 {cid}「{(c.get('chosen_title') or c.get('title') or '')[:20]}」")

    def submit_draft(r: Recording, cid: str, force: bool) -> dict:
        """这条用火山重新识别出字幕草稿：排进出片队列（要送至少 3 分钟音频、等二三十秒），key 是 <rid>/<cid>/draft。"""
        c = store.get(r, cid)
        return jobs.submit(f"{r.id}/{cid}/draft",
                           lambda log: subdraft.clip_draft(r, store.get(r, cid), force=force, log=log, source="asr"),
                           redo={"type": "draft", "rid": r.id, "cid": cid, "force": force},
                           what=f"字幕草稿 {cid}（火山重新识别）「{(c.get('chosen_title') or c.get('title') or '')[:20]}」")

    def cand_or_404(r: Recording, cid: str) -> dict:
        try:
            return store.get(r, cid)
        except KeyError as e:
            raise HTTPException(404, f"没有候选 {cid}") from e

    def output_list(r: Recording, c: dict) -> list[dict]:
        """出片记录（新的在后面），每条加上设置的说明（params_text）。"""
        rows = render.output_rows(r, c)
        for o in rows:
            o["params_text"] = render.params_text(o)
        return rows

    def dm_state(r: Recording, c: dict) -> dict:
        from .. import danmaku_render as dr

        mine = {k: v for k, v in (c.get("dm_opts") or {}).items() if k in dr.OPT_KEYS}  # 老候选里的 sc（侧栏开关）不认了
        # 时间偏移三层：全局（default）→ 本场的（stream_offset，None = 这场还没调过）→ 这一条以前单独设的（opts 里的 offset）；offset_src 说用的是哪层
        return {"opts": mine, "effective": dr.opts_of(cfg, c, r), "default": dr.opts_of(cfg, {}),
                "stream_offset": dr.stream_offset(r), "offset_src": dr.offset_src(r, c),
                "limits": dr.LIMITS, "names": dr.NAMES}

    def set_stream_offset(r: Recording, offset: float | None) -> None:
        """整场一起改弹幕时间偏移：这场直播（和本场成员同一种归组，只转写过的文件也算）每个录播文件存一份。"""
        g = [x for x, _ in stream.group_of(cfg, r.id, all_recs=True) or []]
        if r.id not in {x.id for x in g}:
            g.append(r)
        for x in g:
            store.set_dm_offset(x, offset)

    @app.get("/api/recs/{rid}/cands/{cid}/versions")
    def versions(rid: str, cid: str):
        """这条候选的几种成片（字幕版 / 无字幕版 / 弹幕版 / 弹幕无字幕版）出过没有、什么时候出的、字幕出完又改过没有、弹幕版画了几条；
        出片记录（每出一次片一条，旧的不覆盖）；弹幕版的设置（这一条单独改的、实际会用的、设置页的默认）。"""
        r = rec(rid)
        c = cand_or_404(r, cid)
        return {"versions": render.versions(r, c), "latest": render.latest_version(r, c), "default": render.DEFAULT_VERSION,
                "outputs": output_list(r, c), "dm": dm_state(r, c)}

    @app.get("/api/recs/{rid}/cands/{cid}/dm_overlay")
    def dm_overlay(rid: str, cid: str):
        """审核页面播放器上叠的弹幕：和出弹幕版同一套排法、这一条的弹幕设置，
        成片时间 + 这个文件里各段的位置，页面按播放位置换算着画（danmaku_render.overlay）。只管看，不出片、不改设置。"""
        from .. import danmaku_render as dr

        r = rec(rid)
        c = cand_or_404(r, cid)
        try:
            return dr.overlay(r, c, render.out_size(r))
        except Exception as e:  # noqa: BLE001 — 只是看，读不到弹幕就告诉页面，不影响别的
            raise HTTPException(500, f"弹幕排不出来：{str(e)[:200]}") from e

    @app.put("/api/recs/{rid}/cands/{cid}/notes")
    def set_notes(rid: str, cid: str, body: NotesBody):
        """存这一条的说明文字（画面上方叠的一句话，notes.py）：整个换掉；出片（字幕版、无字幕版、弹幕版、预览成片效果）和字幕草稿才用。"""
        from .. import notes

        r = rec(rid)
        cand_or_404(r, cid)
        try:
            new = notes.clean(body.notes, r.id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

        def apply(c: dict):
            if new:
                c["notes"] = new
            else:
                c.pop("notes", None)

        return {"notes": store.update(r, cid, apply).get("notes", [])}

    @app.put("/api/recs/{rid}/cands/{cid}/dm_opts")
    def dm_opts(rid: str, cid: str, body: DmOptsBody):
        """改这一条出弹幕版的设置（弹幕区大小、滚动弹幕开关、滚动速度、不透明度、字号、行距、同屏条数）：只传要改的几项，
        和之前改过的合在一起存进候选的 dm_opts；opts = null 恢复默认（设置页里的；本场的时间偏移不动）。改了要重新出弹幕版才生效（新的一条出片记录）。
        时间偏移（offset）改的是这场直播共用的：
        存进这场每个录播文件（set_stream_offset），这一条以前单独设的偏移去掉、跟本场；这场别的片段没单独设过的跟着变。
        offset = null：只去掉这一条以前单独设的偏移（跟本场），本场的不动。"""
        from .. import danmaku_render as dr

        r = rec(rid)
        cand_or_404(r, cid)
        raw = None if body.opts is None else dict(body.opts)
        drop = raw is not None and "offset" in raw and raw["offset"] is None
        if drop:
            raw.pop("offset")
        try:
            new = None if raw is None else dr.clean_opts(raw)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        off = None if new is None else new.pop("offset", None)
        if off is not None:
            set_stream_offset(r, off)

        def apply(c: dict):
            if new is None:
                c.pop("dm_opts", None)
                c.pop("dm_tfix", None)
                return
            mine = dict(c.get("dm_opts") or {})
            if off is not None or drop:  # 跟本场：以前单独设的偏移不要了（dm_tfix 只管单独设的偏移，一起去掉）
                mine.pop("offset", None)
                c.pop("dm_tfix", None)
            merged = {k: v for k, v in {**mine, **new}.items() if k in dr.OPT_KEYS}  # 去掉不认的老设置（sc）
            dflt = dr.opts_of(cfg, {})
            merged = {k: v for k, v in merged.items() if v != dflt.get(k)}  # 和默认一样的不存（默认改了跟着变）
            if merged:
                c["dm_opts"] = merged
            else:
                c.pop("dm_opts", None)

        return dm_state(r, store.update(r, cid, apply))

    @app.put("/api/streams/{rid}/dm_offset")
    def dm_offset(rid: str, body: DmOffsetBody):
        """直接改这场直播的弹幕时间偏移（null = 这场不单独设了，回到设置页的全局值）；单独设过偏移的片段（11-22 以前的）不受影响。
        返回 {offset: 本场的（None = 跟全局）, default: 全局的}。"""
        from .. import danmaku_render as dr

        r = rec(rid)
        if body.offset is not None:
            try:
                dr.clean_opts({"offset": body.offset})
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        set_stream_offset(r, body.offset)
        return {"offset": dr.stream_offset(r), "default": dr.opts_of(cfg)["offset"]}

    def draft_state(r: Recording, c: dict) -> dict:
        st = subdraft.status(r, c)
        j = jobs.jobs.get(f"{r.id}/{c['id']}/draft")
        st["job"] = {k: j[k] for k in ("state", "log") if k in j} if j else None
        return st

    @app.get("/api/recs/{rid}/cands/{cid}/draft")
    def draft_get(rid: str, cid: str):
        """「② 标题与出片」里「字幕草稿」那一行：有没有 draft.ass、从哪来、在 Aegisub 里改过没有、重新识别排着没有。"""
        r = rec(rid)
        return draft_state(r, cand_or_404(r, cid))

    @app.post("/api/recs/{rid}/cands/{cid}/draft")
    def draft_make(rid: str, cid: str, body: DraftBody):
        """单独给这条出字幕草稿。
        review：用审核过的字幕马上出（不送火山，不用先出片）；asr：排进出片队列让火山重新识别（约半分钟、4 分钱）。
        选的来源记进候选的 draft_source（和设置一样就去掉），之后出片顺手出草稿也按它，重新识别的不会被审核过的字幕盖掉。
        draft.ass 在 Aegisub 里改过、这次要重写的，原来那份先另存成 draft.改过-<时间>.ass。"""
        from ..config import load_secrets

        r = rec(rid)
        cand_or_404(r, cid)
        if body.source not in subdraft.SOURCES:
            raise HTTPException(400, f"字幕草稿的来源只能是 {' / '.join(subdraft.SOURCES)}")
        for key, what in ((f"{rid}/{cid}", "出片"), (f"{rid}/{cid}/draft", "重新识别字幕草稿")):
            j = jobs.jobs.get(key)
            if j and j["state"] in ("queued", "running"):
                raise HTTPException(409, f"这条正在{what}，等做完再出草稿")
        if body.source == "asr" and not (load_secrets(cfg=r.cfg).get("volcengine") or {}).get("api_key"):
            raise HTTPException(400, "没有火山引擎的密钥：重新识别要它（在左边「设置」里填），也可以用审核过的字幕出")
        pin = None if body.source == subdraft.source_of(r.cfg) else body.source
        c = store.update(r, cid, lambda x: x.update(draft_source=pin) if pin else x.pop("draft_source", None))
        if body.source == "asr":
            submit_draft(r, cid, body.force)
            return draft_state(r, store.get(r, cid))
        logs: list[str] = []
        try:
            subdraft.clip_draft(r, c, log=logs.append, source="review")
        except Exception as e:  # noqa: BLE001 — 页面上说清楚哪里不行
            raise HTTPException(400, f"字幕草稿没出成：{e}") from e
        return {**draft_state(r, store.get(r, cid)), "log": logs}

    @app.post("/api/recs/{rid}/cands/{cid}/draft/open")
    def draft_open(rid: str, cid: str, request: Request):
        """在这台电脑的资源管理器里选中 draft.ass（还没有就打开这条的文件夹），方便拖进 Aegisub。"""
        local_only(request)
        r = rec(rid)
        cand_or_404(r, cid)
        f = r.p("clips", cid, "draft.ass")
        if not f.is_file() and not f.parent.is_dir():
            raise HTTPException(404, "这条还没有文件夹：先出草稿或出片")
        reveal_file(f if f.is_file() else f.parent)
        return {"ok": True, "path": str(f if f.is_file() else f.parent)}

    @app.post("/api/recs/{rid}/cands/{cid}/outputs/{oid}/open")
    def output_open(rid: str, cid: str, oid: str, request: Request):
        """在这台电脑的资源管理器里选中这条出片记录的成片（oid = latest：最近出的、文件还在的那条），方便直接拖走、拷走。
        成片已经删了 / 清理掉的打开这条的文件夹。"""
        local_only(request)
        r = rec(rid)
        c = cand_or_404(r, cid)
        o = render.latest_output(r, c) if oid == "latest" else render.find_output(r, c, oid)
        if not o:
            raise HTTPException(404, "这条还没出片" if oid == "latest" else f"没有出片记录 {oid}")
        f = render.output_path(r, o)
        if not f.is_file() and not f.parent.is_dir():
            raise HTTPException(404, "成片和这条的文件夹都不在了")
        try:
            reveal_file(f if f.is_file() else f.parent)
        except OSError as e:
            raise HTTPException(400, f"打不开文件夹：{e}") from None
        return {"ok": True, "path": str(f if f.is_file() else f.parent), "n": o.get("n")}

    @app.delete("/api/recs/{rid}/cands/{cid}/outputs/{oid}")
    def delete_output(rid: str, cid: str, oid: str):
        """删一条出片记录和它的文件（页面上要点两次确认）。"""
        r = rec(rid)
        c = cand_or_404(r, cid)
        if not render.find_output(r, c, oid):
            raise HTTPException(404, f"没有出片记录 {oid}")
        j = jobs.jobs.get(f"{rid}/{cid}")
        if j and j["state"] in ("queued", "running"):
            raise HTTPException(409, "这条正在出片，等出完再删")
        try:
            gone = pipeline.delete_output(r, cid, oid)
        except OSError as e:
            raise HTTPException(409, str(e)) from e
        c = store.get(r, cid)
        return {"deleted": gone["id"], "outputs": output_list(r, c), "versions": render.versions(r, c)}

    def sc_groups(r: Recording, c: dict) -> tuple[list[dict], list[dict]]:
        """这条候选能贴的两组 SC：这段回应的（of_cand，开始念时贴）、这段时间发出的（sent_in，这里没念的，发出时贴）。"""
        items = sc.of_cand(r, c)
        try:
            sent = sc.sent_in(r, c, {it["key"] for it in items}) if sc.enabled(cfg) else []
        except (OSError, ValueError, KeyError):
            sent = []
        return items, sent

    @app.get("/api/recs/{rid}/cands/{cid}/sc")
    def sc_info(rid: str, cid: str):
        """这条候选成片里能贴的 SC 和贴哪几张（审核页面右边「成片里的 SC」），两组：
        items = 这段回应的（回应SC 候选自己的 + 规则比对到的 + 人认的），在开始念的时候贴；sent = 这段时间发出的、这条片段里没念的，
        在发出的时候贴，默认都不贴。每条的 on（贴不贴）、default（默认贴不贴）、card（贴不贴得出来：不贴、或者挨太近
        不贴的是 null）、card_sec（贴几秒）；items 还有 own（是不是这条候选自己的 SC）、at（成片里第几秒开始念），sent 还有 at（成片里第几秒发出）、
        elsewhere（规则认为念在哪）、banned（有违禁词，不贴）。整条的 on（有没有要贴的）、all / sent_all（这一组全贴）、
        set（人改过，能恢复默认）；nearby = 片段开头之前 window 秒里发的、规则没认出在这里念的（人在这里认）。"""
        r = rec(rid)
        c = cand_or_404(r, cid)
        items, sent = sc_groups(r, c)
        shown = {x["key"]: x for x in sc.cards(r, c)}
        order = list(shown)
        own = sc.own_key(c)

        def card(it: dict) -> dict:
            k = it["key"]
            return {"card": order.index(k) if k in shown else None,
                    "card_sec": round(shown[k]["until"] - shown[k]["at"], 1) if k in shown else None}

        keys = ("key", "rid", "user", "uid", "price", "text", "t", "read", "at", "how", "conf")
        rows = [{**{k: it.get(k) for k in keys}, "on": sc.card_wanted(cfg, c, it["key"]), "mosaic": sc.mosaic_wanted(c, it["key"]),
                 "default": sc.default_on(cfg, c, it["key"]), "own": it["key"] == own, "manual": it.get("how") == sc.MANUAL,
                 **card(it)} for it in items]
        skeys = ("key", "rid", "user", "uid", "price", "text", "t", "at", "elsewhere", "banned")
        srows = [{**{k: it.get(k) for k in skeys}, "on": sc.card_wanted(cfg, c, it["key"], sent=True) and not it["banned"],
                  "mosaic": sc.mosaic_wanted(c, it["key"]), "default": False, **card(it)} for it in sent]
        try:
            near = sc.nearby(r, c, {it["key"] for it in items} | {it["key"] for it in sent}) if sc.enabled(cfg) else []
        except (OSError, ValueError, KeyError):
            near = []
        ok = [x for x in srows if not x["banned"]]
        return {"enabled": sc.enabled(cfg), "on": bool(shown), "default": sc.default_on(cfg, c),
                "all": bool(rows) and all(x["on"] for x in rows), "sent_all": bool(ok) and all(x["on"] for x in ok),
                "set": isinstance(c.get("sc_card"), bool) or bool(c.get("sc_pick")) or "sc_sent" in c,
                "mosaic_all": c.get("sc_mosaic") is True, "mosaic_set": "sc_mosaic" in c or bool(c.get("sc_mosaic_pick")), "items": rows,
                "sent": srows, "sent_sec": sc.sent_sec(cfg), "nearby": near, "window": cfg["sc"].get("window_sec", 600)}

    @app.put("/api/recs/{rid}/cands/{cid}/sc_manual")
    def sc_manual(rid: str, cid: str, body: ScManualBody):
        """人认一条 SC 是在这条片段里念的（规则没对上：只回应没念原文、念得和原文差得多、转写错了）：
        记进候选的 sc_manual（read = null 去掉），之后「这段回应的」里有它（要贴卡片另外勾）、起标题时交代这段在念观众的 SC。"""
        r = rec(rid)
        cand_or_404(r, cid)
        err: list[str] = []

        def apply(c: dict):
            try:
                sc.set_manual(r, c, body.key, body.rid, body.read)
            except ValueError as e:
                err.append(str(e))

        store.update(r, cid, apply)
        if err:
            raise HTTPException(400, err[0])
        return sc_info(rid, cid)

    @app.put("/api/recs/{rid}/cands/{cid}/sc_card")
    def sc_card(rid: str, cid: str, body: ScCardBody):
        """开关这条候选成片里的 SC 卡片（四种版本都按它；出片时「SC：不贴」就都不贴；改了要重新渲染）：
        不带 key、不带 group：on 是「这段回应的」这一组全贴 / 全不贴（这一组单独勾过的清掉），on = null 整条恢复默认（两组都是）；
        group = "sent"：「这段时间发出的」这一组全贴 / 全不贴；带 key 只改那一条 SC（默认一张都不贴，在这里勾了才贴）。"""
        r = rec(rid)
        c0 = cand_or_404(r, cid)
        items, sent = sc_groups(r, c0)
        read_keys, sent_keys = {it["key"] for it in items}, {it["key"] for it in sent}
        if body.key is not None and body.key not in read_keys | sent_keys:
            raise HTTPException(404, "这条候选的范围里没有这条 SC")
        if body.group not in (None, "sent"):
            raise HTTPException(400, f"不认识的分组 {body.group}：只有 sent（这段时间发出的）")

        def apply(c: dict):
            pick = dict(c.get("sc_pick") or {})
            if body.key is None and body.on is None and body.group is None:  # 整条恢复默认
                for k in ("sc_pick", "sc_card", "sc_sent"):
                    c.pop(k, None)
                return
            if body.key is None and body.group == "sent":
                pick = {k: v for k, v in pick.items() if k not in sent_keys}
                if body.on:
                    c["sc_sent"] = True
                else:
                    c.pop("sc_sent", None)
            elif body.key is None:
                pick = {k: v for k, v in pick.items() if k in sent_keys}
                if body.on is None:
                    c.pop("sc_card", None)
                else:
                    c["sc_card"] = body.on
            else:
                pick.pop(body.key, None)
                is_sent = body.key in sent_keys
                if body.on is not None and body.on != sc.card_wanted(cfg, {**c, "sc_pick": pick}, body.key, sent=is_sent):
                    pick[body.key] = body.on  # 和这一组的设置一样就不单独记
            if pick:
                c["sc_pick"] = pick
            else:
                c.pop("sc_pick", None)

        store.update(r, cid, apply)
        return sc_info(rid, cid)

    def set_mosaic(c: dict, field: str, body: ScMosaicBody) -> None:
        """改打码（SC 卡片 sc_mosaic、弹幕气泡 dm_mosaic）：不带 key 改整条（单独设过的清掉），带 key 只改那一条，和整条一样的不单独记。"""
        if body.key is None:
            c.pop(f"{field}_pick", None)
            if body.on:
                c[field] = True
            else:
                c.pop(field, None)
            return
        pick = dict(c.get(f"{field}_pick") or {})
        pick.pop(body.key, None)
        if body.on is not None and body.on != sc.mosaic_wanted({**c, f"{field}_pick": pick}, body.key, field):
            pick[body.key] = body.on
        if pick:
            c[f"{field}_pick"] = pick
        else:
            c.pop(f"{field}_pick", None)

    @app.put("/api/recs/{rid}/cands/{cid}/sc_mosaic")
    def sc_mosaic(rid: str, cid: str, body: ScMosaicBody):
        """SC 卡片的头像和名字打不打码（内容、金额不打；四种版本的卡片都按它，改了要重新渲染）：
        不带 key 是整条，带 key 只改那一条（这段回应的、这段时间发出的都行）。"""
        r = rec(rid)
        cand_or_404(r, cid)
        store.update(r, cid, lambda c: set_mosaic(c, "sc_mosaic", body))
        return sc_info(rid, cid)

    @app.get("/api/recs/{rid}/frame")
    def frame_png(rid: str, t: float):
        """录播原文件里第 t 秒的一帧（PNG，原分辨率）：看低清预览视频时截图用（看原片时页面直接从播放器里取，就是眼前这一帧）。"""
        r = rec(rid)
        if not r.src.is_file():
            raise HTTPException(404, "找不到录播文件")
        try:
            data = media.grab_frame(cfg, r.src, t)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, f"这一帧没截出来：{e}") from None
        return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.get("/api/recs/{rid}/cands/{cid}/cover")
    def cover_info(rid: str, cid: str):
        """封面和它的候选画面（出封面时抽的那几张，图片在 /files 下）。"""
        r = rec(rid)
        c = cand_or_404(r, cid)
        cv = c.get("cover")
        if not cv:
            return {"cover": None, "choices": []}
        if not cv.get("choices") or not all(r.p(x["file"]).exists() for x in cv["choices"]):
            def fill(x: dict):
                if x.get("cover"):
                    x["cover"]["choices"] = cover.choices_of(r, x)
            c = store.update(r, cid, fill)
            cv = c["cover"]
        return cover_out(r, c)

    @app.put("/api/recs/{rid}/cands/{cid}/cover")
    def cover_repick(rid: str, cid: str, body: CoverBody):
        """换封面画面 / 按现在的封面字重画：只重画 cover.jpg，不调模型、不重新出片。
        还没出过封面的「只出封面」：从录播里抽帧、挑画面（配了看图模型会问一次）、叠字，也不渲染成片；
        这样出的封面标 pre，出片时沿用它（范围变了才重新抽帧）。"""
        r = rec(rid)
        c0 = cand_or_404(r, cid)
        text = None if body.text is None else cover.clean_text(body.text)  # "" = 封面字删光了：重画成不带字的
        if not c0.get("cover"):
            if body.pick is not None or body.bg:
                raise HTTPException(400, "这条还没有封面：先点「只出封面」或者出一次片")
            import copy

            with cover.locked(r, cid):
                tmp = copy.deepcopy(c0)
                t = cover.text_of(r, tmp) if text is None else text
                try:  # 抽帧、问看图模型要几秒：在 store 的锁外面做，最后只把结果写回去
                    cover.make_cover(r, tmp, text=t, force=True)
                except (OSError, RuntimeError) as e:
                    raise HTTPException(500, f"出封面没成：{e}") from e
                cv = {**tmp["cover"], "pre": True}

                def put(c: dict):
                    c["cover"] = cv
                    if text is not None:
                        c["cover_text"] = text
                    cover.remember(r, c, "只出封面")

                c = store.update(r, cid, put)
            return {**cover_out(r, c), "made": True}

        why = "换画面" if body.pick is not None else "换背景图" if body.bg is not None or body.fit else "重画" if text is None else "改封面字" if text else "去掉封面字"

        def apply(c: dict):
            def go():
                cover.repick(r, c, pick=body.pick, text=text, bg=body.bg, fit=body.fit)
                if text is not None:
                    c["cover_text"] = text  # 和审核页面存的封面字一致：之后出片不会因为字不一样又重画
            cover.changing(r, c, why, go)

        try:
            with cover.locked(r, cid):
                c = store.update(r, cid, apply)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return cover_out(r, c)

    def cover_out(r: Recording, c: dict) -> dict:
        """审核页面封面那块要的：封面、候选画面、传过的自己的背景图（带地址）和现在用的哪张、封面历史（最近几版，带地址）、
        封面字的字体 / 字号 / 配色（typo）。"""
        cv = c.get("cover") or {}
        return {"cover": cv, "choices": cv.get("choices") or [], "bg": cover.bg_now(r, c), "fits": cover.FITS,
                "uploads": [{**u, "url": f"/files/{r.id}/{u['file']}"} for u in cover.uploads_of(r, c)],
                "hist": [{**h, "url": f"/files/{r.id}/{h['file']}"} for h in cover.history(r, c)], "hist_keep": cover.HIST_KEEP,
                "typo": cover.typo_view(r, c)}

    @app.put("/api/recs/{rid}/cands/{cid}/cover/typo")
    def cover_typo(rid: str, cid: str, body: TypoBody):
        """封面字的字体 / 字号倍数 / 配色（写了哪项改哪项，null = 恢复默认）：存进这条候选，有封面就只重画封面
        （不调模型、不重新出片；编辑器改过的只改「封面字」那一层）。"""
        r = rec(rid)
        cand_or_404(r, cid)
        changes = body.model_dump(exclude_unset=True)
        if not changes:
            raise HTTPException(400, "没说改字体、字号还是配色")
        if all(v is None for v in changes.values()):
            why = "封面字恢复默认样子"
        else:
            why = {"font": "换字体", "scale": "改字号", "palette": "换配色"}[next(iter(changes))] if len(changes) == 1 else "改封面字样子"
        info: dict = {}
        try:
            with cover.locked(r, cid):
                c = store.update(r, cid, lambda c: cover.changing(r, c, why, lambda: info.update(cover.set_typo(r, c, changes))))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {**cover_out(r, c), "cand": c, "note": info.get("note", "")}

    @app.post("/api/recs/{rid}/cands/{cid}/cover/restore")
    def cover_restore(rid: str, cid: str, body: CoverRestoreBody):
        """换回封面历史里的某一版（图一模一样，怎么画的也换回去；不调模型、不重新出片）。"""
        r = rec(rid)
        cand_or_404(r, cid)
        try:
            with cover.locked(r, cid):
                c = store.update(r, cid, lambda c: cover.changing(r, c, "换回之前的", lambda: cover.restore(r, c, body.id)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {**cover_out(r, c), "cand": c}

    # ---------- 封面样式、封面编辑器（cover.py「图层」） ----------

    def cover_fix(r: Recording, cid: str) -> dict:
        c = cand_or_404(r, cid)
        cv = c.get("cover")
        if cv and (not cv.get("choices") or not all(r.p(x["file"]).exists() for x in cv["choices"])):
            c = store.update(r, cid, lambda x: x["cover"].update(choices=cover.choices_of(r, x)) if x.get("cover") else None)
        return c

    @app.put("/api/recs/{rid}/cands/{cid}/cover/layout")
    def cover_layout(rid: str, cid: str, body: LayoutBody):
        """换这条的封面样式（大字 / 摞原话 / 跟随设置）：封面字没自己改过的跟着换成新样式的；有封面就重画（不调模型、不重新出片）。"""
        r = rec(rid)
        cand_or_404(r, cid)
        try:
            with cover.locked(r, cid):
                c = store.update(r, cid, lambda c: cover.changing(r, c, "换封面样式", lambda: cover.set_layout(r, c, body.layout)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"cand": c, "layout": cover.layout_of(r, c), "text": cover.text_of(r, c)}

    @app.get("/api/recs/{rid}/cands/{cid}/cover/edit")
    def cover_edit_get(rid: str, cid: str):
        r = rec(rid)
        c = cover_fix(r, cid)
        try:
            st = cover.editor_state(r, c)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {**st, "rid": rid, "cid": cid, "key": f"{rid}/{cid}", "title": c.get("chosen_title") or c.get("title", ""),
                "choices": [{**x, "url": f"/files/{rid}/{x['file']}"} for x in st["choices"]],
                "uploads": [{**u, "url": f"/files/{rid}/{u['file']}"} for u in st["uploads"]],
                "rendering": (jobs.jobs.get(f"{rid}/{cid}") or {}).get("state") in ("queued", "running")}

    @app.get("/api/recs/{rid}/cands/{cid}/cover/bg")
    def cover_bg(rid: str, cid: str, pick: int | None = None, shade: str = "", bg: str | None = None, fit: str | None = None, part: str = ""):
        """编辑器底下那张（候选画面或者自己传的背景图 + 压暗，不带字）。bg 是传过的背景图的文件名，"" = 用第 pick 张候选画面。
        part = base：这张图的模糊垫底；top：压暗 + [cover] overlays 的透明 PNG。"""
        r = rec(rid)
        c = cover_fix(r, cid)
        try:
            data = cover.bg_jpeg(r, c, pick, shade, bg, fit, part)
            return Response(data, media_type="image/png" if part == "top" else "image/jpeg", headers={"Cache-Control": "no-store"})
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    def bg_warn(w: int, h: int) -> str:
        """这张背景图放到封面上会不会糊、会不会被裁（只是提醒）。"""
        W, H = cfg["cover"]["width"], cfg["cover"]["height"]
        if w < W / 2 or h < H / 2:
            return f"这张图只有 {w}×{h}，放大到封面（{W}×{H}）会糊"
        return f"比例和封面（{W}×{H}）不一样：铺满会裁掉一点，选「整张放进去」不裁" if abs(w / h - W / H) > 0.02 * W / H else ""

    @app.post("/api/recs/{rid}/cands/{cid}/cover/shot")
    async def cover_shot(rid: str, cid: str, request: Request, name: str = ""):
        """播放器截的一帧当封面（请求体就是图片）：存进这条的封面素材（和「自己的图」同一个地方）并换上，只重画封面，不调模型、不重新出片；
        还没封面的直接用它出一张。封面历史里能换回去。"""
        from starlette.concurrency import run_in_threadpool

        local_only(request)
        r = rec(rid)
        cand_or_404(r, cid)
        data = await request.body()
        if not data:
            raise HTTPException(400, "是空文件")

        def go():
            jpg, w, h = cover.normalize_bg(cfg, data)
            with cover.locked(r, cid):
                c = store.update(r, cid, lambda c: cover.changing(r, c, "播放器截图", lambda: cover.use_image(r, c, jpg, w, h, name)))
            return c, bg_warn(w, h)

        try:
            c, warn = await run_in_threadpool(go)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {**cover_out(r, c), "cand": c, "warn": warn}

    @app.post("/api/recs/{rid}/cands/{cid}/cover/bg")
    async def cover_bg_upload(rid: str, cid: str, request: Request, name: str = ""):
        """传一张自己的背景图（请求体就是图片文件）：只存进这条的 clips/<id>/cover_bg/，不换上、不重画
        （审核页面传完接着 PUT .../cover 换上，编辑器里选了保存才换）。返回这张图和传过的全部。"""
        from starlette.concurrency import run_in_threadpool

        local_only(request)
        r = rec(rid)
        if not cand_or_404(r, cid).get("cover"):
            raise HTTPException(400, "这条还没有封面：先点「只出封面」或者出一次片")
        data = await request.body()
        if not data:
            raise HTTPException(400, "是空文件")
        try:
            jpg, w, h = await run_in_threadpool(cover.normalize_bg, cfg, data)  # 大图解码、缩小要一两秒：在锁外面做
            got = {}
            c = store.update(r, cid, lambda c: got.update(cover.add_upload(r, c, jpg, w, h, name)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        ups = cover.uploads_of(r, c)
        return {"upload": {**got, "url": f"/files/{rid}/{got['file']}"}, "warn": bg_warn(w, h),
                "uploads": [{**u, "url": f"/files/{rid}/{u['file']}"} for u in ups]}

    @app.delete("/api/recs/{rid}/cands/{cid}/cover/bg")
    def cover_bg_drop(rid: str, cid: str, file: str, request: Request):
        """删一张传过的背景图（封面正在用的不让删）。"""
        local_only(request)
        r = rec(rid)
        cand_or_404(r, cid)
        try:
            c = store.update(r, cid, lambda c: cover.drop_upload(r, c, file))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"uploads": [{**u, "url": f"/files/{rid}/{u['file']}"} for u in cover.uploads_of(r, c)]}

    @app.put("/api/recs/{rid}/cands/{cid}/cover/edit")
    def cover_edit_put(rid: str, cid: str, body: CoverEditBody):
        """存封面编辑器改的，重画 cover.jpg（不调模型、不重新出片）；「封面字」那层的字同步成这条的封面字。"""
        r = rec(rid)
        cover_fix(r, cid)
        try:
            with cover.locked(r, cid):
                c = store.update(r, cid, lambda c: cover.changing(
                    r, c, "编辑器", lambda: cover.save_edit(r, c, body.layers, body.shade, body.pick, body.bg, body.fit, body.bgt, body.bgfx)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"cover": c["cover"], "cover_text": c.get("cover_text"), "cand": c}

    @app.delete("/api/recs/{rid}/cands/{cid}/cover/edit")
    def cover_edit_reset(rid: str, cid: str):
        """恢复自动排版：去掉编辑器存的图层，按现在的封面字和样式重排。"""
        r = rec(rid)
        cover_fix(r, cid)
        try:
            with cover.locked(r, cid):
                c = store.update(r, cid, lambda c: cover.changing(r, c, "恢复自动排版", lambda: cover.reset_edit(r, c)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"cover": c["cover"], "cand": c}

    @app.get("/api/recs/{rid}/cands/{cid}/sc_card/{n}.png")
    def sc_card_png(rid: str, cid: str, n: int):
        """第 n 条 SC 的卡片图（和成片里贴的一样，宽 400 像素）。头像要联网拉一次，拉不到用默认头像。"""
        import io

        r = rec(rid)
        items = sc.of_cand(r, cand_or_404(r, cid))
        if not 0 <= n < len(items):
            raise HTTPException(404, "没有这条 SC")
        it = items[n]
        im = sc.card_for(cfg, cand_or_404(r, cid), it, 400, log=lambda s: None)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-cache"})

    @app.get("/api/recs/{rid}/cands/{cid}/dmread")
    def dmread_info(rid: str, cid: str):
        """这条候选范围里念到的弹幕（读弹幕候选自己的 + dmread.json 里开始念的时间落在范围里的）和成片里贴不贴弹幕气泡：
        整条的 on（贴不贴）、default（默认贴不贴）、set（人改过，能恢复默认）；每条的 at（在成片里第几秒开始念）、
        card（贴的第几个气泡，不贴是 null）、card_sec（贴几秒，和 SC 卡片一样按字数和念完的时间算）、before / after（之前几人发、之后几人跟）。"""
        r = rec(rid)
        c = cand_or_404(r, cid)
        items = dmread.of_cand(r, c)
        shown = {x["key"]: x for x in dmread.cards(r, c)}
        order = list(shown)
        keys = ("key", "rid", "user", "text", "t", "read", "at", "how", "conf", "before", "after")
        rows = [{**{k: it.get(k) for k in keys}, "card": order.index(it["key"]) if it["key"] in shown else None,
                 "mosaic": sc.mosaic_wanted(c, it["key"], dmread.MOSAIC),
                 "card_sec": round(shown[it["key"]]["until"] - it["at"], 1) if it["key"] in shown else None} for it in items]
        default = bool(cfg.get("dmread", {}).get("card", False))
        return {"enabled": dmread.enabled(cfg), "on": dmread.card_on(cfg, c), "default": default,
                "set": isinstance(c.get("dm_card"), bool), "mosaic_all": c.get(dmread.MOSAIC) is True, "items": rows}

    @app.put("/api/recs/{rid}/cands/{cid}/dm_mosaic")
    def dm_mosaic(rid: str, cid: str, body: ScMosaicBody):
        """弹幕气泡上的名字打不打码（原文不打；改了要重新渲染）：不带 key 是整条，带 key 只改那一条。"""
        r = rec(rid)
        cand_or_404(r, cid)
        store.update(r, cid, lambda c: set_mosaic(c, dmread.MOSAIC, body))
        return dmread_info(rid, cid)

    @app.put("/api/recs/{rid}/cands/{cid}/dm_card")
    def dm_card(rid: str, cid: str, body: DmCardBody):
        """开关这条候选成片里的弹幕气泡（字幕版、无字幕版都按它；改了要重新渲染），null = 恢复默认；和默认一样就不单独记。"""
        r = rec(rid)
        cand_or_404(r, cid)
        default = bool(cfg.get("dmread", {}).get("card", False))

        def apply(c: dict):
            if body.on is None or body.on == default:
                c.pop("dm_card", None)
            else:
                c["dm_card"] = body.on

        store.update(r, cid, apply)
        return dmread_info(rid, cid)

    @app.get("/api/recs/{rid}/cands/{cid}/dm_card/{n}.png")
    def dm_card_png(rid: str, cid: str, n: int):
        """第 n 条念到的弹幕的气泡图（和成片里贴的一样，宽 340 像素）。不联网。"""
        import io

        r = rec(rid)
        c = cand_or_404(r, cid)
        items = dmread.of_cand(r, c)
        if not 0 <= n < len(items):
            raise HTTPException(404, "没有这条弹幕")
        im = dmread.card_png(cfg, items[n], 340, mosaic=sc.mosaic_wanted(c, items[n]["key"], dmread.MOSAIC))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-cache"})

    @app.put("/api/recs/{rid}/cands/{cid}/tags")
    def set_tags(rid: str, cid: str, body: TagsBody):
        """改这条片段的标签（空 = 恢复 AI 给的）；出过片的同步改 info.json。"""
        r = rec(rid)
        cand_or_404(r, cid)
        tags = list(dict.fromkeys(t for t in (x.strip().lstrip("#") for x in body.tags) if t))
        if len(tags) > 12 or any(len(t) > 20 for t in tags):
            raise HTTPException(400, "标签最多 12 个，每个 20 个字以内")
        c = store.update(r, cid, lambda c: c.update(tags=tags) if tags else c.pop("tags", None))
        pipeline.sync_manifest_text(r, c)
        return c

    @app.get("/api/jobs")
    def job_list():
        # now_text：正在做的现在在哪一步（压片 45%、起标题 · 已 25 秒、……可能卡住了），页面显示它而不是日志最后一行
        now = time.time()
        return [{**j, "now_text": runtime.now_text(j, now)}
                for j in [*jobs.jobs.values(), *preps.jobs.values()]]

    @app.get("/files/{rid}/{path:path}")
    def files(rid: str, path: str):
        base = (root / rid).resolve()
        f = (base / path).resolve()
        if base not in f.parents or not f.is_file():
            raise HTTPException(404)
        return FileResponse(f, headers={"Cache-Control": "no-cache"})

    return app


def serve(cfg: dict, host: str | None = None, port: int | None = None) -> None:
    """asoul-cut review：只开审核界面（不带录播姬接收端；要两个一起跑用 asoul-cut start）。"""
    host = host or cfg["review"]["host"]
    port = port or cfg["review"]["port"]
    runtime.install()  # print 的东西也记进 data/logs，「运行状态」页能看
    print(f"审核界面：{runtime._url(host, port)}")
    from .. import webauth

    if tip := webauth.hint(cfg, host, port):  # 听了局域网：别的设备用什么地址、要不要输密码
        print(tip)
    app = create_app(cfg)
    from .. import notify

    notify.start(cfg)  # 磁盘空间：每 30 分钟看一次，不够了写日志、发通知
    server = runtime.make_server(app, host, port)
    app.state.quit = lambda: setattr(server, "should_exit", True)
    runtime.graceful_sigint(server, app)  # Ctrl+C：等正在做的做完再退，再按一次马上退
    runtime.set_source("审核页面")
    try:
        server.run()
    except KeyboardInterrupt:  # 和 uvicorn.run 一样：Ctrl+C 安静退出
        pass
    if not server.started:
        raise SystemExit(1)
