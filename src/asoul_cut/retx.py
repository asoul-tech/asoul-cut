"""重新转写：录播文件还在，转写出了问题就整份重新转一遍、替换现在的（审核页面顶栏「转写」→「重新转写」，asoul-cut retranscribe）。

。

- 按「转写来源」里选的转，转之前按现在的文件重新量时长，
  跟直播边转边写的音频不够长就重新提取。
- 旧的整份留着（工作目录 transcript_old/<时间>/：transcript.json、topics.json，以及挂在旧转写上、换了会挂错的人工标注 parked.json），
  「换回上一份」把它换回来（现在的那份同样留一份，所以能来回换），最多留 KEEP 份。
- 人工改的字、单句标的说话人按「开始时间 + 原文」对应：新转写里同一句还在的照样生效，对不上的不生效（还留在 transcript_edits.json 里）；
  按编号整批标的说话人、拆 / 并 / 调过起止的句子会挂错，跟着旧的一起收起来（store.park_edits），换回时放回去。人工补的漏句留着。
- 转完：开了 AI 修正的补修新句子，开了话题时间线的重新分；选了「重新选片」、候选又都没人动过的重新选（有人审核过、动过的不重挑）。
候选按时间挂，不受影响。

跟直播中只重转已转完的部分：
- 整份重新转写要等跟完：跟直播的进程每块往 transcript.json 里追加，两边一起写会互相盖掉。这里只转 [0, upto)（upto = 现在转写到的地方），
  用自己的火山（跟直播的本地模型正占着显卡，本地后端不做），跟直播照常往后转。
- 转写只有一个写的人：转好的放进工作目录的 retx_part.json，跟直播的进程下一轮循环换上（follow 里调 apply_part）；跟直播没在跑（暂停了、停下等恢复、
  已经跟完）的，任务拿到跟直播的锁（follow.run_lock）自己换（apply_pending）。换的时候 [0, upto) 里的句子换成新的，后面的不动；
  旧的整份照样留进 transcript_old（info 记 upto），「换回上一份」也只换回这一段（同样走 retx_part.json）。
- 话题时间线、AI 修正按行号记的：话题按时间换到新句子上（time_map + topics.remap），不重新分；AI 修正任务里先把新句子修好，
  拼上原来的（修到第几句跟着换），跟直播那边不用从头修。人工标注：只收换掉的那段用过的说话人编号（store.park_edits 的 spk）。
"""

from __future__ import annotations

import bisect
import shutil
import time
import wave
from pathlib import Path

import numpy as np

from . import asr, media, retime, store, txutil, usage
from .session import Recording, load_json, save_json

DIR = "transcript_old"
KEEP = 3
FILES = ("transcript.json", "topics.json")  # 跟着转写一起换的（话题时间线是按转写分的，留着换回时不用再花钱重分）
PART = "retx_part.json"            # 跟直播中重转好的「已转完那段」（或者要换回的那段）：等跟直播的进程换上，换完删掉
PART_DONE = "retx_part_done.json"  # 换上了：结果（任务在等的话读走、删掉）
PART_WAIT_SEC = 900                # 重转好以后最多等跟直播那边换上多久（它正在转一块、问选片模型时要等这一轮做完）
UNDO_WAIT_SEC = 20                 # 换回上一段时页面上等多久（等不到就让跟直播那边下一轮换）
MIN_PART_SEC = 10
SR = 16000


def _count(t: dict) -> dict:
    segs = t.get("segments") or []
    return {"n": len(segs), "end": round(max((float(s["e"]) for s in segs), default=0.0), 1),
            "model": str(t.get("model") or t.get("backend") or "")}


def backups(rec: Recording) -> list[dict]:
    """留着的旧转写，新的在前：[{id, at, why, n, end, model}]。"""
    root = rec.work / DIR
    out = []
    for d in sorted(root.iterdir() if root.exists() else [], reverse=True):
        try:
            out.append({"id": d.name, **load_json(d / "info.json")})
        except (OSError, ValueError):
            continue
    return out


def _save_version(rec: Recording, why: str, upto: float | None = None) -> Path | None:
    """现在的转写（连同话题时间线）复制一份进 transcript_old；还没有转写返回 None。
    upto：只换 [0, upto) 那段（跟直播中重转已转完的部分）留的，换回时也只换回这一段。"""
    if not rec.has("transcript.json"):
        return None
    t = load_json(rec.p("transcript.json"))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    d = rec.work / DIR / stamp
    n = 1
    while d.exists():
        n += 1
        d = rec.work / DIR / f"{stamp}-{n}"
    d.mkdir(parents=True)
    for f in FILES:
        if rec.has(f):
            shutil.copy2(rec.p(f), d / f)
    cnt = _count(t)
    if upto is not None:
        segs = [s for s in t.get("segments") or [] if s["s"] < upto]
        cnt = {**cnt, "n": len(segs), "end": round(max((float(s["e"]) for s in segs), default=0.0), 1), "upto": round(upto, 2)}
    save_json(d / "info.json", {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "why": why, **cnt})
    return d


def _prune(rec: Recording) -> None:
    for b in backups(rec)[KEEP:]:
        shutil.rmtree(rec.work / DIR / b["id"], ignore_errors=True)


def _orphans(rec: Recording, segs: list[dict]) -> int:
    """人工改过字 / 单句标过说话人的句子里，在这份转写里对不上（不生效）的有几句。"""
    from .transcript import edit_key, load_edit_doc

    keys = {edit_key(s["s"], s["t"]) for s in segs}
    return sum(edit_key(e["s"], e["orig"]) not in keys for e in load_edit_doc(rec).get("edits", []))


def _following(rec: Recording) -> bool:
    from . import stream

    return stream.following(rec)


def plan(rec: Recording) -> dict:
    """审核页面「重新转写」那块要显示的：现在这份、留着的旧的、会怎么转、大概花多少、能不能顺便重新选片。"""
    from .follow import _touched

    cfg = rec.cfg
    t = load_json(rec.p("transcript.json")) if rec.has("transcript.json") else {}
    backend = cfg["asr"]["backend"]
    following = _following(rec)
    # 跟直播中 meta 的时长是开始跟时量的（几秒）：按转写到的地方估
    dur = max(float(rec.meta.get("duration") or 0), float(t.get("covered") or 0) if following else 0.0)
    if backend == "volcengine":
        via = "self"
        cost = _volc_cost(cfg, dur)
    else:
        via, cost = "local", 0.0
    cands = store.load(rec).get("candidates", []) if rec.has("candidates.json") else []
    doc = load_edit_doc_safe(rec)
    return {"current": _count(t) if t else None, "backups": backups(rec), "via": via,
            "backend": backend, "duration": dur, "cost": None if cost is None else round(cost, 2),
            "candidates": len(cands), "touched": sum(_touched(c) for c in cands), "following": following,
            "part": _part_plan(rec, t) if following else None,
            "edits": len(doc.get("edits") or []), "speakers": len(doc.get("speakers") or {}),
            "lines": sum(bool(a.get("src")) for a in doc.get("added") or [])}


def _volc_cost(cfg: dict, sec: float) -> float | None:
    price, _ = usage.price_of(cfg, "volcengine", cfg["asr"]["volcengine"].get("resource_id", ""))
    return usage.cost_of(price, time.time(), audio_sec=sec)[0] if price else None


def _part_plan(rec: Recording, t: dict) -> dict:
    """跟直播中「重转已转完的部分」那块：转到哪、几句、大概花多少、为什么不能转（why）、有没有转好了还没换上的（pending）。"""
    cfg = rec.cfg
    upto = float(t.get("covered") or 0)
    why = ""
    if cfg["asr"]["backend"] != "volcengine":
        why = "跟直播中只能用火山重转（本地模型正给跟直播用着）：跟完再整份重新转写"
    elif upto < MIN_PART_SEC:
        why = "还没转写多少，转完一块再重转"
    cost = _volc_cost(cfg, upto) if cfg["asr"]["backend"] == "volcengine" else None
    try:
        pend = load_json(rec.p(PART)) if rec.has(PART) else None
    except (OSError, ValueError):
        pend = None
    return {"upto": round(upto, 2), "n": sum(s["s"] < upto for s in t.get("segments") or []),
            "cost": None if cost is None else round(cost, 2), "why": why,
            "pending": {"upto": pend.get("upto"), "why": pend.get("why", ""), "at": pend.get("at", "")} if pend else None}


def load_edit_doc_safe(rec: Recording) -> dict:
    from .transcript import load_edit_doc

    try:
        return load_edit_doc(rec)
    except (OSError, ValueError):
        return {}


def _after(rec: Recording, log, reselect: bool, report: dict) -> None:
    """换了转写以后：补 AI 修正、重新分话题（重新选片时选片自己分）、按要求重新选片。都是锦上添花，出错只记下。"""
    from . import correct, pipeline, topics
    from .follow import _touched

    cfg = rec.cfg
    if cfg["correct"]["enabled"]:
        try:
            correct.run_correct(rec, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"  AI 修正没做成（不影响用）：{e}")
    cands = store.load(rec).get("candidates", []) if rec.has("candidates.json") else []
    touched = sum(_touched(c) for c in cands)
    if (reselect or not rec.has("candidates.json")) and not touched:
        log("  重新选片" + ("（先分话题）" if cfg["topics"]["enabled"] else ""))
        got = pipeline.select(rec, force=True, log=log)
        report["reselected"] = sum(not c.get("dropped") for c in got)
        return
    if reselect:
        log(f"  有 {touched} 条候选审核过 / 动过，不重新选片（会冲掉审核结果）：漏掉的在审核页面里「＋ 新建片段」补")
        report["reselect_skipped"] = touched
    if cfg["topics"]["enabled"]:
        try:
            topics.run_topics(rec, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"  话题时间线没重新分成（不影响用，起标题时少了话题背景）：{e}")


@usage.scoped  # 转写、选片调模型的用量记在这场录播名下
def run(rec: Recording, reselect: bool = False, log=print) -> dict:
    """重新转写整个文件、替换现在的转写。返回 {backup, old, new, parked_speakers, parked_lines, orphans, reselected / reselect_skipped}。"""
    from . import pipeline

    t0 = time.time()
    rec.p(PART).unlink(missing_ok=True)  # 跟直播中重转好、还没换上的那段：整份都要重转了，用不着
    meta = rec.meta | media.probe(rec.cfg, rec.src)  # 文件可能比上次量的长（跟直播崩了、录播姬还在写）
    old_dur = float(rec.meta.get("duration") or 0)
    save_json(rec.p("meta.json"), meta)
    if abs(meta["duration"] - old_dur) > 1:
        log(f"  录播时长按现在的文件重新量：{media.fmt_ts(old_dur)} → {media.fmt_ts(meta['duration'])}")
    wav = rec.p("audio.wav")
    if wav.exists() and pipeline._wav_sec(wav) < meta["duration"] - 5:
        try:
            wav.unlink()  # 跟直播边转边写的，只到断的地方
        except OSError as e:
            raise RuntimeError("这个录播的跟直播好像还在跑（音频还在写）：等它跟完，或者在「运行状态」里取消它再重新转写") from e
    old = load_json(rec.p("transcript.json")) if rec.has("transcript.json") else None
    bak = _save_version(rec, "重新转写前")
    try:
        asr.run_transcribe(rec, force=True, log=log)
    except BaseException:
        if bak is not None:  # 没转成：换回原来的，别留下半截
            for f in FILES:
                if (bak / f).exists():
                    shutil.copy2(bak / f, rec.p(f))
            shutil.rmtree(bak, ignore_errors=True)
        raise
    new = load_json(rec.p("transcript.json"))
    segs = new.get("segments") or []
    parked = store.park_edits(rec, segs)
    if bak is not None:
        save_json(bak / "parked.json", parked)
    report = {"backup": bak.name if bak else "", "old": _count(old) if old else None, "new": _count(new),
              "parked_speakers": len(parked["speakers"]), "parked_lines": len(parked["added"]), "orphans": _orphans(rec, segs)}
    _after(rec, log, reselect, report)
    if old and "reselected" not in report:
        retime.apply(rec, retime.Shift.by_text(old.get("segments") or [], segs), "重新转写后字幕时间变了", segs, log=log)
    if rec.has("live.json") and _following(rec):
        pipeline._mark_done(rec)  # 跟直播早就停了：录播姬写完了的标成做完，接收端重启时不再从头跟
    _prune(rec)
    log(f"  重新转写完成：{report['old']['n'] if old else 0} 句 → {report['new']['n']} 句，用时 {time.time() - t0:.0f}s"
        + (f"；按编号标的说话人 {report['parked_speakers']} 个、拆并调过的 {report['parked_lines']} 句跟着旧转写收起来了" if parked["speakers"] or parked["added"] else "")
        + (f"；改过字的 {report['orphans']} 句在新转写里对不上，不生效" if report["orphans"] else "")
        + ("。不满意可以「换回上一份」" if bak else ""))
    return report


# ---------- 跟直播中只重转已转完的部分 ----------

def _read_head(wav: Path, sec: float) -> np.ndarray:
    """audio.wav 的前 sec 秒（16k float32）。跟直播正在往后写：头里记的长度可能是旧的，按文件里实际有的字节读。"""
    n = int(round(sec * SR))
    with open(wav, "rb") as f:
        head = f.read(44)
        if head[:4] == b"RIFF" and head[36:40] == b"data":  # 跟直播写的（follow.WavWriter）：数据从第 44 字节开始
            data = f.read(n * 2)
        else:  # ffmpeg 提取的：数据块前面可能有别的块
            with wave.open(str(wav), "rb") as w:
                data = w.readframes(n)
    return np.frombuffer(data[:len(data) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0


def _dm_events(rec: Recording) -> list[dict]:
    """弹幕（出热词用）：跟直播中还没有 danmaku.json，照跟直播的读法读正在写的 XML（不写 danmaku.json，那是收尾时写的）。"""
    if rec.has("danmaku.json"):
        return load_json(rec.p("danmaku.json"))
    from .danmaku import XmlTail

    return sorted(XmlTail(rec.src.with_suffix(".xml")).poll(), key=lambda e: e["t"])


def _name(rec: Recording, segs: list[dict], audio: np.ndarray, log) -> dict:
    """声纹认成员（开着声纹才认，句子带上 member），返回 {编号: 结果}；本场成员标过的只在那几位里认。"""
    from . import voiceprint as vp

    if not any(s.get("spk") for s in segs):
        return {}
    got = vp.load(rec.cfg, log)
    if not got:
        return {}
    bank, emb = got
    return vp.name_speakers(segs, audio, rec.cfg, embedder=emb, bank=bank, log=log, allowed=vp.lineup_of(rec))


@usage.scoped  # 转写、AI 修正调模型的用量记在这场录播名下
def run_part(rec: Recording, log=print) -> dict:
    """跟直播中：用自己的火山把已经转完的 [0, 现在转写到的地方) 重新转一份，交给跟直播的进程换上（它没在跑就在这里换）。
    返回换上的结果（apply_part 的 report）；等了 PART_WAIT_SEC 它还没换上返回 {pending: True}（它下一轮会换）。"""
    from . import correct

    cfg = rec.cfg
    t = load_json(rec.p("transcript.json")) if rec.has("transcript.json") else {}
    pp = _part_plan(rec, t)
    if pp["why"]:
        raise ValueError(pp["why"])
    upto = float(pp["upto"])
    wav = rec.p("audio.wav")
    if not wav.exists():
        raise RuntimeError("找不到跟直播录下的声音（工作目录的 audio.wav），重转不了；跟完再整份重新转写")
    audio = _read_head(wav, upto)
    if len(audio) < (upto - 1) * SR:
        raise RuntimeError(f"跟直播录下的声音只到 {media.fmt_ts(len(audio) / SR)}，比转写到的 {media.fmt_ts(upto)} 短，重转不了；跟完再整份重新转写")
    rec.p(PART_DONE).unlink(missing_ok=True)
    log(f"  用自己的火山重转已经转完的 0:00:00–{media.fmt_ts(upto)}（{pp['n']} 句）：跟直播照常往后转，转好了前面这段换成新的")
    from .asr.volcengine import model_name, transcribe

    segs = transcribe(None, cfg, log, events=_dm_events(rec), audio=audio)
    speakers = _name(rec, segs, audio, log)
    fixes, ai_ok = [], False
    if cfg["correct"]["enabled"] and segs:  # 新句子这里先修好：换上以后跟直播那边接着往后修，不用从头修
        try:
            fixes, ai_ok = correct.fix_lines(rec, segs, log=log), True
            log(f"  AI 修正：{len(segs)} 句里改了 {len(fixes)} 句")
        except Exception as e:  # noqa: BLE001 — 修正没做成：换上以后跟直播那边从头修
            log(f"  AI 修正没做成（换上以后跟直播那边从头修）：{e}")
    del audio
    save_json(rec.p(PART), {"kind": "redo", "upto": upto, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "why": "重转已转完的部分前",
                            "model": model_name(cfg), "segments": segs, "speakers": speakers, "fixes": fixes, "ai_ok": ai_ok,
                            "origin": [{"t0": 0.0, "t1": round(upto, 3), "src": "self"}]})
    return _wait_applied(rec, log, PART_WAIT_SEC)


def _wait_applied(rec: Recording, log, wait: float) -> dict:
    """等 retx_part.json 换上：跟直播没在跑就这里换；在跑就等它下一轮换（读它写的 retx_part_done.json）。等不到返回 {pending: True}。"""
    end, said = time.time() + wait, False
    while True:
        rep = apply_pending(rec, log)
        if rep is not None:
            return rep
        if not rec.has(PART):  # 跟直播那边换上了
            try:
                rep = load_json(rec.p(PART_DONE))
                rec.p(PART_DONE).unlink(missing_ok=True)
                return rep
            except (OSError, ValueError):
                return {"applied": True}
        if time.time() >= end:
            log("  跟直播那边这一轮还没做完、还没换上：它下一轮会自己换上")
            return {"pending": True}
        if not said:
            said = True
            log("  转好了，等跟直播那边换上（它手上这一块转完就换）")
        time.sleep(2)


def apply_pending(rec: Recording, log=print) -> dict | None:
    """跟直播没在跑（暂停了、停下等恢复、跟完了）时在这里把 retx_part.json 换上：拿着跟直播的锁换，换的时候它起不来。
    跟直播在跑（锁拿不到）、没有要换的返回 None。"""
    if not rec.has(PART):
        return None
    from .follow import run_lock
    from .transcript import write_srt

    lk = run_lock(rec)
    try:
        lk.__enter__()
    except RuntimeError:  # 跟直播在跑：它自己换
        return None
    try:
        if not rec.has(PART):
            return None
        t = load_json(rec.p("transcript.json")) if rec.has("transcript.json") else {"segments": []}
        segs = list(t.get("segments") or [])
        speakers = dict(t.get("speakers") or {})
        before = list(segs)
        st = txutil.topics_before(rec, before)
        got = apply_part(rec, segs, speakers, txutil.covered_sec(rec, t), log)
        if got is None:
            return {"dropped": True}
        rep, fmap = got
        t["segments"] = segs
        if speakers:
            t["speakers"] = speakers
        else:
            t.pop("speakers", None)
        save_json(rec.p("transcript.json"), t)
        write_srt(segs, rec.p("transcript.srt"))
        txutil.topics_after(rec, st, segs, fmap, len(before))
        rec.p(PART_DONE).unlink(missing_ok=True)  # 结果直接返回，不用等人读
        return rep
    finally:
        lk.__exit__(None, None, None)


def apply_part(rec: Recording, segs: list[dict], speakers: dict, cover: float, log=print,
               shifts: list | None = None):
    """把 retx_part.json 换进转写（原地改 segs / speakers）：[0, upto) 的句子换成新的，后面的不动。
    换之前现在的 transcript.json（调用的人先存好）整份留进 transcript_old（info 记 upto）；换掉那段用过的整批标的说话人编号、
    对不上的拆并句子收起来；AI 修正拼上新句子的。返回 (report, 老行号 → 新行号的 f)，
    话题时间线由调用的人照 f 换（topics.remap）。没有要换的、和现在的转写对不上（转写重做过）返回 None。"""
    try:
        p = load_json(rec.p(PART))
    except (OSError, ValueError):
        rec.p(PART).unlink(missing_ok=True)
        return None
    upto = float(p.get("upto") or 0)
    if upto <= 0 or upto > cover + 1:
        log(f"  重转好的那段（到 {media.fmt_ts(upto)}）比现在的转写（到 {media.fmt_ts(cover)}）还长，转写重做过了：不换了")
        rec.p(PART).unlink(missing_ok=True)
        return None
    before = list(segs)
    cut = [s for s in segs if s["s"] < upto]
    keep = [s for s in segs if s["s"] >= upto]
    new = sorted((dict(s) for s in p.get("segments") or []), key=lambda s: s["s"])
    bak = _save_version(rec, p.get("why") or "重转已转完的部分前", upto=upto)
    segs[:] = new + keep
    gone = {s.get("spk") for s in cut if s.get("spk")} - {s.get("spk") for s in keep}
    for k in gone:
        speakers.pop(k, None)
    speakers.update(p.get("speakers") or {})
    parked = store.park_edits(rec, segs, spk=gone)
    if bak is not None:
        save_json(bak / "parked.json", parked)
    if p.get("unpark"):
        store.unpark_edits(rec, p["unpark"], merge=True)
    _ai_splice(rec, before, segs, len(cut), len(new), p)
    if p.get("restore"):  # 换回上一段：换回来的那份不用再留
        shutil.rmtree(rec.work / DIR / str(p["restore"]), ignore_errors=True)
    _prune(rec)
    undo = p.get("kind") == "undo"
    rep = {"kind": p.get("kind", "redo"), "upto": round(upto, 2), "old": {"n": len(cut)}, "new": {"n": len(new)},
           "backup": bak.name if bak else "", "parked_speakers": len(parked["speakers"]), "parked_lines": len(parked["added"]),
           "orphans": _orphans(rec, segs), "applied": True}
    save_json(rec.p(PART_DONE), rep)
    rec.p(PART).unlink(missing_ok=True)
    log(f"  {'换回了' if undo else '换上了重转的'} 0:00:00–{media.fmt_ts(upto)}：{len(cut)} 句 → {len(new)} 句，后面的不动"
        + (f"；这段里按编号标的说话人 {len(parked['speakers'])} 个、拆并调过的 {len(parked['added'])} 句跟着旧的收起来了"
           if parked["speakers"] or parked["added"] else "")
        + (f"；改过字的 {rep['orphans']} 句对不上，不生效" if rep["orphans"] else "") + "。不满意可以「换回上一份」")
    # 候选、念 SC / 弹幕的位置按一样的原话跟着挪；shifts 是跟直播那边的（它手里还没合的候选也要挪）
    sh = retime.Shift.by_text(cut, new)
    retime.apply(rec, sh, "重转了已转完的部分，字幕时间变了", segs, log=log)
    if shifts is not None:
        shifts.append(sh)
    return rep, time_map(before, segs)


def _ai_splice(rec: Recording, before: list[dict], after: list[dict], n_cut: int, n_new: int, p: dict) -> None:
    """AI 修正（transcript_ai.json，按「开始时间 + 原文」记、修到第几句 covered）：新句子的修正加进去，修到第几句跟着换；
    旧句子的修正留着（换回来时又对得上）。新那段没修成（ai_ok 假）的从头修（covered 0，跟直播那边 / 下次补修）。原来就对不上的不动。"""
    from . import correct
    from .transcript import edit_key

    data = txutil.ai_before(rec, before)
    if data is None:
        return
    c = int(data.get("covered", 0))
    have = {edit_key(f["s"], f["raw"]) for f in data.get("fixes", [])}
    data["fixes"] = data.get("fixes", []) + [f for f in p.get("fixes") or [] if edit_key(f["s"], f["raw"]) not in have]
    data["covered"] = min(len(after), n_new + max(0, c - n_cut)) if p.get("ai_ok") else 0
    data["fp"] = correct._fp(after, data["covered"])
    save_json(rec.p(correct.FILE), data)


def time_map(before: list[dict], after: list[dict]):
    """换了一段句子以后老的第 j 句现在是第几句（话题时间线按行号记的跟着换，见 topics.remap）：还在的按是不是同一个句子对象认，
    换掉的按时间：「从这句开始」算到开始不早于它的第一句，「到这句为止」算到开始早于它结尾的最后一句。"""
    pos = {id(s): i for i, s in enumerate(after)}
    starts = [s["s"] for s in after]

    def f(j: int, end: bool = False) -> int:
        if j < 0:
            return j
        if j >= len(before):
            return len(after) - 1 if end else len(after)
        i = pos.get(id(before[j]))
        if i is not None:
            return i
        if end:
            return bisect.bisect_left(starts, before[j]["e"]) - 1
        return bisect.bisect_left(starts, before[j]["s"])

    return f


def _undo_part(rec: Recording, b: dict, log) -> dict:
    """换回只换了一段的那份（跟直播中重转已转完的部分时留的）：只换回 [0, upto)，后面的不动；跟直播在跑就交给它换。"""
    src = rec.work / DIR / b["id"]
    old = load_json(src / "transcript.json")
    upto = float(b["upto"])
    segs = [s for s in old.get("segments") or [] if s["s"] < upto]
    used = {s.get("spk") for s in segs}
    rec.p(PART_DONE).unlink(missing_ok=True)
    save_json(rec.p(PART), {"kind": "undo", "upto": upto, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "why": "换回旧转写前",
                            "segments": segs, "speakers": {k: v for k, v in (old.get("speakers") or {}).items() if k in used},
                            "fixes": [], "ai_ok": True,
                            "unpark": load_json(src / "parked.json") if (src / "parked.json").exists() else {}, "restore": b["id"]})
    rep = _wait_applied(rec, log, UNDO_WAIT_SEC)
    return {**rep, "restored": b, "now": {"n": len(segs)}, "part": True}


def undo(rec: Recording, log=print) -> dict:
    """换回最近留着的那份旧转写；现在这份同样留一份（再点一次就换回来）。只是换文件，不调模型。
    最近那份是跟直播中只换了一段时留的：只换回那一段（跟直播中也能换）。"""
    lst = backups(rec)
    if not lst:
        raise ValueError("没有留着的旧转写")
    if rec.has(PART) and apply_pending(rec, log) is None and rec.has(PART):
        raise ValueError("还有一段转好了、在等跟直播那边换上（它手上这一块转完就换），换上了再换回")
    lst = backups(rec)
    if lst[0].get("upto") is not None:
        return _undo_part(rec, lst[0], log)
    if _following(rec) and not rec.has("closed.json"):
        raise ValueError("这个录播还在跟直播，跟完再换")
    src = rec.work / DIR / lst[0]["id"]
    old = load_json(src / "transcript.json")
    now_segs = (load_json(rec.p("transcript.json")).get("segments") or []) if rec.has("transcript.json") else []
    cur = _save_version(rec, "换回旧转写前")
    parked_now = store.park_edits(rec, old.get("segments") or [])
    if cur is not None:
        save_json(cur / "parked.json", parked_now)
    for f in FILES:
        if (src / f).exists():
            shutil.copy2(src / f, rec.p(f))
        elif f != "transcript.json" and rec.has(f):
            rec.p(f).unlink()  # 那时还没分话题：现在的对不上了，下次用到时重新分
    from .transcript import write_srt

    write_srt(old.get("segments") or [], rec.p("transcript.srt"))
    parked = load_json(src / "parked.json") if (src / "parked.json").exists() else {}
    store.unpark_edits(rec, parked)
    shutil.rmtree(src, ignore_errors=True)
    _prune(rec)
    rep = {"restored": lst[0], "now": _count(old), "orphans": _orphans(rec, old.get("segments") or [])}
    log(f"  换回了 {lst[0]['at']} 留的那份转写（{rep['now']['n']} 句）；刚才那份也留着，可以再换回来")
    if now_segs:  # 候选、念 SC / 弹幕的位置按一样的原话跟着换回来的转写挪
        retime.apply(rec, retime.Shift.by_text(now_segs, old.get("segments") or []), "换回旧转写后字幕时间变了",
                     old.get("segments") or [], log=log)
    return rep
