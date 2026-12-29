"""测试用：造一个录播 FLV（带关键帧索引、.txt 断点）。"""
from __future__ import annotations
import json
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
CST = timezone(timedelta(hours=8))
KF_CAP = 8192        # onMetaData 里预留多少个关键帧（满了隔一个留一个，之后隔一个记一个）
PATCH_SEC = 10.0     # 每隔几秒回填一次关键帧索引、时长、大小
JUMP_MS = 500        # 时间戳往前跳超过这么多毫秒算丢了一段（和录播姬一样 500；B 站 HLS 一个分片 1 秒，丢一片就要接平）
BACK_MS = 1000       # 同一路（音频 / 视频）往回跳超过这么多毫秒算重新开始计时
GAP_MS = 20          # 接平时和上一帧隔多少毫秒
MAX_TAG = 16 << 20   # 一个 tag 超过这么大当成流坏了
SPLIT = "split"
LATE_VIDEO = 5000    # 写了这么多毫秒声音才来视频序列头：另起一个文件（播放器要读完前面纯声音的那段才出画面）
SYNC_BUCKET = 5.0    # 每 5 秒取一次「收到的时间 − 画面时间」的最小值当这一刻的水平（数据一批批到，最小的那一下最贴近）
SYNC_FLAT = 4        # 连着这么多格（20 秒）水平差不到 SYNC_TOL 算稳住了
SYNC_TOL = 1.0
SYNC_STEP = 3.0      # 稳住的水平比上次记下的多 / 少这么多秒才记一条
SYNC_BEGIN = 30.0    # 开录这么多秒以后第一次稳住的水平当基准（开头服务器一下子给的那几秒缓存不算），和 dmtime.BEGIN_SEC 一样
SYNC_LOG_SEC = 10.0  # 验证日志多久写一行
SYNC_BASE = "同步基准"  # .txt 里基准那一行的开头（dmtime 认它；不是「记录开始」那种块，别的读 .txt 的不当成断点）
TXT_HEAD = "此文件内记录了对应的视频文件中可能存在的问题\nasoul-cut 测试\n\n"
META_NOTE = ("收到直播服务器发送的 onMetaData 数据，请检查此位置是否有重复的直播片段或缺少数据。\n"
             "造成这个问题的原因可能是录制软件所连接的直播服务器与它的上级服务器的连接断开重连了。")
def _amf_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


def _amf_num(v: float) -> bytes:
    return b"\x00" + struct.pack(">d", float(v))


def fmt_vtime(sec: float) -> str:
    h, rem = divmod(max(0.0, sec), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def tag_ts(t: bytes) -> int:
    return int.from_bytes(t[4:7], "big") | (t[7] << 24)


def with_ts(t: bytes, ts: int) -> bytes:
    ts = max(0, int(ts))
    return t[:4] + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF]) + t[8:]


def kind(t: bytes) -> str:
    """tag 是什么：vhdr / ahdr（音视频序列头）、key（关键帧）、v / a（普通音视频）、meta（脚本）、skip（不写的）、other。"""
    typ = t[0] & 0x1F
    if typ == 18:
        return "meta"
    if len(t) < 12:
        return "skip"
    b0 = t[11]
    if typ == 9:
        if b0 & 0x80:  # 增强版 FLV：最高位 ExHeader，低 4 位 PacketType
            pt, ft = b0 & 0x0F, (b0 >> 4) & 7
            if pt in (0, 5):  # SequenceStart / MPEG2TSSequenceStart
                return "vhdr"
            if pt in (2, 4) or ft == 5:  # SequenceEnd / Metadata / 命令帧
                return "skip"
            return "key" if ft == 1 else "v"
        ft = (b0 >> 4) & 7
        if ft == 5:
            return "skip"
        codec = b0 & 0x0F
        if codec in (7, 12, 13) and len(t) > 12:  # AVC / B 站的 HEVC（12）/ AV1（13）：第 2 个字节是包类型
            if t[12] == 0:
                return "vhdr"
            if t[12] == 2:  # 序列结束
                return "skip"
        return "key" if ft == 1 else "v"
    if typ == 8:
        if (b0 >> 4) == 10 and len(t) > 12 and t[12] == 0:  # AAC 序列头
            return "ahdr"
        return "a"
    return "other"


class TagReader:
    """字节流（FLV 文件头 + tag……）→ 一个个完整的 tag（11 字节头 + 数据，不带后面的 PreviousTagSize）。"""

    def __init__(self):
        self.buf = bytearray()
        self.head = False

    def feed(self, data: bytes) -> list[bytes]:
        self.buf += data
        out: list[bytes] = []
        if not self.head:
            if len(self.buf) < 9:
                return out
            if self.buf[:3] != b"FLV":
                raise ValueError("不是 FLV 数据")
            off = int.from_bytes(self.buf[5:9], "big")
            if len(self.buf) < off + 4:
                return out
            del self.buf[:off + 4]
            self.head = True
        i, n = 0, len(self.buf)
        while n - i >= 11:
            size = int.from_bytes(self.buf[i + 1:i + 4], "big")
            if size > MAX_TAG or (self.buf[i] & 0x1F) not in (8, 9, 18):
                raise ValueError(f"FLV 数据坏了（tag 类型 {self.buf[i] & 0x1F}、大小 {size}）")
            end = i + 11 + size
            if n < end + 4:
                break
            out.append(bytes(self.buf[i:end]))
            i = end + 4
        del self.buf[:i]
        return out


class FlvWriter:
    """一个录播文件。tag() 喂 tag；返回 SPLIT 时调用的人关掉这个、另起一个文件，把这个 tag 喂给新文件。

    start：文件开始时间（第一段数据到的时候；文件名、弹幕 XML 都按它算）。note_meta：中途的 onMetaData 记不记 .txt（FLV 直录记）。
    on_lost(秒)：画面缺了一段、时间戳接平的时候调（Room 数最近缺了几次，网络跟不上时提示降画质）。"""

    def __init__(self, path: Path, start: float, log=print, note_meta: bool = True, on_lost=None):
        self.path, self.start, self.log, self.note_meta = Path(path), start, log, note_meta
        self.on_lost = on_lost
        self.txt = self.path.with_suffix(".txt")
        self.f = open(self.path, "wb")  # noqa: SIM115 — 一直开着写到 close
        self.pos = 0
        self.kf: list[tuple[float, int]] = []
        self.kf_step, self.kf_seen = 1, 0
        self.delta: int | None = None
        self.last_out = 0
        self.last_t: dict[int, int] = {}
        self.hdr: dict[str, bytes] = {}  # 写进文件的音视频序列头（只比数据部分）
        self.media = False               # 写过音视频帧没有
        self.conn_media = False          # 这一路连接写过音视频帧没有（中途的 onMetaData 才记）
        self.wait_key = False            # 另起文件 / 手动切开以后先等关键帧
        self.breaks = 0
        self.lost = 0.0
        self._last_patch = 0.0
        self._write(b"FLV\x01\x05" + struct.pack(">I", 9) + b"\0\0\0\0")
        self._write_meta()
        self.f.flush()

    # ---- 内部
    def _write(self, b: bytes) -> None:
        self.f.write(b)
        self.pos += len(b)

    def _write_meta(self) -> None:
        body = bytearray(b"\x02" + _amf_str("onMetaData") + b"\x08" + struct.pack(">I", 3))
        body += _amf_str("duration")
        self._dur_at = len(body) + 1
        body += _amf_num(0)
        body += _amf_str("filesize")
        self._size_at = len(body) + 1
        body += _amf_num(0)
        body += _amf_str("keyframes") + b"\x03"
        body += _amf_str("times") + b"\x0a" + struct.pack(">I", KF_CAP)
        self._times_at = len(body)
        body += _amf_num(0) * KF_CAP
        body += _amf_str("filepositions") + b"\x0a" + struct.pack(">I", KF_CAP)
        self._pos_at = len(body)
        body += _amf_num(0) * KF_CAP
        body += b"\x00\x00\x09"  # keyframes 对象结束
        body += b"\x00\x00\x09"  # ECMA 数组结束
        self._write(bytes([18]) + len(body).to_bytes(3, "big") + b"\0\0\0\0\0\0\0")
        self._body_at = self.pos
        self._write(bytes(body) + struct.pack(">I", 11 + len(body)))

    def _patch(self) -> None:
        if self.f.closed:
            return
        self.f.flush()
        here = self.f.tell()
        kf = self.kf or [(0.0, 0)]
        last = kf[-1]
        times = b"".join(_amf_num(kf[i][0] if i < len(kf) else last[0]) for i in range(KF_CAP))
        poss = b"".join(_amf_num(kf[i][1] if i < len(kf) else last[1]) for i in range(KF_CAP))
        for at, data in ((self._dur_at, struct.pack(">d", self.last_out / 1000)),
                         (self._size_at, struct.pack(">d", float(self.pos))),
                         (self._times_at, times), (self._pos_at, poss)):
            self.f.seek(self._body_at + at)
            self.f.write(data)
        self.f.seek(here)
        self.f.flush()
        self._last_patch = time.time()

    def _put(self, t: bytes, out: int) -> None:
        self._write(with_ts(t, out) + struct.pack(">I", len(t)))

    def _map(self, t: bytes) -> int:
        """输入时间戳 → 文件里的时间戳（第一帧归零、跳变接平）。"""
        ts, typ = tag_ts(t), t[0] & 0x1F
        if self.delta is None:
            self.delta = ts
        out = ts - self.delta
        lo = self.last_t.get(typ, 0) - BACK_MS
        if out < lo or out > self.last_out + JUMP_MS:
            jump = out - self.last_out
            self.delta = ts - (self.last_out + GAP_MS)
            out = ts - self.delta
            if jump > JUMP_MS and self.media:
                sec = (jump - GAP_MS) / 1000
                self.lost += sec
                self.note(f"画面缺了约 {sec:.1f} 秒（直播流的数据没收到），时间戳已接平。")
                self.log(f"录制：{self.path.name} 缺了约 {sec:.1f} 秒，已接平")
                if self.on_lost:
                    self.on_lost(sec)
        out = max(out, 0)
        self.last_out = max(self.last_out, out)
        self.last_t[typ] = out
        return out

    # ---- 对外
    def note(self, what: str, at: tuple[float, float, int] | None = None) -> None:
        """照录播姬 .txt 的格式记一条：记录时间 = 现在、视频时间 = 写到哪了（dmtime 拿两者之差当画面缺了几秒）。
        at = (记录时间 epoch 秒, 视频时间秒, 文件位置)：不是现在的（SyncWatch 稳住以后回头记开始稳住的那一刻）。"""
        self.breaks += 1
        when, v, pos = at if at else (time.time(), self.last_out / 1000, self.pos)
        self._txt(f"-----记录开始-----\n记录时间: {datetime.fromtimestamp(when, CST).isoformat(timespec='microseconds')}\n"
                  f"视频时间: {fmt_vtime(v)}\n文件位置: {pos} 字节\n{what}\n-----记录结束-----\n")

    def _txt(self, text: str) -> None:
        new = not self.txt.exists()
        with self.txt.open("a", encoding="utf-8") as f:
            if new:
                f.write(TXT_HEAD)
            f.write(text)

    def headers(self) -> list[bytes]:
        """写进这个文件的音视频序列头（另起文件时照样先写进新文件）。"""
        return [self.hdr[k] for k in ("ahdr", "vhdr") if k in self.hdr]

    def connect(self) -> None:
        """换了一路连接（HLS 重开 ffmpeg 接着写同一个文件）：时间戳按下一帧接上，开头的 onMetaData 不算中途的。"""
        self.conn_media = False

    def tag(self, t: bytes) -> str | None:
        k = kind(t)
        if k in ("skip", "other"):
            return None
        if k == "meta":
            if self.conn_media and self.note_meta:
                self.note(META_NOTE)
            return None
        if k in ("vhdr", "ahdr"):
            old = self.hdr.get(k)
            if old is not None and old[11:] == t[11:]:
                return None  # 重复的头
            if self.media and (old is not None or (k == "vhdr" and self.last_out > LATE_VIDEO)):
                return SPLIT  # 推流参数变了 / 前面一直只有声音、现在有画面了：另起一个文件
            self.hdr[k] = t
            at = self.pos
            self._put(t, self.last_out)
            if k == "vhdr" and not self.kf:
                self.kf.append((0.0, at))  # 索引第一项：视频序列头（mpegts.js 跳过第一项）
            return None
        if self.wait_key:
            if k != "key":
                return None
            self.wait_key = False
        if k in ("v", "key") and "vhdr" not in self.hdr:
            return None  # 还没有视频序列头的帧解不了
        at = self.pos
        out = self._map(t)
        self._put(t, out)
        self.media = self.conn_media = True
        if k == "key":
            self.kf_seen += 1
            if self.kf_seen % self.kf_step == 0:
                if len(self.kf) >= KF_CAP:
                    self.kf = self.kf[:1] + self.kf[1::2]  # 第一项（序列头）留着，后面的隔一个留一个
                    self.kf_step *= 2
                self.kf.append((out / 1000, at))
                if len(self.kf) == 2:
                    self._patch()  # 第一个真的关键帧到了就回填一次，别让读的人看到全是 0
        if time.time() - self._last_patch > PATCH_SEC:
            self.f.flush()
            self._patch()
        return None

    def flush(self) -> None:
        if not self.f.closed:
            self.f.flush()

    def close(self) -> None:
        if self.f.closed:
            return
        self._patch()
        self.f.close()

    @property
    def duration(self) -> float:
        return self.last_out / 1000

    @property
    def closed(self) -> bool:
        return self.f.closed

