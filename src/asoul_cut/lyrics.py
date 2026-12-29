"""唱歌段的歌词纠错：用转写里听出来的歌词，在自己放的歌词库里认出是哪首歌，再把字幕文字换成歌词原文。

语音识别能听出大部分唱的词，但错字不少。做法：
1. 从片段转写里挑几句够长的，在歌词库（[subtitle] lyrics_dir 里的 .lrc 文件）里找，汇总排名靠前的几首
2. 每句转写在歌词里找最像的一段（可以跨行）；像的句子够多才算认出这首歌
3. 对上的句子：文字换成歌词原文（跨行处用空格隔开）、标上 song（字幕行首加 ♪）；
   时间仍用转写的——翻唱的速度、段落和原曲不一定一样
一个片段里可能唱了两首（前一首的结尾 + 后一首的开头），认出一首后剩下的句子再认一次。歌词库是空的就什么都不做。
"""

from __future__ import annotations

import re
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

from .transcript import norm_text

# 认出一首歌的证据：相似度 ≥ STRONG 的句子，对上的不同歌词至少 MIN_LINES 句、合计 MIN_CHARS 字
STRONG = 0.75
MIN_LINES = 3
MIN_CHARS = 20
# 认出后，证据句时间范围内相似度 ≥ MIN_RATIO 的句子都纠正；范围外 MARGIN_SEC 秒内要 ≥ STRONG
MIN_RATIO = 0.6
MARGIN_SEC = 60
_FILLER = set("哈嘿呵啊嗯哦呀诶欸唉哎嘻啦哇噢喔")
# 作词 / 作曲 / 编曲 这类署名行
_CREDIT = re.compile(r"^\s*[^\s:：]{1,10}\s*[:：]")
_LRC_TS = re.compile(r"\[[^\]]*\]")


class Library:
    """歌词库：[subtitle] lyrics_dir 里自己放的 .lrc 文件（文件名写成「歌手 - 歌名.lrc」，UTF-8），子文件夹也认。"""

    def __init__(self, folder: Path):
        self.songs: list[dict] = []
        for f in sorted(Path(folder).rglob("*.lrc")) if Path(folder).is_dir() else []:
            lines = parse_lrc(f.read_text(encoding="utf-8-sig", errors="replace"))
            if lines:
                artist, _, name = f.stem.rpartition(" - ")
                self.songs.append({"id": f.stem, "name": name or f.stem, "artist": artist, "lines": lines, "all": norm_text("".join(lines))})

    def search_lyric(self, text: str, limit: int = 6) -> list[dict]:
        """按听出来的一句找歌：歌词里和它最像的排前面。"""
        q = norm_text(text)
        if not q:
            return []
        rows = []
        for s in self.songs:
            m = SequenceMatcher(None, q, s["all"], autojunk=False).find_longest_match(0, len(q), 0, len(s["all"]))
            if m.size >= max(3, len(q) * 0.4):
                rows.append((m.size, s))
        return [s for _, s in sorted(rows, key=lambda x: -x[0])[:limit]]

    def lyric(self, song_id: str) -> list[str]:
        return next((s["lines"] for s in self.songs if s["id"] == song_id), [])


def parse_lrc(lrc: str) -> list[str]:
    """LRC → 歌词行（去掉时间标签、署名行、空行）。"""
    lines = []
    for raw in lrc.splitlines():
        t = _LRC_TS.sub("", raw).strip()
        if t and not _CREDIT.match(t) and norm_text(t):
            lines.append(t)
    return lines


class Lyric:
    """一首歌的歌词，压成一串只含文字的字符，记住哪些字后面原本有分隔（空格、标点、换行）。"""

    def __init__(self, lines: list[str]):
        self.chars: list[str] = []  # 原样的字（保留大小写）
        self.brk: list[bool] = []  # 这个字后面有没有分隔
        for line in lines:
            for i, ch in enumerate(line):
                if norm_text(ch):
                    self.chars.append(ch)
                    self.brk.append(False)
                elif self.brk:
                    self.brk[-1] = True
            if self.brk:
                self.brk[-1] = True
        self.text = "".join(self.chars).lower()

    def span(self, a: int, b: int) -> str:
        out = []
        for i in range(a, b):
            out.append(self.chars[i])
            if self.brk[i] and i < b - 1:
                out.append(" ")
        return "".join(out)

    def _head(self, i: int) -> bool:
        return i == 0 or self.brk[i - 1]

    def _tail(self, j: int) -> bool:
        return j == len(self.chars) or self.brk[j - 1]

    def snap(self, s: int, e: int, a: str) -> tuple[int, int]:
        """把匹配到的一段对齐到歌词的分句处，a 是转写（只含文字）。

        - 头一个字其实是上一句的最后一个字（转写在「笑一笑跳一 | 跳快乐女孩」中间断开），去掉；尾巴同理
        - 句首 / 句尾差一两个字没对上（「眼泪」听成「盐味」、「孤井」听成「孤起」），补到分句处，但最多比转写长一个字；
          边上那个字本身就是错字时（「笑洗个澡」对上「了洗个澡」）可以长两个字，补成「下雨了洗个澡」，不留半个词。
          放得再宽就会把下一句也补进来（「快乐女孩」→「快乐女孩没烦恼」，其实唱的是「乐逍遥」）
        """
        n = len(a)
        if e - s > 3 and self.brk[s]:
            s += 1
        if e - s > 3 and self.brk[e - 2]:
            e -= 1
        if not self._head(s):
            k = next((k for k in (1, 2, 3) if s - k >= 0 and self._head(s - k)), 0)
            if k and e - (s - k) <= n + (2 if self.text[s] != a[0] else 1):
                s -= k
        if not self._tail(e):
            k = next((k for k in (1, 2, 3) if e + k <= len(self.chars) and self._tail(e + k)), 0)
            if k and e + k - s <= n + (2 if self.text[e - 1] != a[-1] else 1):
                e += k
        return s, e

    def find(self, text: str, min_len: int = 4) -> tuple[float, str]:
        """在歌词里找和 text 最像的一段（长度可以差两个字），返回（相似度, 对齐到分句后的歌词原文）。"""
        a = norm_text(text)
        n = len(a)
        if n < min_len or not self.text:
            return 0.0, ""
        if n == 1:
            return (1.0, text.strip()) if a in self.text else (0.0, "")
        sm = SequenceMatcher(None, autojunk=False)
        sm.set_seq2(a)
        # 相似度最高的那段往往偏短（「来逍遥」对「逍遥」比对「乐逍遥」分高），所以先找最高相似度 best，
        # 再在相似度不低于 best - BAND 的几段里挑：对上的字最多 → 长度最接近转写 → 首尾字对得上
        BAND = 0.15
        best, near = 0.0, []
        for start in range(len(self.text)):
            for size in (n, n - 1, n + 1, n - 2, n + 2):
                end = start + size
                if size < 2 or end > len(self.text):
                    continue
                w = self.text[start:end]
                sm.set_seq1(w)
                if sm.real_quick_ratio() <= best - BAND or sm.quick_ratio() <= best - BAND:
                    continue
                r = sm.ratio()
                if r > best - BAND:
                    best = max(best, r)
                    near.append((r, start, end))
        if best == 0:
            return 0.0, ""

        def rank(x):
            r, s, e = x
            w = self.text[s:e]
            hits = round(r * (len(w) + n) / 2)
            return hits, -abs(len(w) - n), (w[0] == a[0]) + (w[-1] == a[-1]), r

        _, s, e = max((x for x in near if x[0] >= best - BAND), key=rank)
        return best, self.span(*self.snap(s, e, a))


def _queries(segs: list[dict], k: int = 6) -> list[str]:
    cands = sorted((s for s in segs if len(norm_text(s["t"])) >= 6), key=lambda s: -len(norm_text(s["t"])))
    return [re.sub(r"[，。！？、；,.!?;]", " ", s["t"]).strip()[:20] for s in cands[:k]]


def _filler(text: str) -> bool:
    """笑声、语气词（「哈哈哈哈」「嘿嘿」「嗯嗯」）：很多歌词里也有，不能拿来认歌。"""
    a = norm_text(text)
    return set(a) <= _FILLER or (len(a) >= 2 and len(set(a)) == 1)


def _match(segs: list[dict], lyric: Lyric) -> tuple[list[tuple[int, float, str]], int]:
    """这些句子和这首歌对得上的部分：返回 ([(句子下标, 相似度, 歌词原文)], 证据字数)，认不出返回 ([], 0)。

    - 证据：相似度 ≥ STRONG 的句子，按对上的歌词去重（反复说同一句「这是我的好朋友」只算一句），
      至少 MIN_LINES 句、MIN_CHARS 字才算认出
    - 纠正范围：证据句的时间范围内相似度 ≥ MIN_RATIO 的都纠正，前后 MARGIN_SEC 秒内要 ≥ STRONG；
      范围内两三个字的短句（「笑一笑」「来逍遥」）也补上
    """
    found = []
    for i, s in enumerate(segs):
        if _filler(s["t"]):
            continue
        r, text = lyric.find(s["t"])
        if r >= MIN_RATIO:
            found.append((i, r, text))
    strong = [x for x in found if x[1] >= STRONG]
    distinct = {norm_text(t) for _, _, t in strong}
    chars = sum(len(t) for t in distinct)
    if len(distinct) < MIN_LINES or chars < MIN_CHARS:
        return [], 0
    t0, t1 = segs[strong[0][0]]["s"], segs[strong[-1][0]]["e"]
    out = [(i, r, t) for i, r, t in found
           if (t0 <= segs[i]["s"] and segs[i]["e"] <= t1) or
           (r >= STRONG and t0 - MARGIN_SEC <= segs[i]["s"] and segs[i]["e"] <= t1 + MARGIN_SEC)]
    got = {i for i, _, _ in out}
    for i, s in enumerate(segs):
        if i not in got and t0 <= s["s"] and s["e"] <= t1 and len(norm_text(s["t"])) < 4 and not _filler(s["t"]):
            r, text = lyric.find(s["t"], min_len=1)
            if r >= 0.66:
                out.append((i, r, text))
    return sorted(out), chars


def identify(segs: list[dict], api: Library, log: Callable[[str], None] = print, top: int = 4) -> dict | None:
    """在这些句子里认歌：返回 {"id", "name", "artist", "lyric": Lyric, "hits": [...]}，认不出返回 None。"""
    votes: Counter = Counter()
    info: dict[int, dict] = {}
    for q in _queries(segs):
        for rank, s in enumerate(api.search_lyric(q)):
            votes[s["id"]] += 1 / (rank + 1)
            # 搜索结果里的歌词是从命中那句往后的片段，同一首歌留最长的
            if len(s.get("lines", [])) >= len(info.get(s["id"], {}).get("lines", [])):
                info[s["id"]] = s
    best = None
    for sid, _ in votes.most_common(top):
        lines = api.lyric(sid) or info[sid].get("lines") or []
        if not lines:
            continue
        lyric = Lyric(lines)
        hits, chars = _match(segs, lyric)
        if hits and (best is None or chars > best["chars"]):
            best = {**info[sid], "lyric": lyric, "hits": hits, "chars": chars}
    return best


def correct(segs: list[dict], api: Library, log: Callable[[str], None] = print,
            max_songs: int = 2, raise_errors: bool = False) -> tuple[list[dict], list[dict]]:
    """返回（纠正后的句子, 认出的歌）。对上的句子换成歌词原文并标 song。
    出错时默认记一行日志、返回已纠正的部分；raise_errors 时往外抛。"""
    out = [dict(s) for s in segs]
    songs: list[dict] = []
    left = list(range(len(out)))
    try:
        for _ in range(max_songs):
            pool = [out[i] for i in left]
            got = identify(pool, api, log)
            if not got:
                break
            fixed = []
            for j, r, text in got["hits"]:
                s = out[left[j]]
                fixed.append({"s": s["s"], "e": s["e"], "asr": s["t"], "lyric": text, "ratio": round(r, 2)})
                s["t"], s["song"] = text, got["name"]
            songs.append({"id": got["id"], "name": got["name"], "artist": got["artist"], "fixed": fixed})
            log(f"  认出歌曲：{got['name']}（{got['artist']}），纠正 {len(fixed)} 句")
            hit = {left[j] for j, _, _ in got["hits"]}
            left = [i for i in left if i not in hit]
    except (OSError, RuntimeError, ValueError) as e:
        if raise_errors:
            raise
        log(f"  歌词纠错跳过：{e}")
    return _drop_tails(out), songs


def _drop_tails(segs: list[dict]) -> list[dict]:
    """上一句补齐到分句处后，转写里单独断出来的一两个字（「…味道」后面的「道」）就重复了，去掉。"""
    out: list[dict] = []
    for s in segs:
        a = norm_text(s["t"])
        last = out[-1] if out else None
        if (last and last.get("song") and len(a) <= 2 and s["s"] - last["e"] < 5
                and norm_text(last["t"]).endswith(a)):
            continue
        out.append(s)
    return out
