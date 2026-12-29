"""看直播：从录播文件（可以是还在写的）任意位置起播 FLV，文件还在变长就追着往下读（像 tail -f）。

录播文件 = FLV 文件头 + 一个个 tag，每个 tag 后面跟 4 字节 PreviousTagSize（= 11 + 数据长度）。从中间起播要：
- 先发文件开头的音视频序列头（解码器配置），时间戳改成起播那一帧的；
- 再从某个关键帧起往后发（只发音视频帧，脚本 tag、命令帧、增强版 FLV 的元数据包不发：mpegts.js 1.8.2 不认元数据包会报错）；
- 在任意字节位置找回 tag 边界（sync）：类型 8/9/18、流 id 三个 0、后面的 PreviousTagSize 对得上，再看下一个 tag 头也像样。
找某个时间点的关键帧不靠文件里的关键帧索引（正在写的文件索引不全，录播姬的写完才有）：按字节位置二分（时间戳随位置往后变大），
再从那里往后扫 tag 头。

写到一半的 tag 这里也不发，等下次写完整了再读。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from ..flv import MAX_TAG, kind, tag_ts, with_ts

WIN = 512 << 10       # 找 tag 边界先读多少，找不到再读多些
WIN_MAX = 40 << 20    # 最多读到这么多（一个 tag 最大 16 MB，要能跨过一整个再看到下一个）
HEAD_MAX = 16 << 20
BISECT_STOP = 4 << 20  # 二分到这么近就改成往后扫
KEY_BACK_MS = 6000    # 找关键帧时从目标时间往前多看几秒（B 站一般 1～4 秒一个关键帧）
SCAN_MAX = 128 << 20  # 往后扫最多扫这么多字节
TAIL_BACK = 1 << 20   # 量文件末尾时先往前看多少

MEDIA = ("key", "v", "a")
SEND = ("key", "v", "a", "vhdr", "ahdr")  # 发给浏览器的
AMBIG = -2

_CAND = re.compile(rb"(?=[\x08\x09\x12][\s\S]{7}\x00\x00\x00)")


def _read(path: Path, pos: int, n: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(pos)
        return f.read(n)


def _size_of(buf, i: int) -> int:
    """buf[i:] 像不像一个 tag 头：像就返回数据长度，不像返回 -1。"""
    if len(buf) - i < 11 or buf[i] not in (8, 9, 18) or buf[i + 8:i + 11] != b"\0\0\0":
        return -1
    size = int.from_bytes(buf[i + 1:i + 4], "big")
    return size if size <= MAX_TAG else -1


def _brief(buf, i: int, size: int) -> bytes:
    """tag 头 + 数据开头两个字节（kind / tag_ts 只看这些）。"""
    return bytes(buf[i:i + 11 + min(size, 2)])


def sync(buf, start: int = 0, eof: bool = False) -> int:
    """buf 里从 start 起第一个靠得住的 tag 开头：这个 tag 完整、PreviousTagSize 对得上、后面紧跟的也像个 tag 头。
    找不到返回 -1；有像的但数据不够判断返回 AMBIG（多读一点再试）。eof：buf 的结尾就是文件结尾（最后一个 tag 后面没有下一个也算数）。"""
    n, ambig = len(buf), False
    for m in _CAND.finditer(buf, start):
        i = m.start()
        size = _size_of(buf, i)
        if size < 0:
            continue
        end = i + 11 + size
        if end + 4 > n:
            ambig = True
            continue
        if int.from_bytes(buf[end:end + 4], "big") != 11 + size:
            continue
        nxt = end + 4
        if nxt == n and eof:
            return i
        if n - nxt < 11:
            ambig = True
            continue
        if _size_of(buf, nxt) >= 0:
            return i
    return AMBIG if ambig else -1


def first_tag(path: Path, pos: int, end: int) -> int | None:
    """文件里 pos 起、end 之前第一个 tag 的开头（找回边界）；找不到 None。"""
    win = WIN
    while True:
        n = min(win, end - pos)
        if n <= 0:
            return None
        buf = _read(path, pos, n)
        eof = pos + len(buf) >= end
        i = sync(buf, 0, eof)
        if i >= 0:
            return pos + i
        if eof or n >= WIN_MAX:
            return None
        win *= 4


def scan(path: Path, pos: int, end: int):
    """从 pos（一个 tag 的开头）往后一个个 tag：(位置, 数据长度, tag 头 + 数据开头两个字节)，到 end 之前最后一个完整的为止。
    只读 tag 头，数据跳过（缓冲 1 MB，跳得近的不用再读盘）。中间坏了一段就往后找回边界接着扫。"""
    with open(path, "rb", buffering=1 << 20) as f:
        while pos + 15 <= end:
            f.seek(pos)
            h = f.read(13)
            size = _size_of(h, 0)
            if size < 0:
                q = first_tag(path, pos + 1, end)
                if q is None:
                    return
                pos = q
                continue
            if pos + 15 + size > end:
                return  # 最后一个还没写完整
            yield pos, size, _brief(h, 0, size)
            pos += 15 + size


@dataclass
class Head:
    body: int                 # 第一个 tag 的位置
    vhdr: bytes | None = None  # 视频序列头 tag（11 字节头 + 数据，不带 PreviousTagSize）
    ahdr: bytes | None = None  # 音频序列头 tag

    def flv(self, ts: int) -> bytes:
        """发给浏览器的开头：FLV 文件头 + 音视频序列头（时间戳改成起播那一帧的）。"""
        flags = (4 if self.ahdr else 0) | (1 if self.vhdr else 0)
        out = bytearray(b"FLV\x01" + bytes([flags]) + (9).to_bytes(4, "big") + b"\0\0\0\0")
        for t in (self.vhdr, self.ahdr):
            if t:
                out += with_ts(t, ts) + len(t).to_bytes(4, "big")
        return bytes(out)


_heads: dict[str, Head] = {}


def head(path: Path, size: int | None = None) -> Head:
    """推流参数变了会另起文件，所以一个文件只有一套）。
    找全了记住（同一个文件不会变），刚开始录、还没写出来的下次再找。"""
    key = str(path)
    if key in _heads:
        return _heads[key]
    size = os.path.getsize(path) if size is None else size
    b = _read(path, 0, 13)
    if len(b) < 13 or b[:3] != b"FLV":
        raise ValueError(f"{Path(path).name} 不是 FLV 文件")
    h = Head(int.from_bytes(b[5:9], "big") + 4)
    media = 0
    for p, sz, t in scan(path, h.body, min(size, h.body + HEAD_MAX)):
        k = kind(t)
        if k == "vhdr" and h.vhdr is None:
            h.vhdr = _read(path, p, 11 + sz)
        elif k == "ahdr" and h.ahdr is None:
            h.ahdr = _read(path, p, 11 + sz)
        elif k in MEDIA:
            media += 1
        if (h.vhdr and h.ahdr) or media > 600:
            break
    if h.vhdr:
        _heads[key] = h
    return h


def _media_after(path: Path, pos: int, end: int) -> tuple[int, int] | None:
    """pos 往后第一个音视频帧：(位置, 时间戳)。"""
    p = first_tag(path, pos, end)
    if p is None:
        return None
    for q, _sz, t in scan(path, p, end):
        if kind(t) in MEDIA:
            return q, tag_ts(t)
    return None


def last(path: Path, size: int | None = None) -> tuple[int, int] | None:
    """文件里最后一个完整的 tag 结束在哪、到那里音视频帧最大的时间戳（毫秒）：(结束位置, 时间戳)；还没有音视频帧返回 None。
    写完的文件末尾就是完整的 tag，直接按 PreviousTagSize 往回找；正在写的末尾可能是半个，往前看一段再往后扫。"""
    size = os.path.getsize(path) if size is None else size
    if size < 15:
        return None
    try:
        prev = int.from_bytes(_read(path, size - 4, 4), "big")
        if 11 <= prev <= MAX_TAG + 11 and size - 4 - prev >= 13:
            p = size - 4 - prev
            b = _read(path, p, 13)
            if _size_of(b, 0) == prev - 11 and kind(_brief(b, 0, prev - 11)) in MEDIA:
                return size, tag_ts(b)
    except OSError:
        return None
    body = head(path, size).body
    back = TAIL_BACK
    while True:
        start = max(body, size - back)
        p = first_tag(path, start, size)
        end_at, mx = None, -1
        if p is not None:
            for q, sz, t in scan(path, p, size):
                end_at = q + 15 + sz
                if kind(t) in MEDIA:
                    mx = max(mx, tag_ts(t))
        if mx >= 0:
            return end_at, mx
        if start <= body or back >= 256 << 20:
            return None
        back *= 4


def locate(path: Path, target_ms: int, size: int | None = None) -> tuple[int, int] | None:
    """target_ms（文件里的时间戳）前面最近的关键帧：(位置, 时间戳)；前面没有就给后面第一个；文件里还没有关键帧返回 None。"""
    size = os.path.getsize(path) if size is None else size
    lo, hi = head(path, size).body, size
    want = target_ms - KEY_BACK_MS
    if want > 0:
        while hi - lo > BISECT_STOP:
            mid = (lo + hi) // 2
            r = _media_after(path, mid, hi)
            if r is None:
                hi = mid
            elif r[1] <= want:
                lo = r[0]
            else:
                hi = mid
    best = None
    for p, _sz, t in scan(path, lo, size):
        if kind(t) == "key":
            ts = tag_ts(t)
            if ts <= target_ms:
                best = (p, ts)
            else:
                return best or (p, ts)
        if p - lo > SCAN_MAX:
            break
    return best


def tag_ok(path: Path, pos: int) -> bool:
    """pos 是不是一个 tag 的开头（浏览器传来的起播位置核一下）。"""
    try:
        b = _read(path, pos, 11)
    except OSError:
        return False
    return _size_of(b, 0) >= 0


class Tail:
    """从 pos（一个关键帧 tag 的开头）往后追着读：step() 每次读出新写进来的完整 tag（只要音视频帧，和开头一样的序列头不重复发），
    读到文件末尾就返回空的，下次接着从这里读。first_ts / last_ts：上一次读出来的第一帧、最后一帧的时间戳。"""

    def __init__(self, path: Path, pos: int, hd: Head | None = None):
        self.path, self.pos = Path(path), pos
        self.same = {t[11:] for t in (hd.vhdr, hd.ahdr) if t} if hd else set()
        self.first_ts: int | None = None
        self.last_ts: int | None = None
        self.resyncs = 0

    def step(self, max_bytes: int = 4 << 20) -> bytes:
        size = os.path.getsize(self.path)
        if size <= self.pos:
            return b""
        n = min(size - self.pos, max_bytes)
        buf = _read(self.path, self.pos, n)
        out, i, L = bytearray(), 0, len(buf)
        self.first_ts = None
        while L - i >= 11:
            sz = _size_of(buf, i)
            if sz < 0:  # 坏了一段：往后找回边界
                q = first_tag(self.path, self.pos + i + 1, size)
                if q is None:
                    break
                self.resyncs += 1
                if q - self.pos >= L:
                    i = q - self.pos
                    break
                i = q - self.pos
                continue
            end = i + 15 + sz
            if end > L:
                if i == 0 and self.pos + end <= size:  # 一个 tag 比这次读的还大：单独读它
                    buf, L = _read(self.path, self.pos, end), end
                    continue
                break
            k = kind(_brief(buf, i, sz))
            if k in SEND and not (k in ("vhdr", "ahdr") and bytes(buf[i + 11:i + 11 + sz]) in self.same):
                out += buf[i:end]
                if k in MEDIA:
                    ts = tag_ts(buf[i:i + 8])
                    if self.first_ts is None:
                        self.first_ts = ts
                    self.last_ts = ts
            i = end
        self.pos += i
        return bytes(out)
