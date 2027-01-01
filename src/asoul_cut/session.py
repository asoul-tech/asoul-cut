"""一场录播对应一个工作目录，各阶段产物都放在里面，已存在就跳过（可 --force 重跑）。

data/work/<rec_id>/
  meta.json          ffprobe 信息 + 录播姬元数据
  audio.wav          16k 单声道
  danmaku.json       解析后的弹幕 / SC / 礼物 / 上船
  transcript.json    转写分句（带时间戳）
  transcript.srt
  transcript_edits.json  审核界面里人工改的字（叠加在转写上，不覆盖原文）
  candidates.json    AI 候选片段（人工确认状态也存这里）
  previews/<cid>.mp4 候选预览（低清，带前后余量）
  previews/<cid>_cut.mp4  成片效果预览（低清，多段按转场拼好、压了字幕）
  clips/<cid>/       成片、字幕、封面、标题
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import media
from .config import resolve_path

_NAME_RE = re.compile(r"录制-(\d+)-(\d{8})-(\d{6})-(\d{3})-(.*)")


_np_warned: set[str] = set()


def _json_default(o):
    """numpy 的数（int64、float32、bool_……）换成普通的数再写。
    候选里混进了一个 numpy 整数（只在跟了一整场的那个进程里有，续跑从磁盘读就没了，没找到是哪一步），保存 candidates.json 时
    `Object of type int64 is not JSON serializable`，回应SC / 读弹幕 / 合并 / 落选全没存上。写进去的值不变，每种类型提示一次。"""
    if type(o).__module__ == "numpy" and hasattr(o, "item"):
        name = type(o).__name__
        if name not in _np_warned:
            _np_warned.add(name)
            print(f"  提示：要保存的数据里有 numpy 的 {name}（{o!r}），已换成普通的数")
        return o.item()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


# 断电时最不能坏的几份（save_json 写完先 fsync）
DURABLE = {"live.json", "transcript.json", "candidates.json", "transcript_edits.json", "tx_source.json", "meta.json"}


def save_json(path: Path, data) -> None:
    """先写临时文件再换上。Windows 上别的线程 / 进程正开着读这个文件时换文件会「拒绝访问」（跟直播收尾写 meta.json 时，

    numpy 的数照常写（_json_default），不让一个 int64 把整场的定稿冲掉。

    进度、转写、审核结果这几份写完先落盘（fsync）再换上，断电时不会换成一个空文件。"""
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}-{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, default=_json_default)
        if path.name in DURABLE:
            f.flush()
            os.fsync(f.fileno())
    for i in range(8):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 7:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.05 * (i + 1))


class BrokenFile(ValueError):
    """工作目录里的 JSON 读不了（断电、强关时没写完）：带上是哪个文件，审核页面的报错直接说「哪个文件读不了、去哪看怎么办」。
    是 ValueError，原来 except ValueError 的照旧。"""

    def __init__(self, path: Path, err: Exception):
        self.path, self.err = Path(path), err
        super().__init__(f"{self.path.parent.name} 的 {self.path.name} 读不了（断电、强关时没写完？）："
                         "「运行状态」→「可能出了什么问题」里写着怎么办")


def load_json(path: Path):
    with open(path, encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError as e:
            raise BrokenFile(path, e) from e


def rec_id_for(src: Path) -> str:
    m = _NAME_RE.match(src.stem)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    return clip_id_for(src)


def clip_id_for(src: Path) -> str:
    """剪好的片段（Recording.open 的 clip）的编号：文件名 + 路径的哈希。文件名还是录播姬格式的（从录播剪出来没改名）也不按
    「房间号-日期-时间」，不然会和原来那场录播用同一个工作目录。"""
    safe = re.sub(r"[^\w-]", "_", src.stem)[:40]
    return f"{safe}-{hashlib.md5(str(src).encode()).hexdigest()[:6]}"


def rec_start(rec_id: str, meta: dict) -> float:
    """录播文件开始录制的时间（epoch 秒）。优先用文件名里的日期时间（录播姬按本机时间命名，同一台机器上前后一致），
    文件名不是录播姬格式时用 XML 里的 start_time。剪好的片段不知道是直播的哪一段，返回 0（不知道）。"""
    if meta.get("clip"):
        return 0.0
    m = re.match(r"\d+-(\d{8})-(\d{6})$", rec_id)
    if m:
        return datetime.strptime(m[1] + m[2], "%Y%m%d%H%M%S").timestamp()
    st = meta.get("record_info", {}).get("start_time", "")
    try:  # 录播姬写 7 位小数秒，fromisoformat 只认到 6 位
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", st)).timestamp()
    except ValueError:
        return 0.0


def work_dir_for(cfg: dict, src: str | Path) -> Path:
    """录播对应的工作目录（不要求文件已存在，Webhook 收到事件时文件可能还没建出来）。"""
    return resolve_path(cfg["paths"]["work_dir"]) / rec_id_for(Path(src).resolve())


def room_for(rec_id: str, meta: dict) -> str:
    """房间号：XML 里的，没有就用文件名里的。剪好的片段用自己的编号：不知道是直播的哪一段，不能和别的文件按房间 + 时间对上。"""
    if meta.get("clip"):
        return rec_id
    return str((meta.get("record_info") or {}).get("roomid") or rec_id.split("-")[0])


def clip_dir_for(cfg: dict, src: str | Path) -> Path:
    """剪好的片段的工作目录（不要求已经建了）。"""
    return resolve_path(cfg["paths"]["work_dir"]) / clip_id_for(Path(src).resolve())


def read_record_info(xml_path: Path) -> dict:
    """只读 XML 头部的 BililiveRecorderRecordInfo，不解析整个文件。录制中的文件可能还没写完头部，读不到返回空。"""
    try:
        for _, el in ET.iterparse(xml_path, events=("end",)):
            if el.tag == "BililiveRecorderRecordInfo":
                return dict(el.attrib)
            if el.tag == "d":
                break
    except ET.ParseError:
        pass
    return {}


@dataclass
class Recording:
    src: Path
    work: Path
    cfg: dict

    @classmethod
    def open(cls, cfg: dict, src: str | Path, clip: bool = False) -> "Recording":
        """clip：剪好的片段（只出字幕和说话人，pipeline.prepare 的 clip）：单独一个工作目录，不和任何直播归成一场。"""
        src = Path(src).resolve()
        if not src.exists():
            raise FileNotFoundError(src)
        work = clip_dir_for(cfg, src) if clip else work_dir_for(cfg, src)
        work.mkdir(parents=True, exist_ok=True)
        rec = cls(src=src, work=work, cfg=cfg)
        if not rec.p("meta.json").exists():
            meta = media.probe(cfg, src)
            meta["source"] = str(src)
            if rec.xml:
                meta["record_info"] = read_record_info(rec.xml)
            meta["added"] = round(time.time(), 3)  # 不知道什么时候录的（文件名不是录播姬格式、也没有 XML）时场次列表按它排
            save_json(rec.p("meta.json"), meta)
        return rec

    @classmethod
    def from_work(cls, cfg: dict, work: Path) -> "Recording":
        """按已有的工作目录打开（审核界面、跨文件拼接用；源文件路径记在 meta.json 里）。"""
        return cls(src=Path(load_json(work / "meta.json")["source"]), work=work, cfg=cfg)

    @property
    def id(self) -> str:
        return self.work.name

    @property
    def xml(self) -> Path | None:
        x = self.src.with_suffix(".xml")
        return x if x.exists() else None

    @property
    def meta(self) -> dict:
        return load_json(self.p("meta.json"))

    @property
    def clip(self) -> bool:
        """是不是导入的剪好的片段（只出字幕和说话人，不选片、出片时不自动起标题）。"""
        return bool(self.meta.get("clip"))

    @property
    def no_ai(self) -> bool:
        """整场录播只转写、没用 AI 挑片段（pipeline.prepare 的 ai=False）：片段自己切，出片时不自动起标题。"""
        return bool(self.meta.get("no_ai"))

    @property
    def room(self) -> str:
        return room_for(self.id, self.meta)

    @property
    def duration(self) -> float:
        """录播时长。实时模式录制中，meta.json 里是开始跟随时探测的值（只有几秒），
        这时按正在写入的文件重新探测：录播姬每写一批数据都会更新文件头里的时长。"""
        d = self.meta["duration"]
        live = self.work / "live.json"
        try:  # live.json 断电写坏了：当没在跟（接收端启动时会按转写重建它），别让整个场次列表出不来
            following = live.exists() and load_json(live).get("status") != "done"
        except (OSError, ValueError):
            following = False
        if following:
            try:
                d = max(d, media.probe(self.cfg, self.src)["duration"])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                pass  # 文件挪走了 / 正在建：用开始跟随时记的（场次列表不能因为一个文件探测不了就整个出不来）
        return d

    def p(self, *parts: str) -> Path:
        path = self.work.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def has(self, name: str) -> bool:
        return (self.work / name).exists()
