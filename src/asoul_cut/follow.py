"""实时模式：跟随录播姬正在写入的 FLV，边录边转写、边定位候选，下播后立刻收尾出预览。

- 音频：ffmpeg `-follow 1` 像 tail -f 一样读增长中的文件，PCM 从管道流进来
- 结束：Webhook 接收端收到录播姬「文件写完」后写 closed.json，这边数据读完就收尾；
  没有这个通知时，超过 idle_sec 没有新数据也认为录制结束
- 转写：攒够 chunk_sec 秒，在末尾 5 秒里找最安静处切开，交给常驻的 ASR 模型
- 话题（topics.enabled）：每转写完 topics.block_sec 秒、或者要问定位之前分一次话题，写 topics.json（时间轴页面边播边看）；
  定位参考最新的话题、候选对齐话题边界，结尾落在还在聊的话题里的候选标"后面可能还有下文"
- 定位：转写每完整覆盖一个滑窗就问一次 LLM，候选随时写进 candidates.json（审核界面可以边播边看）
- 收尾：弹幕高峰兜底、打分去重、生成预览；已审核过的候选保留审核状态
- 断点续跑：每转写一块就把句子和已转写的样本数写进 transcript.json，每问完一个窗口就把
  LLM 结果写进 live.json；中断后再跑 follow 从断点接着来，不重复转写、不重复问 LLM

- 加急转写（rush.py）：审核页面点了「现在转写这段」时不等攒满一块，音频录到要的地方再多几秒就切一块送去识别
- 重转已转完的部分（retx.run_part）：审核页面把已经转完的那段另外转了一份（retx_part.json），这边下一轮换上
  （转写只有这一个写的人），话题时间线按时间跟着换
"""

from __future__ import annotations

import os
import struct
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from . import correct, dmtime, hotwords, media, modules, outage, retime, retx, rush, store, styles, topics, usage
from .asr import live_chunk_sec, load_transcriber
from .danmaku import Danmaku, XmlTail
from .highlight import LONG, Finder, dedup, dedup_long, merge_across
from .session import Recording, load_json, read_record_info, save_json
from .transcript import write_srt

SR = 16000
WAV_HEADER = 44
# 收到「文件写完」通知后，多少秒没有新数据就认为已经读完
CLOSED_GRACE_SEC = 10
# 转写碰上 temp 类的问题（连不上 / 服务出错）时就地每 TEMP_RETRY_SEC 秒重试，最多等 TEMP_WAIT_SEC；没钱、key 不对，
# 或者等了这么久还不行，就停下来（FollowBlocked，退出码 outage.BLOCKED_EXIT）等人点「继续」。等的时候录播姬照录，音频在内存里攒着
TEMP_RETRY_SEC = 60
TEMP_WAIT_SEC = 1800


class FollowBlocked(RuntimeError):
    """云端服务没钱 / key 不对 / 一直连不上，跟直播停下来了：转写到哪、问过哪些窗口都存着，人弄好后点「继续」从断点接着跟。"""


def _wav_header(n_samples: int) -> bytes:
    data = n_samples * 2
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data, b"WAVE", b"fmt ", 16, 1, 1, SR, SR * 2, 2, 16, b"data", data,
    )


class WavWriter:
    """16k 单声道 16bit 的 WAV 写入器。keep 给定时保留已有文件的前 keep 个样本、接着往后写（续跑用）。

    长度字段在 flush / close 时回填；进程被杀导致头部过期也没关系，续跑时按文件实际大小重算。
    """

    def __init__(self, path: Path, keep: int = 0):
        resume = keep > 0 and path.exists()
        self.f = open(path, "r+b" if resume else "w+b")
        have = max(0, (self.f.seek(0, os.SEEK_END) - WAV_HEADER) // 2) if resume else 0
        self.n = min(have, keep)
        self.f.truncate(WAV_HEADER + self.n * 2)
        self.f.seek(WAV_HEADER + self.n * 2)
        if self.n < keep:
            # 中断时还在缓冲区里的音频没落盘：补静音，保证后面的时间对得上
            self.write(bytes((keep - self.n) * 2))
        self.flush()

    def write(self, data: bytes) -> None:
        self.f.write(data)
        self.n += len(data) // 2

    def flush(self) -> None:
        pos = self.f.tell()
        self.f.seek(0)
        self.f.write(_wav_header(self.n))
        self.f.seek(pos)
        self.f.flush()

    def close(self) -> None:
        self.flush()
        self.f.close()


FFMPEG_LOG = "follow_ffmpeg.log"  # 跟直播读录播的 ffmpeg 报的错


def ffmpeg_tail(work: Path, n: int = 3) -> str:
    """跟直播的 ffmpeg 最后几行报错（没有就是空）。"""
    try:
        lines = [x.strip() for x in (Path(work) / FFMPEG_LOG).read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
    except OSError:
        return ""
    return "；".join(lines[-n:])[:400]


class LiveAudio:
    """后台线程从 ffmpeg 读 PCM，同时落盘成 audio.wav。skip 给定时丢掉开头这么多样本（续跑时跳过已转写的部分）。"""

    def __init__(self, cfg: dict, src: Path, wav_path: Path, idle_sec: float, skip: int = 0):
        self.proc = subprocess.Popen(
            [
                media.ffmpeg(cfg), "-hide_banner", "-loglevel", "error",
                "-follow", "1", "-seekable", "0", "-rw_timeout", str(int(idle_sec * 1e6)),
                "-i", f"file:{src}", "-vn", "-ac", "1", "-ar", str(SR),
                # 每个包都立刻写进管道：提前结束 ffmpeg 时不丢缓冲区里的尾巴
                "-f", "s16le", "-flush_packets", "1", "pipe:1",
            ],
            # ffmpeg 的报错记进工作目录
            stdout=subprocess.PIPE, stderr=open(wav_path.with_name(FFMPEG_LOG), "ab"),
        )
        self.error: BaseException | None = None  # 读 / 写音频的线程出的错（写不进 audio.wav：磁盘满了……）
        self.wav = WavWriter(wav_path, keep=skip)
        self.skip_bytes = skip * 2
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.ended = False
        self.last_data = time.time()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            self._read_loop()
        except BaseException as e:  # noqa: BLE001 — 原来线程直接死掉、ended 永远不会置上，跟直播一直空转卡在「跟随中」
            self.error = e
            self.ended = True

    def _read_loop(self):
        n = 0
        while True:
            data = self.proc.stdout.read(SR * 2)  # 每次最多 1 秒
            if not data:
                break
            self.last_data = time.time()
            if self.skip_bytes:
                k = min(self.skip_bytes, len(data))
                self.skip_bytes -= k
                data = data[k:]
                if not data:
                    continue
            with self.lock:
                self.buf += data
            self.wav.write(data)
            n += 1
            if n % 10 == 0:
                self.wav.flush()
        self.wav.close()
        self.ended = True

    def take(self) -> np.ndarray:
        with self.lock:
            data, self.buf = bytes(self.buf), bytearray()
        n = len(data) // 2 * 2
        if n < len(data):  # 半个采样留到下次
            with self.lock:
                self.buf[:0] = data[n:]
        return np.frombuffer(data[:n], dtype=np.int16).astype(np.float32) / 32768.0

    def stop(self) -> None:
        """不等 rw_timeout，直接结束 ffmpeg；管道里剩下的数据读线程照样能读到。"""
        if self.proc.poll() is None:
            self.proc.terminate()


def quiet_cut(audio: np.ndarray, search_sec: float = 5.0) -> int:
    """在末尾 search_sec 秒内找能量最低的 100ms，返回切点（样本下标）。"""
    win = SR // 10
    lo = max(0, len(audio) - int(search_sec * SR))
    seg = np.abs(audio[lo:])
    if len(seg) <= win:
        return len(audio)
    energy = np.convolve(seg, np.ones(win), mode="valid")
    return lo + int(np.argmin(energy)) + win // 2


def cap_cut(audio: np.ndarray, cut: int, chunk_sec: float) -> int:
    """自己转的一块最多 chunk_sec 秒左右：积压很多时（接收端晚启动、录完才放进录播姬目录的文件、断了很久再继续）
    在 chunk_sec 前后 10 秒里最安静处切开，剩下的下一轮接着送。
    火山 10 分钟没处理完、被当成失败重交了好几次（交一次收一次钱）。"""
    lim = int(chunk_sec * SR)
    if cut <= lim * 1.3:
        return cut
    return quiet_cut(audio[:lim + 10 * SR], search_sec=20.0)


def rush_cut(pending: np.ndarray, done: int, upto: float, since: float, waited: bool, now: float) -> int:
    """加急转写这一块切到哪（样本数，0 = 还不到时候）：音频录到 upto 后再多 rush.TAIL_SEC 秒，在这几秒里找最安静处切；
    点了 rush.WAIT_SEC 秒还没录到（录播姬一批写得慢、断流了）就录到多少切多少——每次请求只这样一次（waited），
    不然请求的地方一直录不到时会一秒切一小块。"""
    need = int(round((upto - done / SR) * SR))
    if need <= 0:
        return 0
    tail = int(rush.TAIL_SEC * SR)
    if len(pending) >= need + tail:
        return quiet_cut(pending[:need + tail], search_sec=rush.TAIL_SEC)
    if not waited and now - since >= rush.WAIT_SEC and len(pending) >= SR:
        return len(pending)
    return 0


@contextmanager
def run_lock(rec: Recording):
    """同一场录播只允许一个 follow（Webhook 自动启动的和手动启动的可能撞上）。进程退出或被杀时系统自动释放。"""
    f = open(rec.p("follow.lock"), "a+")
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise RuntimeError(f"[{rec.id}] 已经有另一个 follow 在处理这场录播") from None
    try:
        yield
    finally:
        if os.name == "nt":
            import msvcrt
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        f.close()


def _namer(rec: Recording, log):
    """实时模式的声纹认人：声纹模块能用时返回 f(这一块的句子, 这一块的音频, 起点秒) -> {编号: 结果}，否则 None。
    声纹模型在 CPU 上跑，加载一次常驻。每块都重新读本场成员（直播中途在审核页面标的，后面的块就只在这几位里认）。"""
    from . import voiceprint as vp

    cfg = rec.cfg
    if cfg["asr"]["backend"] != "volcengine":
        return None
    try:  # 声纹库读坏了（写到一半断电）：原来跟直播一启动就崩，现在只是不认人
        got = vp.load(cfg, log)
    except Exception as e:  # noqa: BLE001
        log(f"  声纹认人用不了（{e}）：这场只留说话人编号，标说话人在审核页面里标")
        return None
    if not got:
        return None
    bank, emb = got
    log(f"  声纹认人：{'、'.join(bank)}")
    said = []

    def name(segs, audio, offset):
        try:
            return vp.name_speakers(segs, audio, cfg, embedder=emb, bank=bank, offset=offset, allowed=vp.lineup_of(rec))
        except Exception as e:  # noqa: BLE001 — 认一块出错（声纹模型报错）不挡转写：这一块只留编号
            if not said:
                said.append(1)
                log(f"  声纹认人出错（{e}），这一块只留说话人编号")
            return {}

    return name


def _events(xml: XmlTail) -> list[dict]:
    # Danmaku.window 用 searchsorted 查时间，事件要按时间排好
    return sorted(xml.poll(), key=lambda e: e["t"])


def follow(cfg: dict, src: str | Path, idle_sec: float = 60, force: bool = False, log=print) -> list[dict]:
    rec = styles.bind_rec(Recording.open(cfg, src))  # 这一场的风格（没选过就是默认）：转写热词、选片都跟着它
    with run_lock(rec):
        # 任务性能：这次跟了多长（断点续跑只算这次转写的部分）、耗时、资源占用（本进程 = 这个 follow 子进程）
        covered0 = _covered(rec) if not force else 0.0
        with usage.task(rec.cfg, "follow", rec) as tk:
            try:
                return _follow(rec, idle_sec, force, log)
            finally:
                tk.media_sec = max(0.0, _covered(rec) - covered0)


BAD_LIMIT = 3  # 连着这么多块火山都不收（参数错误）就停下报错：多半是设置不对，不是这一块的问题
GROW_MIN = 30.0  # 当成录完了以后文件又长了这么多秒才接着跟


def grown_after_idle(cfg: dict, work: Path, src: Path, duration: float | None = None) -> float:
    """跟直播上次是等不到新数据收的尾（live.json 的 ended = idle），之后文件又写长了几秒（不到 GROW_MIN 是 0）。
    duration 是录播姬「文件写完」通知里的时长（毫秒或秒都认），没有就探测文件。"""
    try:
        live = load_json(Path(work) / "live.json")
    except (OSError, ValueError):
        return 0.0
    if live.get("status") != "done" or live.get("ended") != "idle":
        return 0.0
    cov = float(live.get("covered") or 0)
    dur = None
    if duration:
        dur = float(duration) / (1000.0 if float(duration) > 1e6 else 1.0)
    if dur is None:
        try:
            dur = float(media.probe(cfg, Path(src))["duration"])
        except Exception:  # noqa: BLE001 — 探测不了就当没长
            return 0.0
    more = dur - cov
    return more if more >= GROW_MIN else 0.0


def _covered(rec: Recording) -> float:
    """转写已经覆盖到第几秒（transcript.json 的 covered；还没有就是 0）。"""
    try:
        return float(load_json(rec.p("transcript.json")).get("covered") or 0) if rec.has("transcript.json") else 0.0
    except (OSError, ValueError, TypeError):
        return 0.0


@usage.scoped  # 这一场里调模型的用量都记在这场录播名下
def _follow(rec: Recording, idle_sec: float, force: bool, log) -> list[dict]:
    cfg = rec.cfg
    live = {} if force or not rec.has("live.json") else load_json(rec.p("live.json"))
    if live.get("status") == "done":
        more = grown_after_idle(cfg, rec.work, rec.src)
        if not more:
            log(f"[{rec.id}] 这场已经跟随完成，跳过（要重跑加 --force）")
            usage.skip()  # 什么都没做，不记任务性能
            return store.load(rec).get("candidates", [])
        log(f"[{rec.id}] 上次等了 {idle_sec:.0f} 秒没有新数据、当成录完了，录播姬后来又写了 {more:.0f} 秒：从断点接着跟")
        live["status"] = "running"

    segs: list[dict] = []
    done = 0  # 已转写的样本数
    done_windows: set[float] = set()
    raw: list[dict] = []
    resumed = live.get("status") in ("running", "blocked") and rec.has("transcript.json")
    speakers: dict = {}
    t: dict = {}
    if resumed:
        t = load_json(rec.p("transcript.json"))
        segs = t["segments"]
        speakers = t.get("speakers", {})
        done = int(t.get("covered_samples", round(t.get("covered", 0) * SR)))
        done_windows = set(live.get("done_windows", []))
        raw = live.get("raw", [])
        log(f"[{rec.id}] 从断点继续：已转写到 {media.fmt_ts(done / SR)}（{len(segs)} 句），"
            f"已问过 {len(done_windows)} 个窗口、{len(raw)} 个候选")
        if live.get("status") == "blocked":
            b = live.get("blocked") or {}
            log(f"  上次是因为{outage.service(b.get('provider', ''))}{outage.KINDS.get(b.get('kind', ''), '出问题')}停下的，现在接着做")
    else:
        log(f"[{rec.id}] 跟随录制：{rec.src.name}")
    shifts: list = []  # 重转以后句子的时间变了：手里还没合的候选跟着挪（retime.py）

    def save_state(status: str = "running", blocked: dict | None = None):
        save_json(rec.p("live.json"), {
            "src": str(rec.src), "status": status, "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "done_windows": sorted(done_windows), "raw": raw, **({"blocked": blocked} if blocked else {}),
            # 怎么结束的：closed = 录播姬说写完了；idle = 等了 idle_sec 秒没有新数据（录播姬卡住、硬盘卡住也会这样，之后可能还会写）
            **({"ended": "closed" if closed or closed_flag.exists() else "idle", "covered": round(done / SR, 2)} if status == "done" else {}),
        })

    unheard0 = list(t.get("unheard") or []) if resumed else []  # 有声音、补漏也没转出字的段（续跑前的 + 这次转写器记的）
    trs: list = []  # 转写器建好以后放进来（tdoc 要读它记的 unheard）

    def tdoc(partial: bool) -> dict:
        uh = sorted(unheard0 + [g for x in trs for g in (getattr(x, "unheard", None) or [])])
        return {"backend": cfg["asr"]["backend"], "partial": partial,
                "covered": round(done / SR, 2), "covered_samples": done, "segments": segs,
                **({"speakers": speakers} if speakers else {}), **({"unheard": uh} if uh else {})}

    def save_transcript(partial: bool):
        save_json(rec.p("transcript.json"), tdoc(partial))

    save_state()
    chunk = live_chunk_sec(cfg)
    from .llm import Ollama, ollama_models

    Ollama(cfg).unload_others(keep=tuple(ollama_models(cfg)))  # 定位用云端模型时 Ollama 里的全踢出去
    tr = load_transcriber(cfg, log, live=True)
    trs.append(tr)
    namer = _namer(rec, log)
    audio = LiveAudio(cfg, rec.src, rec.p("audio.wav"), idle_sec, skip=done)
    xml = XmlTail(rec.src.with_suffix(".xml"))
    closed_flag = rec.p("closed.json")
    closed = False

    pending = np.zeros(0, dtype=np.float32)
    finder: Finder | None = None
    tl: topics.Timeline | None = None  # 话题时间线
    fed = 0.0                           # 话题分到第几秒
    ai = modules.llm_ready(cfg, "highlight")  # 没填选片用的 key：只转写、认说话人，片段人自己切
    if not ai:
        log("  没填大模型的 key：只转写、认说话人，不挑片段；审核页面「切刚才的」或者「话题时间轴」里自己切")
    if cfg["topics"]["enabled"] and ai:
        try:
            tl = topics.Timeline(rec, segs, log)
        except Exception as e:  # noqa: BLE001 — 没有话题照样定位
            log(f"  话题时间线用不了，这场不分话题：{e}")
        if tl and resumed and rec.has("topics.json"):
            st = load_json(rec.p("topics.json"))
            if topics.matches(st, segs):
                tl.restore(st)
                fed = segs[tl.done_line]["e"] if 0 <= tl.done_line < len(segs) else 0.0

    def feed_topics(final: bool = False) -> None:
        """分话题（读到最新一句），写 topics.json，定位换成最新的话题；出错下次再试，不挡定位。"""
        nonlocal fed
        if not tl or not segs:
            return
        try:
            tl.segs = segs
            tl.feed(len(segs) - 1, final)
        except Exception as e:  # noqa: BLE001
            log(f"  分话题失败，下次再试：{e}")
            return
        fed = done / SR
        st = tl.state()
        topics.save(rec, st)
        if finder:
            finder.topics = topics.Index(st)
        log(f"  话题：已结束 {len(tl.closed)} 个，未定 {len(tl.open)} 个")

    def fix_new() -> None:
        """AI 修正新转写出来的句子（correct.enabled）；失败了下一块再连着这块一起修，不挡定位。"""
        if not cfg["correct"]["enabled"] or not segs:
            return
        try:
            correct.run_correct(rec, segs, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"  AI 修正失败，下一块再试：{e}")

    def get_finder() -> Finder:
        nonlocal finder
        if finder is None:
            finder = Finder(rec, segs=segs, dm=Danmaku(dmtime.fix_events(rec, _events(xml)), done / SR, cfg, rec=rec), duration=done / SR,
                            append_log=resumed)
            finder.say = log  # 内容审核拒了哪段这类提示进 follow.log
            try:
                finder.llm.check()
            except Exception as e:  # noqa: BLE001 — 服务出问题时下面问窗口会记下来、停着等人；别的错照常报
                if not outage.of_exc(e):
                    raise
                log(f"  选片的模型现在调不通：{e}")
            if tl:
                finder.topics = topics.Index(tl.state())
        return finder

    def show(f: Finder) -> None:
        # 长片段（source = long）单独去重：和短切片重叠是正常的
        short = [f.score(f.flag(dict(c))) for c in raw if c.get("source") != LONG]
        longs = [f.score(f.flag(dict(c))) for c in raw if c.get("source") == LONG]
        publish(rec, dedup(short) + dedup_long(longs), partial=True)

    def ask_long(f: Finder, t0: float, t1: float, got: list[dict]) -> list[dict]:
        """这个窗口的短切片问完以后问一次长片段（Finder.ask_long）：已经推荐过的 = 审核页面里现在有的（之前窗口的、人切的、之前的长片段）
        + 这个窗口刚出的。长片段是另外加的：模型调不通、出错都只记一行、这个窗口不要长片段了，不挡短切片和转写。"""
        if not f.h.get("long"):
            return []
        try:
            have = store.load(rec).get("candidates", []) if rec.has("candidates.json") else []
            out = f.ask_long(t0, t1, have + got)
        except Exception as e:  # noqa: BLE001
            log(f"  长片段 {media.fmt_ts(t0)}–{media.fmt_ts(t1)} 没问成，这一段先不要了：{str(e)[:160]}")
            return []
        if out:
            log(f"  长片段 {media.fmt_ts(t0)}–{media.fmt_ts(t1)}: {len(out)} 个（"
                + "、".join(f"{media.fmt_ts(c['start'])}–{media.fmt_ts(c['end'])}" for c in out) + "）")
        return out

    # ---- 云端服务没钱 / 失败（outage）：受影响的记在 data/api_outages.json，运行状态页提醒，人点「继续」后接着做 ----
    fkey = f"follow/{rec.id}"

    def affected(what: str, key: str = fkey) -> dict:
        return {"key": key, "type": "follow", "work": rec.id, "what": f"跟直播 {rec.src.name}：{what}"}

    def stop_here(hit: dict, where: str):
        """停下来：存好断点（live.json 记 blocked：哪家服务、什么问题、停在哪），退出码 outage.BLOCKED_EXIT。"""
        prov, kind = hit["provider"], hit["kind"]
        save_transcript(partial=True)
        save_state("blocked", {"provider": prov, "kind": kind, "message": hit["message"][:300], "where": where,
                               "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        raise FollowBlocked(f"{outage.service(prov)}{outage.KINDS.get(kind, '出问题')}，{where}；{outage.help_text(kind, prov)}，"
                            f"弄好后在「运行状态」点「{outage.BUTTON.get(kind, '继续')}」从断点接着跟")

    bad = {"n": 0}  # 连着几块火山不收（参数错误）
    def recognize(block: np.ndarray, t0: float) -> list[dict]:
        t = tr
        if getattr(t, "uses_hotwords", False):  # 云端识别：带上这段时间附近的弹幕热词
            return t(block, t0, hotwords=hotwords.for_window(cfg, dmtime.fix_events(rec, _events(xml)), t0, t0 + len(block) / SR))
        got = t(block, t0)
        usage.Meter(cfg, "transcribe", "local", cfg["asr"]["backend"], local=True).audio(len(block) / SR)
        return got

    def recognize_or_wait(block: np.ndarray) -> list[dict]:
        """转写一块。云端服务失败：temp 类就地每分钟重试、最多等 TEMP_WAIT_SEC；没钱 / key 不对 / 等太久就停下（FollowBlocked）。"""
        t0 = done / SR
        waited, failed, start = 0.0, False, time.time()
        while True:
            try:
                got = recognize(block, t0)
            except Exception as e:
                hit = outage.of_exc(e)
                if not hit:
                    # 火山说这一块的请求不对（参数错误之类，重试也没用、又不是没钱 / key 不对）：原来直接抛出，跟直播崩掉、
                    # 重启以后同一块又崩。这一块记成「有声音没转出字」接着往后跟，审核页面能「重转这一段」；
                    # 连着 BAD_LIMIT 块都这样（多半是设置不对）才停下报错
                    from .asr.volcengine import ApiError

                    if isinstance(e, ApiError) and not getattr(e, "kind", "") and bad["n"] + 1 < BAD_LIMIT:
                        bad["n"] += 1
                        unheard0.append([round(t0, 2), round(t0 + len(block) / SR, 2)])
                        log(f"  这一块（{media.fmt_ts(t0)} 起 {len(block) / SR:.0f} 秒）火山不收：{str(e)[:200]}；"
                            "先跳过，审核页面转写里那儿能「重转这一段」")
                        return []
                    raise
                hit["provider"] = hit["provider"] or "volcengine"
                outage.report(cfg, hit["provider"], hit["kind"], hit["message"], log=log,
                              affected=affected(f"转写停在 {media.fmt_ts(t0)}"))
                # 等了多久按实际时间算：原来只加每轮之间的 TEMP_RETRY_SEC，一轮里火山自己的重试（每次最多等 timeout 秒）不算，
                # 从这一块开始转算起
                waited = time.time() - start
                if hit["kind"] != "temp" or waited >= TEMP_WAIT_SEC:
                    stop_here(hit, f"转写停在 {media.fmt_ts(t0)}")
                log(f"  转写失败（{outage.KINDS['temp']}），{TEMP_RETRY_SEC} 秒后再试（已经等了 {waited / 60:.0f} 分钟，"
                    f"最多等 {TEMP_WAIT_SEC // 60} 分钟）：{hit['message'][:160]}")
                time.sleep(TEMP_RETRY_SEC)
                failed = True
                continue
            if failed:
                outage.resolve(cfg, "volcengine", fkey)
                log("  转写恢复了，接着跟")
            bad["n"] = 0
            return got

    hurry: dict = {"key": None, "waited": False}  # 现在这次加急（转到哪、什么时候点的）：录到多少切多少用过了没有

    def rush_want() -> tuple[float, float] | None:
        """审核页面点了「现在转写这段」：要转到本文件第几秒、什么时候点的；没有返回 None。"""
        r = rush.pending(rec, done / SR)
        if not r:
            return None
        w = (r["upto"], r["at"])
        if hurry["key"] != w[:2]:
            hurry.update(key=w[:2], waited=False)
            log(f"  加急转写：不等攒满一块，录到 {media.fmt_ts(w[0])} 就转")
        return w

    def apply_retx() -> None:
        save_transcript(partial=True)  # 换之前的整份原样留进 transcript_old
        got = retx.apply_part(rec, segs, speakers, done / SR, log, shifts=shifts)
        if not got:
            return
        _, fmap = got
        if tl:
            tl.segs = segs
            tl.restore(topics.remap(tl.state(), fmap, segs))
            if tl.done_line >= 0:
                topics.save(rec, tl.state())
            if finder:
                finder.topics = topics.Index(tl.state())
        save_transcript(partial=True)

    llm_flag = {"failed": False, "held": ""}  # 选片失败过（成了要 resolve）；没钱 / key 不对时等着的那家服务

    def llm_provider(f: Finder) -> str:
        return (getattr(f.llm, "spec", None) or {}).get("provider", "")

    def ask_window(f: Finder, t0: float, t1: float) -> list[dict] | None:
        """问一个窗口。云端服务出问题返回 None（这个窗口留着下次再问）：temp 类下一块转写完自动再试，
        没钱 / key 不对等人点「继续」（outage 那条清掉）以后再试。别的错照常抛。"""
        prov = llm_provider(f)
        if prov and outage.blocked(cfg, prov):
            if llm_flag["held"] != prov:
                llm_flag["held"] = prov
                log(f"  选片先停着：{outage.service(prov)}{outage.KINDS.get(outage.get(cfg, prov)['kind'], '出问题')}，"
                    f"弄好后在「运行状态」点「继续」，转写照常往下做")
            return None
        try:
            got = f.ask(t0, t1, max_n=f.h["per_window"])
        except Exception as e:
            hit = outage.of_exc(e)
            if not hit:
                raise
            hit["provider"] = hit["provider"] or prov
            llm_flag["failed"] = True
            outage.report(cfg, hit["provider"], hit["kind"], hit["message"], model=hit["model"], log=log,
                          affected=affected(f"{media.fmt_ts(t0)} 起的选片没做", key=fkey + "/windows"))
            later = "下一块转写完再试" if hit["kind"] == "temp" else "等你点「继续」"
            log(f"  窗口 {media.fmt_ts(t0)}–{media.fmt_ts(t1)} 选片失败（{outage.KINDS[hit['kind']]}），{later}：{hit['message'][:160]}")
            return None
        if llm_flag["failed"] or llm_flag["held"]:
            llm_flag["failed"], llm_flag["held"] = False, ""
            outage.resolve(cfg, prov, fkey + "/windows")
            log("  选片恢复了，接着问没问过的窗口")
        return got

    try:
        while True:
            pending = np.concatenate([pending, audio.take()])
            ended = audio.ended and len(audio.buf) == 0
            err = getattr(audio, "error", None)
            if err is not None:  # 写不进 audio.wav（磁盘满了、文件被占着）：停下报错，别一直空转
                raise RuntimeError(f"读 / 写录音出错：{err}（磁盘满了？看看「运行状态」的磁盘卡片）") from err
            if rec.has(retx.PART):
                apply_retx()
            while shifts:  # 候选（candidates.json）已经跟着挪了，手里还没合的也挪，下一次重算候选对得上（retime.py）
                retime.shift_raw(raw, shifts.pop(0), rec.id, segs)
            # 攒够一块、在安静处切开送去转写；有加急（want）的不等攒满，录到要的地方就切
            want = rush_want()
            hurried = False
            go = len(pending) >= chunk * SR or (ended and len(pending) > SR)
            cut = (len(pending) if ended else quiet_cut(pending)) if go else 0
            if not go and want:
                cut = rush_cut(pending, done, want[0], want[1], hurry["waited"], time.time())
                go = hurried = cut > 0
                if go and (done + cut) / SR < want[0]:
                    hurry["waited"] = True  # 没录到要的地方、录到多少先转了多少：剩下的等录到了再转
            if go:
                cut = cap_cut(pending, cut, chunk)  # 一次最多一块左右，积压的下一轮接着送
                block = pending[:cut]
                t0 = done / SR
                tic = time.time()
                got = recognize_or_wait(block)
                tr.trim()
                if namer and any(g.get("spk") for g in got):  # 每块的说话人编号各自独立，当场用声纹认成员
                    speakers.update(namer(got, block, t0))
                pending = pending[cut:]
                segs += got
                if got and len(segs) > len(got) and segs[-len(got) - 1]["s"] > got[0]["s"]:
                    segs.sort(key=lambda s: s["s"])
                done += len(block)
                offset = done / SR
                save_transcript(partial=True)
                log(f"  转写到 {media.fmt_ts(offset)}  +{len(got)} 句（{time.time() - tic:.1f}s{'，加急' if hurried else ''}）")
                rush.clear(rec, offset)  # 页面上点的加急转到了：删掉请求（页面上那行提示跟着没了）
                fix_new()
                if not ai:
                    save_state()
                    continue

                f = get_finder()
                f.segs, f.dm, f.duration = segs, Danmaku(dmtime.fix_events(rec, _events(xml)), offset, cfg, rec=rec), offset
                due = [(t0, t1) for t0, t1 in f.windows(upto=offset) if t0 not in done_windows]
                if tl and (due or offset - fed >= cfg["topics"]["block_sec"]):
                    feed_topics()
                    if not due and raw:  # 话题更新了：重标哪些候选的话题还在聊
                        show(f)
                for t0, t1 in due:
                    got = ask_window(f, t0, t1)
                    if got is None:  # 服务出问题：这个和后面的窗口留着，下次再问
                        break
                    raw += got
                    log(f"  窗口 {media.fmt_ts(t0)}–{media.fmt_ts(t1)}: {len(got)} 个候选")
                    raw += ask_long(f, t0, t1, got)
                    done_windows.add(t0)
                    save_state()
                    show(f)
            elif ended:
                break
            else:
                if not closed and closed_flag.exists():
                    closed = True
                    log("  录播姬已写完文件，读完剩余数据就收尾")
                if closed and time.time() - audio.last_data > CLOSED_GRACE_SEC:
                    audio.stop()
                time.sleep(1)
    finally:
        audio.stop()  # 异常退出时不留下 ffmpeg 进程
        tr.close()

    # 收尾：完整弹幕、最后不满一窗的部分、兜底与去重、预览
    log("录制结束，收尾")
    meta = rec.meta | media.probe(cfg, rec.src)
    if rec.xml and not meta.get("record_info"):
        meta["record_info"] = read_record_info(rec.xml)
    save_json(rec.p("meta.json"), meta)
    # 用增量解析的结果：XML 没闭合（录播姬异常退出）或者没录弹幕都不会出错
    save_json(rec.p("danmaku.json"), _events(xml))
    if rec.has(retx.PART):  # 最后一块转完时刚好重转好了已转完的部分
        apply_retx()
    save_transcript(partial=False)
    while shifts:  # 收尾时刚换上重转的部分：手里的候选也跟着挪（candidates.json 已经挪了）
        retime.shift_raw(raw, shifts.pop(0), rec.id, segs)
    rush.clear(rec, float("inf"))  # 录完了都转写了：没转到的加急请求也不要了
    write_srt(segs, rec.p("transcript.srt"))
    fix_new()
    if not segs:
        save_state("done")
        why = ffmpeg_tail(rec.work)
        log("没有转写结果，结束" + (f"（ffmpeg 报：{why}）" if why else "（录播里没有声音？）"))
        return []
    if not ai:
        from .pipeline import start_by_hand  # pipeline 导入了这里

        start_by_hand(rec)  # 记下没用 AI 挑：以后填了 key，「处理录播」再处理这个文件就会选片
        save_state("done")
        n = len(store.load(rec)["candidates"])
        log(f"完成：只转写了，没有用 AI 挑片段（自己切了 {n} 条）")
        return store.load(rec)["candidates"]
    feed_topics(final=True)
    f = get_finder()
    f.segs, f.dm, f.duration = segs, Danmaku.load(rec), meta["duration"]
    for t0, t1 in f.windows():
        if t0 not in done_windows:
            got, waited = ask_window(f, t0, t1), 0.0
            while got is None:  # 下播了选片还没做完：temp 类就地等着重试，没钱 / key 不对或者等太久，先不定稿、停下等人点「继续」
                b = outage.get(cfg, llm_provider(f)) or {}
                if b.get("kind", "temp") == "temp" and waited < TEMP_WAIT_SEC:
                    log(f"  {TEMP_RETRY_SEC} 秒后再问 {media.fmt_ts(t0)} 起的窗口")
                    time.sleep(TEMP_RETRY_SEC)
                    waited += TEMP_RETRY_SEC
                    got = ask_window(f, t0, t1)
                    continue
                hit = {"provider": llm_provider(f), "kind": b.get("kind") or "temp", "message": b.get("message", "")}
                left = sum(t not in done_windows for t, _ in f.windows())
                outage.report(cfg, hit["provider"], hit["kind"], hit["message"] or "选片没做完", log=log,
                              affected=affected(f"下播了，还有 {left} 段选片没做，定稿等你点「继续」", key=fkey + "/windows"))
                stop_here(hit, f"下播了，还有 {left} 段选片没做")  # 再跑时转写已经齐了，只补问没问的窗口
            raw += got
            raw += ask_long(f, t0, t1, got)
            done_windows.add(t0)
            save_state()
    cands = f.finalize(raw, log=log)
    publish(rec, cands, partial=False)
    merge_across(rec, log=log)  # 同一场直播的上一个文件交界处同话题的候选接起来
    try:  # 规则补类别（回应SC、认出歌名的歌舞·唱、弹幕刷跳舞的歌舞·跳），直播中不做，定稿时做一次
        from . import categories
        categories.fill(rec, log=log)
    except Exception as e:  # noqa: BLE001 — 补类别是锦上添花
        log(f"规则补类别没做成：{e}")
    # 预览不在这里做。审核页面打开这场时在后台按条补（server.previews）
    save_state("done")
    doc = store.load(rec)
    n = sum(not c.get("dropped") for c in doc["candidates"])
    log(f"完成：{n} 个候选，落选 {len(doc['candidates']) - n} 个（预览在审核页面后台生成）")
    from . import notify

    info = rec.meta.get("record_info", {})
    notify.send(cfg, "live_done", f"{info.get('name', '')}「{info.get('title', rec.id)}」跟完了：{n} 个候选"
                f"（落选 {len(doc['candidates']) - n} 个），打开审核页面看看", log=log)
    return doc["candidates"]


# 审核界面那边写进候选的东西：重算候选时要原样保留
REVIEW_KEYS = ("id", "status", "start", "end", "ai_range", "titles", "chosen_title", "cover_text", "desc", "skip_source", "note",
               "preview", "cover", "cover_layout", "cover_hist", "cover_typo", "sub_style", "parts", "transition", "merged_from", "merged_into", "sc_card", "sc_pick", "sc_sent", "sc_mosaic", "sc_mosaic_pick",
               "renders", "outputs", "out_seq", "dm_opts", "cat_manual", "sc_manual", "notes", "dm_card", "dm_mosaic", "dm_mosaic_pick", "tid", "tid_v2", "tags",
               "copyright", "repost_src", "bili_topic", "watermark", "draft_source", "reject_reason", "reviewed_at", "chapters", "collection", "in_collection",
               "live_cut", "live_follow", "live_follow_end", "upload_plan", "retime", "dm_tfix")


# 人做出来的候选：手动切 / 新建片段（manual）、合集（collection）。带 live_cut 的是直播中切的——
HUMAN_SOURCES = ("manual", "collection")
# 人在审核页面做过的事：候选上有这些就算动过（没审核、还是待定也算），重算候选时这次没再出现也不能扔。
# preview 是自动补的预览、parts 定稿时 AI 合并也会写（人改分段时会记 ai_range），都不算
HUMAN_WORK = ("ai_range", "titles", "chosen_title", "cover_text", "desc", "skip_source", "note", "cover", "cover_layout",
              "cover_hist", "cover_typo", "sub_style", "transition", "sc_card", "sc_pick", "sc_sent", "sc_manual", "sc_mosaic", "sc_mosaic_pick", "outputs", "renders",
              "dm_opts", "cat_manual", "dm_card", "dm_mosaic", "dm_mosaic_pick", "tid", "tid_v2", "tags", "copyright", "repost_src", "bili_topic",
              "watermark", "draft_source", "reject_reason", "notes", "live_cut", "live_follow", "live_follow_end", "upload_plan")
# AI 重算出来的候选和一条老的 AI 候选算同一条：和老候选的 AI 范围重叠占两条里较长那条的这么多以上
SAME_SHARE = 0.6


def _human(o: dict) -> bool:
    """人做出来的候选（手动切、新建片段、合集、直播中切的）：AI 重算的候选永远不是「同一条」，重叠了也各是各的。"""
    return o.get("source") in HUMAN_SOURCES or bool(o.get("live_cut"))


def _touched(o: dict) -> bool:
    """审核过（通过 / 驳回 / 并进了别的），或者人在上面做过事（起标题、出片、改起止、改分区标签……）。"""
    if o.get("cover_text") == "":  # 封面字删光了（封面不带字）：空的也是人改的
        return True
    return o.get("status", "pending") != "pending" or any(o.get(k) not in (None, "", [], {}) for k in HUMAN_WORK)


def _ai_span(o: dict) -> tuple[float, float]:
    """AI 原来给的起止：人改过起止的看 ai_range（第一次改时记下的），没改过就是现在的。"""
    a0, a1 = o.get("ai_range") or (o["start"], o["end"])
    return float(a0), float(a1)


def _unmerge_reviewed(cands: list[dict], old: list[dict]) -> list[dict]:
    """定稿时合并出来的候选（source=merged）盖住了审核过（或人动过）的 AI 候选，就不合并了，拆回原来的几个：
    不然合并后的候选认不回那一条，人做的东西挂在一条已经不在名单里的候选上，合并的那条又另算一条。
    人做出来的候选不算：AI 的候选本来就不会和它认成同一条，重叠了也各是各的。"""
    reviewed = [o for o in old if _touched(o) and not _human(o)]
    out = []
    for c in cands:
        if c.get("source") == "merged" and c.get("merged_from") and any(
                min(c["end"], o["end"]) > max(c["start"], o["start"]) for o in reviewed):
            keep = {k: c[k] for k in ("score", "signals", "dropped") if k in c}
            out += [{**m, **keep, "status": "pending"} for m in c["merged_from"]]
        else:
            out.append(c)
    return out


def _sc_key(c: dict) -> str | None:
    """规则出的候选按它自己的东西认：回应SC 是那条 SC（sc.py），读弹幕是那条弹幕（dmread.py），回扣串是那几个话题；别的候选是 None。"""
    if c.get("source") == "sc" and c.get("sc"):
        return c["sc"][0]["key"]
    if c.get("source") == "dmread" and c.get("dmread"):
        return "dm:" + c["dmread"][0]["key"]
    if c.get("source") == "callback" and c.get("callback"):  # 回扣串：按拼了哪几个话题认（别把人审过的 AI 候选套过来）
        return "cb:" + c["callback"]["key"]
    if c.get("source") == LONG:  # 长片段只和长片段认（按 AI 范围重叠），不会顶掉短切片的编号和审核结果
        return "long"
    return None


def _match(c: dict, olds: list[dict]) -> dict | None:
    """在已有候选里找 AI 重算出来的这一条「是哪条」：AI 给的起止基本一致，或者是人动过的那条 AI 候选、AI 范围挪了一点
    （话题分界变了往前补、定稿时重排）——和它的 AI 范围重叠占较长那条的 SAME_SHARE 以上，挑最像的。
    人做出来的候选（_human）一律不认：片段之间重叠是正常的，AI 挑中了同一段也是另一条，不能顶掉人切的编号和审核结果
    。
    回应SC / 读弹幕候选只和念同一条的认（它和别的候选重叠是正常的，不能把审核结果套错）。"""
    olds = [o for o in olds if _sc_key(o) == _sc_key(c) and not _human(o)]
    for o in olds:
        a0, a1 = _ai_span(o)
        if abs(c["start"] - a0) < 1 and abs(c["end"] - a1) < 1:
            return o
    best, best_share = None, SAME_SHARE
    for o in olds:
        if not _touched(o):  # 没人动过的待定候选只认起止一样的（认错了也没东西会丢，换个编号而已）
            continue
        a0, a1 = _ai_span(o)
        inter = min(c["end"], a1) - max(c["start"], a0)
        share = inter / max(c["end"] - c["start"], a1 - a0, 1e-6)
        if share >= best_share:
            best, best_share = o, share
    return best


def publish(rec: Recording, cands: list[dict], partial: bool) -> None:
    """写 candidates.json。实时模式每问完一个窗口、以及收尾时都会重算候选，这里保证审核界面那边的东西不丢：

    - 对得上的候选沿用原来的 id、审核结果、预览、标题、封面（成片目录 clips/<id> 按 id 存，id 不能变）；怎么算对得上见 _match，
      人做出来的候选（手动切、新建片段、合集）永远不和 AI 候选认成同一条
    - 新候选接着最大编号往后编，不重排已有编号
    - 审核过的、人工添加的、人在上面做过事的（起标题、出片、改起止……，还是待定也算，见 _touched）候选这次没再出现
      （被重排或去重挤掉）也保留：只有没人动过的待定 AI 候选会随着 AI 重算消失
    - 收尾定稿时没进前 K 的候选带 dropped（落选），审核过的除外
    - 合并出来的候选盖住了审核过的候选时拆回原样（见 _unmerge_reviewed）
    """
    with store.locked(rec):  # 读到写回之间审核页面改的（直播中手动切、改起止）不会被这次整份写回冲掉
        old_doc = store.load(rec)
        old = old_doc.get("candidates", [])
        left = list(old)
        out = []
        for c in sorted(_unmerge_reviewed(cands, old), key=lambda c: c["start"]):
            c = dict(c)
            c.pop("id", None)
            o = _match(c, left)
            if o:
                left.remove(o)
                c.update({k: o[k] for k in REVIEW_KEYS if k in o})
            c.setdefault("status", "pending")
            if c["status"] != "pending":  # 审核过的不算落选
                c.pop("dropped", None)
            out.append(c)
        # 人做的、审核过的、人动过的（含持续切中的：人正在等话题聊完、出点一直在延）这次没再出现也留着
        out += [o for o in left if _human(o) or _touched(o)]
        n = max([int(x["id"][1:]) for x in old + out if str(x.get("id", ""))[1:].isdigit()], default=0)
        for c in out:
            if "id" not in c:
                n += 1
                c["id"] = f"c{n:02d}"
        out.sort(key=lambda c: c["start"])
        doc = {"partial": partial, "updated": time.strftime("%H:%M:%S"), "candidates": out}
        if old_doc.get("labeled"):  # 人标的「这场标完了」（store.set_labeled）重算候选时留着
            doc["labeled"] = old_doc["labeled"]
        store.save(rec, doc)
