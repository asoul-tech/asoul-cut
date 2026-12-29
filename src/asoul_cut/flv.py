"""FLV 的几个小函数：读 tag 的类型和时间戳、看一个文件是不是只有声音。"""

from __future__ import annotations

from pathlib import Path

MAX_TAG = 16 << 20   # 一个 tag 超过这么大当成流坏了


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


def audio_only(path: Path, limit: int = 2 << 20) -> bool:
    """这个 .flv 是不是只有声音、没有画面：开头 limit 字节里没有视频序列头、声音已经有 10 秒以上。读不了的不算。"""
    try:
        with open(path, "rb") as f:
            tags = TagReader().feed(f.read(limit))
    except (OSError, ValueError):
        return False
    ts = [tag_ts(t) for t in tags if kind(t) == "a"]
    return bool(ts) and ts[-1] - ts[0] > 10000 and not any(kind(t) == "vhdr" for t in tags)
