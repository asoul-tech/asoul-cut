"""candidates.json 和 transcript_edits.json 的读写（审核界面和 CLI 共用，加锁防并发写坏）。"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .session import Recording, load_json, save_json
from .transcript import edit_key

_lock = threading.RLock()
# 本进程拿着文件锁的 candidates.json：锁文件路径 → [嵌套层数, 打开的锁文件, 拿到没有]（只在 _lock 里改）
_held: dict[str, list] = {}
LOCK_WAIT_SEC = 5.0


def _acquire(path: Path):
    """拿锁文件的独占锁，最多等 LOCK_WAIT_SEC 秒；返回 (打开的文件, 拿到没有)。"""
    f = open(path, "a+")
    end = time.monotonic() + LOCK_WAIT_SEC
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f, True
        except OSError:
            if time.monotonic() >= end:
                return f, False
            time.sleep(0.01)


def _release(f, got: bool) -> None:
    try:
        if got and os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        f.close()  # 非 Windows 上关文件就放掉 flock


@contextmanager
def locked(rec: Recording):
    """读-改-写 candidates.json 时拿着：本进程的线程用 _lock，别的进程（跟直播的 follow 子进程、命令行）用旁边的
    candidates.lock 文件锁。直播中审核页面手动切片、改起止，跟直播的子进程每问完一个窗口重算候选整份写回，
    两边同时动同一个文件时一方的修改不会被另一方冲掉；读的时候也拿着（Windows 上别的进程正开着读时 os.replace 换文件会失败）。
    同一线程里嵌套只在最外层拿文件锁；LOCK_WAIT_SEC 秒拿不到也照样做（不能为这个卡住流水线）。"""
    with _lock:
        key = str(rec.p("candidates.lock"))
        held = _held.get(key)
        if held:
            held[0] += 1
            try:
                yield
            finally:
                held[0] -= 1
            return
        f, got = _acquire(Path(key))
        _held[key] = [1, f, got]
        try:
            yield
        finally:
            _held.pop(key, None)
            _release(f, got)


def load(rec: Recording) -> dict:
    with locked(rec):
        path = rec.p("candidates.json")
        return load_json(path) if path.exists() else {"candidates": []}


def save(rec: Recording, doc: dict) -> None:
    with locked(rec):
        save_json(rec.p("candidates.json"), doc)


def get(rec: Recording, cid: str) -> dict:
    for c in load(rec)["candidates"]:
        if c["id"] == cid:
            return c
    raise KeyError(cid)


def update(rec: Recording, cid: str, fn: Callable[[dict], None]) -> dict:
    """读-改-写一个候选，fn 原地修改。"""
    with locked(rec):
        doc = load(rec)
        for c in doc["candidates"]:
            if c["id"] == cid:
                fn(c)
                save(rec, doc)
                return c
    raise KeyError(cid)


def add_manual(rec: Recording, start: float, end: float, title: str, reason: str = "人工添加", **extra) -> dict:
    """人工添加一条候选（source = manual，跟直播重算候选时照样留着），接着最大编号往后编。"""
    with locked(rec):
        doc = load(rec)
        n = max([int(c["id"][1:]) for c in doc["candidates"] if str(c.get("id", ""))[1:].isdigit()] + [0]) + 1
        c = {
            "id": f"c{n:02d}", "start": start, "end": end, "start_line": None, "end_line": None,
            "title": (title or "").strip()[:40] or "手动添加", "summary": "", "reason": reason,
            "category": "", "llm_score": 0,  # 类别人来定（先是未分类）
            "score": 0, "source": "manual", "status": "pending",
            "signals": {"peak_heat": 0, "dm_count": 0, "money": 0, "ritual": 0, "top": [], "sc": []}, **extra,
        }
        doc["candidates"].append(c)
        doc["candidates"].sort(key=lambda x: x["start"])
        save(rec, doc)
    return c


def add_whole(rec: Recording) -> dict:
    """剪好的片段：从头到尾建一条候选（已经有了就用那条）。整段就是人要的，直接算通过；
    封面字先空着（不拿文件名当封面字），人写了再画上去。"""
    with locked(rec):
        have = next((c for c in load(rec)["candidates"] if c.get("whole")), None)
        return have or add_manual(rec, 0.0, round(float(rec.meta["duration"]), 2), rec.src.stem, reason="导入的剪好的片段",
                                  whole=True, status="approved", cover_text="")



def select(rec: Recording, ids: str | None) -> list[dict]:
    """--ids c01,c02；不给就取所有已通过的。"""
    cands = load(rec)["candidates"]
    if ids:
        want = {i.strip() for i in ids.split(",")}
        return [c for c in cands if c["id"] in want]
    return [c for c in cands if c.get("status") == "approved"]


def set_labeled(rec: Recording, on: bool) -> dict | None:
    """「这场标完了」（选片评测用，asoul-cut eval）：人把这个录播文件的候选都审过、AI 漏掉的好片段也用「新建片段」补上了。
    标完的场次评测时才拿它算漏切（没审的 AI 候选算不好）；没标完的只算审过的里通过了多少。存在 candidates.json 顶层的 labeled。"""
    with locked(rec):
        doc = load(rec)
        if on:
            doc["labeled"] = {"at": round(time.time(), 3)}
        else:
            doc.pop("labeled", None)
        save(rec, doc)
        return doc.get("labeled")


AUTO = "auto"  # 说话人「恢复自动」：去掉人工标的，回到声纹认的（没开声纹就是不认）


def _edit_doc(rec: Recording) -> tuple:
    path = rec.p("transcript_edits.json")
    doc = load_json(path) if path.exists() else {}
    return path, {**doc, "edits": doc.get("edits", []), "speakers": doc.get("speakers", {})}


def set_edit(rec: Recording, s: float, orig: str, text: str | None = None, deleted: bool | None = None,
             member: str | None = None) -> dict | None:
    """改一句字幕：写进 transcript_edits.json，转写原文不动。text / deleted / member 没给的沿用之前的修改；
    文字清空算删掉；member 是这句单独标的说话人（"" = 标成「其他」（不是成员说的），AUTO = 去掉单句标注）。
    字和原文一样、没删、也没单独标说话人的，去掉这条修改（还原）。返回这句现在的修改，还原了返回 None。"""
    with _lock:
        path, doc = _edit_doc(rec)
        edits = doc["edits"]
        key = edit_key(s, orig)
        old = next((e for e in edits if edit_key(e["s"], e["orig"]) == key), {})
        edits = [e for e in edits if edit_key(e["s"], e["orig"]) != key]
        new_text = (text if text is not None else old.get("text", orig)).strip()
        new_del = deleted if deleted is not None else old.get("deleted", False)
        new_member = old.get("member") if member is None else (None if member == AUTO else member)
        if not new_text:
            new_text, new_del = orig, True
        cur = None
        if new_text != orig or new_del or new_member is not None:
            cur = {"s": s, "orig": orig, "text": new_text, "deleted": bool(new_del), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            if new_member is not None:
                cur["member"] = new_member
            edits.append(cur)
        doc["edits"] = sorted(edits, key=lambda e: e["s"])
        save_json(path, doc)
        return cur


def shift_keys(rec: Recording, mapping: dict) -> int:
    """转写句子的开始时间整体挪了：mapping 是 {(原开始时间, 原文): 新开始时间}。
    人工改字 / 单独标的说话人（edits 的 s）、拆开 / 合并 / 改起止的句子指着的原句（added 的 src）换成新的开始时间，不然对不上原句。
    人补的句子、拖过的起止是人对着画面定的，不动。返回改了几处。"""
    if not mapping:
        return 0
    with _lock:
        path, doc = _edit_doc(rec)
        if not path.exists():
            return 0
        n = 0
        for e in doc["edits"]:
            k = edit_key(e["s"], e["orig"])
            if k in mapping:
                e["s"], n = mapping[k], n + 1
        for a in doc.get("added") or []:
            if a.get("src"):
                new = []
                for s, o in a["src"]:
                    k = edit_key(s, o)
                    n += k in mapping
                    new.append([mapping.get(k, s), o])
                a["src"] = new
        if n:
            doc["edits"] = sorted(doc["edits"], key=lambda e: e["s"])
            save_json(path, doc)
        return n


def set_labels(rec: Recording, items: list[dict], member: str) -> int:
    """一次给几句单独标说话人（审核页面选中几句按数字键）：items 每项是转写里的句子 {s, orig} 或人工补的句子 {line: 编号}。
    member 同 set_edit（"" = 标成「其他」（不是成员说的），AUTO = 去掉单句标注）；字不动。一次读写文件。返回标了几句。"""
    with _lock:
        path, doc = _edit_doc(rec)
        added = {a["id"]: a for a in doc.get("added", [])}
        edits = {edit_key(e["s"], e["orig"]): e for e in doc["edits"]}
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        n = 0
        for it in items:
            if it.get("line"):
                a = added.get(it["line"])
                if a is None:
                    continue
                a.pop("member", None)
                if member != AUTO:
                    a["member"] = member
                n += 1
                continue
            key = edit_key(it["s"], it["orig"])
            e = dict(edits.get(key) or {"s": it["s"], "orig": it["orig"], "text": it["orig"], "deleted": False})
            e.pop("member", None)
            if member != AUTO:
                e["member"] = member
            e["at"] = now
            if e["text"] != e["orig"] or e["deleted"] or "member" in e:
                edits[key] = e
            else:
                edits.pop(key, None)  # 字是原文、没删、也不标了：这条修改去掉
            n += 1
        doc["edits"] = sorted(edits.values(), key=lambda e: e["s"])
        save_json(path, doc)
        return n


def add_line(rec: Recording, s: float, e: float, text: str, member: str | None = None) -> dict:
    """补一句转写漏掉的话（存进 transcript_edits.json 的 added，转写原文不动）。编号 a1、a2…只增不减。"""
    text = text.strip()
    if not text:
        raise ValueError("补的这句没有字")
    s, e = round(float(s), 2), round(float(e), 2)
    if e - s < 0.3:
        raise ValueError("补的这句结束要比开始晚（至少 0.3 秒）")
    with _lock:
        path, doc = _edit_doc(rec)
        added = doc.setdefault("added", [])
        doc["added_seq"] = n = int(doc.get("added_seq", 0)) + 1
        line = {"id": f"a{n}", "s": s, "e": e, "text": text, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        if member is not None and member != AUTO:
            line["member"] = member
        added.append(line)
        added.sort(key=lambda a: a["s"])
        save_json(path, doc)
        return line


def set_line(rec: Recording, lid: str, text: str | None = None, s: float | None = None, e: float | None = None,
             member: str | None = None, deleted: bool | None = None) -> dict | None:
    """改一句人工补的话：字（清空 = 删掉这句）、起止、说话人（AUTO = 不单独标）。删掉了返回 None，没有这句抛 KeyError。
    替掉原句的句子（带 src：字幕时间轴拆开 / 合并 / 改过起止的）清空字只标 deleted（真删了原句会冒出来），deleted=False 恢复。"""
    with _lock:
        path, doc = _edit_doc(rec)
        added = doc.get("added", [])
        line = next((a for a in added if a["id"] == lid), None)
        if line is None:
            raise KeyError(lid)
        if text is not None and not text.strip():
            if not line.get("src"):
                doc["added"] = [a for a in added if a["id"] != lid]
                save_json(path, doc)
                return None
            text, deleted = None, True
        if deleted is not None:
            if deleted:
                line["deleted"] = True
            else:
                line.pop("deleted", None)
        if text is not None:
            line["text"] = text.strip()
        if s is not None:
            line["s"] = round(float(s), 3 if line.get("src") else 2)
        if e is not None:
            line["e"] = round(float(e), 3 if line.get("src") else 2)
        if line["e"] - line["s"] < (MIN_PART if line.get("src") else 0.3):
            raise ValueError("结束要比开始晚" if line.get("src") else "补的这句结束要比开始晚（至少 0.3 秒）")
        if member is not None:
            line.pop("member", None)
            if member != AUTO:
                line["member"] = member
        line["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        added.sort(key=lambda a: a["s"])
        save_json(path, doc)
        return line


# ---------- 字幕时间轴：拆开 / 合并 / 改起止 / 还原 ----------
# 转写原文照旧不动：
# 拆开、合并、改过起止的句子都存进 added（和人工补的句子一起），带 src（替掉的原句 [[开始秒, 原文], …]）、原句的逐字时间 w、
# 说话人编号 spk；被 src 指着的原句不再出现（transcript.apply_edits）。「还原」删掉替它的那几句，原句连同原来的改字回来；
# 合并时吃掉的人工补句存进 absorbed，还原时放回去。句子用 item 指：转写里的 {s, orig}、added 里的 {line: 编号}（同 set_labels）。

MIN_PART = 0.05  # 拆开、拖过起止以后一句至少这么长（秒）


def _orig_line(rec: Recording, doc: dict, s: float, orig: str) -> dict:
    """转写里的一句现在的样子（叠加了改字、单句标的说话人），当成替它的句子的底子。"""
    from .transcript import load_named

    key = edit_key(s, orig)
    seg = next((x for x in load_named(rec) if edit_key(x["s"], x["t"]) == key), None)
    if seg is None:
        raise KeyError(f"转写里没有这句（{s} 秒）")
    ed = next((x for x in doc["edits"] if edit_key(x["s"], x["orig"]) == key), {})
    if ed.get("deleted"):
        raise ValueError("这句删掉了（不上字幕），先点「恢复」")
    line = {"s": seg["s"], "e": seg["e"], "text": ed.get("text", orig), "src": [[seg["s"], orig]]}
    for k in ("w", "spk"):
        if seg.get(k):
            line[k] = seg[k]
    if "member" in ed:
        line["member"] = ed["member"]
    return line


def _take(rec: Recording, doc: dict, item: dict) -> tuple[dict, dict | None]:
    """item 指的那句 → (它现在的样子（新的 dict）, 它在 added 里的那条；转写里的原句是 None)。"""
    if item.get("line"):
        a = next((x for x in doc.get("added", []) if x["id"] == item["line"]), None)
        if a is None:
            raise KeyError(f"没有这句 {item['line']}")
        if a.get("deleted"):
            raise ValueError("这句删掉了，先点「恢复」")
        return {k: v for k, v in a.items() if k != "at"}, a
    return _orig_line(rec, doc, float(item["s"]), item["orig"]), None


def _replace(doc: dict, old: list[dict], new: list[dict]) -> list[dict]:
    """added 里去掉 old 这几条、加上 new（没编号的给新编号，编号只增不减），按开始时间排好。返回 new。"""
    ids = {id(x) for x in old}
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for x in new:
        if not x.get("id"):
            doc["added_seq"] = n = int(doc.get("added_seq", 0)) + 1
            x["id"] = f"a{n}"
        x["at"] = now
        if not x.get("w"):
            x.pop("w", None)
    doc["added"] = sorted([a for a in doc.get("added", []) if id(a) not in ids] + new, key=lambda a: a["s"])
    return new


def retime_line(rec: Recording, item: dict, s: float, e: float) -> dict:
    """改一句的起止（字幕时间轴上拖两头）：转写里的原句换成一句带 src 的，补的 / 替过的句子直接改。返回改好的句子。"""
    s, e = round(float(s), 3), round(float(e), 3)
    if e - s < MIN_PART:
        raise ValueError("结束要比开始晚")
    with _lock:
        path, doc = _edit_doc(rec)
        cur, old = _take(rec, doc, item)
        cur.update(s=s, e=e)
        out = _replace(doc, [old] if old else [], [cur])[0]
        save_json(path, doc)
        return out


def _has_word(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def split_line(rec: Recording, item: dict, at_char: int | None = None, at_time: float | None = None) -> list[dict]:
    """把一句拆成两句：at_char（改字框里光标在第几个字符前面）或 at_time（播放位置，对到最近的字缝），见 transcript.split_point。
    第一句到它最后一个字念完，第二句从它第一个字开始念的时候开始；两句都替原来那句（同一个 src），说话人、编号照旧。
    返回 [前一句, 后一句]（前一句沿用原来的编号）。"""
    from .transcript import split_point

    with _lock:
        path, doc = _edit_doc(rec)
        cur, old = _take(rec, doc, item)
        k, t = split_point(cur, at_char, at_time)
        a_txt, b_txt = cur["text"][:k].rstrip(), cur["text"][k:].lstrip()
        if not (_has_word(a_txt) and _has_word(b_txt)):
            raise ValueError("拆开的两边都要有字")
        if not cur["s"] + MIN_PART <= t <= cur["e"] - MIN_PART:
            raise ValueError("拆开的位置要在这句中间")
        w = cur.get("w") or []
        w1, w2 = [x for x in w if x[0] < t - 1e-6], [x for x in w if x[0] >= t - 1e-6]
        e1 = max(cur["s"] + MIN_PART, min(t, w1[-1][1]) if w1 else t)
        first = {**cur, "e": round(e1, 3), "text": a_txt, "w": w1}
        second = {**{k2: v for k2, v in cur.items() if k2 not in ("id", "absorbed")}, "s": round(t, 3), "text": b_txt, "w": w2}
        out = _replace(doc, [old] if old else [], [first, second])
        save_json(path, doc)
        return out


def join_lines(rec: Recording, a_item: dict, b_item: dict) -> dict:
    """把两句合成一句（字接起来，时间从前一句开头到后一句结尾）。说话人用前一句单独标的，没标看后一句的。
    合并的里面有转写原句（或替过原句的）时，新句子带上它们全部的 src；吃掉的人工补句存进 absorbed（还原时放回去）。"""
    with _lock:
        path, doc = _edit_doc(rec)
        (a, ao), (b, bo) = sorted([_take(rec, doc, a_item), _take(rec, doc, b_item)], key=lambda x: (x[0]["s"], x[0]["e"]))
        if ao is not None and ao is bo:
            raise ValueError("是同一句")
        ta, tb = a["text"], b["text"]
        sep = " " if ta[-1:].isascii() and ta[-1:].isalnum() and tb[:1].isascii() and tb[:1].isalnum() else ""
        line = {"s": a["s"], "e": max(a["e"], b["e"]), "text": ta + sep + tb,
                "src": (a.get("src") or []) + (b.get("src") or []),
                "w": sorted((a.get("w") or []) + (b.get("w") or []))}
        spk = a.get("spk") or b.get("spk")
        if spk:
            line["spk"] = spk
        for x in (a, b):
            if "member" in x:
                line["member"] = x["member"]
                break
        if line["src"]:
            absorbed = [y for x in (a, b) for y in x.get("absorbed") or []]
            absorbed += [{k: v for k, v in o.items() if k != "absorbed"} for o in (ao, bo) if o is not None and not o.get("src")]
            if absorbed:
                line["absorbed"] = absorbed
        else:  # 两句都是人工补的：还是一句补的
            line.pop("src")
            line.pop("w", None)
        out = _replace(doc, [o for o in (ao, bo) if o is not None], [line])[0]
        save_json(path, doc)
        return out


def restore_line(rec: Recording, item: dict) -> int:
    """还原：替过 item 那句原句的句子（连同和它们连着的：拆开的另一半、合并进来的别的原句）全删掉，原句回来，吃掉的补句放回去。
    返回还原了几句原句。人工补的句子（没有 src）没有原句可还原，抛 ValueError。"""
    from .transcript import _src_keys

    with _lock:
        path, doc = _edit_doc(rec)
        added = doc.get("added", [])
        if item.get("line"):
            a = next((x for x in added if x["id"] == item["line"]), None)
            if a is None:
                raise KeyError(f"没有这句 {item['line']}")
            keys = _src_keys(a)
            if not keys:
                raise ValueError("这句是人工补的，没有转写原句可还原（不要就删掉）")
        else:
            keys = {edit_key(item["s"], item["orig"])}
        group: dict[str, dict] = {}
        grew = True
        while grew:
            grew = False
            for x in added:
                if x["id"] not in group and _src_keys(x) & keys:
                    group[x["id"]] = x
                    keys |= _src_keys(x)
                    grew = True
        if not group:
            return 0
        back = [y for x in group.values() for y in x.get("absorbed") or []]
        doc["added"] = sorted([x for x in added if x["id"] not in group] + back, key=lambda x: x["s"])
        save_json(path, doc)
        return len(keys)


def set_speaker(rec: Recording, spk: str, member: str) -> dict[str, str]:
    """按说话人编号整批标成员（"" = 标成「其他」（不是成员说的），AUTO = 去掉）。单句标过的句子不受影响。返回现在全部的整批标注。"""
    with _lock:
        path, doc = _edit_doc(rec)
        if member == AUTO:
            doc["speakers"].pop(spk, None)
        else:
            doc["speakers"][spk] = member
        save_json(path, doc)
        return doc["speakers"]


def set_lineup(rec: Recording, members: list[str]) -> list[str]:
    """标本场成员（空 = 去掉）：声纹自动认人只在这几位里挑，审核页面标说话人也只列这几位。按传进来的顺序去重。"""
    with _lock:
        path, doc = _edit_doc(rec)
        members = list(dict.fromkeys(m.strip() for m in members if m.strip()))
        if members:
            doc["lineup"] = members
        else:
            doc.pop("lineup", None)
        save_json(path, doc)
        return members


def set_dm_offset(rec: Recording, offset: float | None) -> float | None:
    """存这场直播的弹幕时间偏移（这个文件的 dm_offset.json，danmaku_render.stream_offset 读；None = 去掉，回到设置页的全局值）。
    整场一起改由调用的一方按 stream.group_of 每个文件存一份（和本场成员一样）。"""
    from .danmaku_render import OFFSET_FILE

    with _lock:
        path = rec.p(OFFSET_FILE)
        if offset is None:
            path.unlink(missing_ok=True)
            return None
        v = round(float(offset), 3)
        save_json(path, {"offset": v, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        return v


# ---------- 话题时间轴上的人工标记（topics_feedback.json）----------
# topics：按话题开始时间（秒，两位小数的字符串）记，话题时间线重跑后起点没变的标记还能对上；
# splits：人觉得这里该分开、但时间线没分的地方
VERDICTS = {"ok": "分得对", "boundary": "边界不对", "summary": "摘要不对", "merge": "该并进上一个"}


def topic_feedback(rec: Recording) -> dict:
    with _lock:
        path = rec.p("topics_feedback.json")
        return load_json(path) if path.exists() else {"topics": {}, "splits": []}


def set_topic_feedback(rec: Recording, start: float, verdict: str | None, note: str = "", title: str = "",
                       fix_start: float | None = None) -> dict:
    """标一个话题；verdict 为空且没写备注 = 撤销。fix_start：人听出来的分界应该在哪（秒），给了就记下、
    没给沿用之前标的；标成"分得对"时去掉。"""
    if verdict is not None and verdict not in VERDICTS:
        raise ValueError(f"只能是 {'、'.join(VERDICTS)}")
    with _lock:
        fb = topic_feedback(rec)
        key = f"{float(start):.2f}"
        if verdict or note.strip():
            old = fb["topics"].get(key, {})
            fix = round(float(fix_start), 2) if fix_start is not None else old.get("fix_start")
            fb["topics"][key] = {"verdict": verdict, "note": note.strip(), "title": title,
                                 "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 **({"fix_start": fix} if fix is not None and verdict != "ok" else {})}
        else:
            fb["topics"].pop(key, None)
        save_json(rec.p("topics_feedback.json"), fb)
        return fb


def set_split(rec: Recording, t: float, add: bool) -> dict:
    """加 / 删一个"这里该分开"的标记（3 秒内的算同一个）。"""
    with _lock:
        fb = topic_feedback(rec)
        fb["splits"] = [x for x in fb["splits"] if abs(x["t"] - t) > 3]
        if add:
            fb["splits"] = sorted(fb["splits"] + [{"t": round(float(t), 2), "at": time.strftime("%Y-%m-%d %H:%M:%S")}],
                                  key=lambda x: x["t"])
        save_json(rec.p("topics_feedback.json"), fb)
        return fb


def park_edits(rec: Recording, segs: list[dict], spk: set | None = None) -> dict:
    """重新转写（retx.py）换上新的转写 segs 以后，把挂在旧转写上、在新转写里会挂错的人工标注从 transcript_edits.json 收起来：
    按说话人编号整批标的（新转写的编号是另一套，留着会标到别人头上）全部收；拆 / 并 / 调过起止的句子（带 src）
    替掉的原句在新转写里找不到的收（留着会和新转写的句子叠在一起）。改字、单句标的说话人按「开始时间 + 原文」对应，
    对不上的本来就不生效，留着不动；人工补的漏句（没有 src）也留着。返回收起来的 {speakers, added}，换回时 unpark_edits 放回去。
    spk：只换了一段（跟直播中重转已转完的部分）时只收这几个编号（换掉的那段里用过、留下的句子没用的），别的编号照样生效。"""
    keys = {edit_key(s["s"], s["t"]) for s in segs}
    with _lock:
        path, doc = _edit_doc(rec)
        added = doc.get("added") or []
        gone = [a for a in added if a.get("src") and not all(edit_key(s, o) in keys for s, o in a["src"])]
        took = {k: v for k, v in doc["speakers"].items() if spk is None or k in spk}
        parked = {"speakers": took, "added": gone}
        if took or gone:
            doc["speakers"] = {k: v for k, v in doc["speakers"].items() if k not in took}
            doc["added"] = [a for a in added if a not in gone]
            save_json(path, doc)
        return parked


def unpark_edits(rec: Recording, parked: dict, merge: bool = False) -> None:
    """换回旧转写时把当时收起来的人工标注放回去（park_edits 反过来）：整批标的说话人换成当时的，收起来的句子加回来。
    merge：只换回一段（retx 的「已转完的部分」）时，收起来的编号加进现在的，别的编号不动。"""
    with _lock:
        path, doc = _edit_doc(rec)
        doc["speakers"] = {**(doc["speakers"] if merge else {}), **dict(parked.get("speakers") or {})}
        have = {a.get("id") for a in doc.get("added") or []}
        back = [a for a in parked.get("added") or [] if a.get("id") not in have]
        if back:
            doc["added"] = sorted((doc.get("added") or []) + back, key=lambda a: a["s"])
            seq = max((int(a["id"][1:]) for a in back if str(a.get("id", ""))[1:].isdigit()), default=0)
            doc["added_seq"] = max(int(doc.get("added_seq", 0)), seq)
        save_json(path, doc)
