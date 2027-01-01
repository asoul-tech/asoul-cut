"""流水线编排。

prepare：  音频 → 转写 → 弹幕 → 话题时间线 → AI 定位 → 预览     （全自动，下播后跑）
人工确认：  review 界面里调整起止、通过 / 驳回
finish：   标题候选 → 二刀渲染 + 字幕 → 封面 → 清单
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Callable

from . import asr, categories, correct, cover, cut, danmaku, dmread, highlight, media, modules, render, runtime, sc, store, styles, title, usage
from .session import Recording, load_json, read_record_info, save_json

Log = Callable[[str], None]
MANIFEST = "info.json"  # clips/<id>/ 下的清单

# 已有的转写离文件结尾还差这么多秒以上，算没转完（转写本来就不一定转到最后一秒：结尾没人说话）
SHORT_SEC = 60.0


def _covered(t: dict) -> float:
    """转写盖到了第几秒：跟直播的记着 covered；都没有就看最后一句。"""
    if t.get("covered") is not None:
        return float(t["covered"])
    ends = [float(o["t1"]) for o in t.get("origin") or []] + [float(s["e"]) for s in t.get("segments") or []]
    return max(ends, default=0.0)


def _wav_sec(wav: Path) -> float:
    """audio.wav（16k 单声道 16 位，ensure_audio / 跟直播写的）有多长。"""
    return max(0.0, (wav.stat().st_size - 44) / 32000)


def _after_follow(rec: Recording, log: Log) -> dict | None:
    """跟直播没跑完（live.json 不是 done：一开头就崩了、跟到一半出错、被取消）的录播拿来「处理录播」：
    meta.json 里的时长是开始跟时探测的（只有几秒），音频、转写、候选也只到断的地方，原样跳过就只处理了开头。

    这里按现在的文件重新探测；音频不够长的重新提取，转写没盖住的重新转写，弹幕重新解析，
    候选没人动过就重新选片（有人审核过、动过的不重挑，会冲掉审核结果）。返回各步要不要重做，不是这种情况返回 None。"""
    if not rec.has("live.json"):
        return None
    try:
        if load_json(rec.p("live.json")).get("status") == "done":
            return None
    except (OSError, ValueError):
        return None
    old = float(rec.meta.get("duration") or 0)
    meta = rec.meta | media.probe(rec.cfg, rec.src)
    if rec.xml and not meta.get("record_info"):
        meta["record_info"] = read_record_info(rec.xml)
    save_json(rec.p("meta.json"), meta)
    dur = meta["duration"]
    log(f"  这个录播的跟直播没跑完：按现在的文件重新量时长（开始跟时记的 {media.fmt_ts(old)}，现在 {media.fmt_ts(dur)}）")
    wav = rec.p("audio.wav")
    if wav.exists() and _wav_sec(wav) < dur - 5:
        try:
            wav.unlink()  # 跟直播边转边写的，只到断的地方
        except OSError as e:  # Windows 上跟直播还开着它在写
            raise RuntimeError("这个录播的跟直播好像还在跑（音频还在写）：等它跟完，或者在「运行状态」里取消它再处理") from e
    redo = {"transcript": False, "danmaku": True, "highlight": False}
    if rec.has("transcript.json"):
        cov = _covered(load_json(rec.p("transcript.json")))
        if cov < dur - SHORT_SEC:
            log(f"  已有的转写只到 {media.fmt_ts(cov)}：重新转写")
            redo["transcript"] = True
    if rec.has("candidates.json"):
        from .follow import _touched

        cands = store.load(rec).get("candidates", [])
        if any(_touched(c) for c in cands):
            if redo["transcript"]:
                log("  已经有审核过 / 动过的候选，不重新选片（会冲掉审核结果）：后面没选到的，在审核页面里手动加片段")
        else:
            redo["highlight"] = True  # 之前的候选是按没转完的转写选的
    return redo


def _resumable(rec: Recording) -> None:
    """文件还在写、跟直播的断点留着时：这次整份重转的 transcript.json 没有跟直播用的「转到哪」（covered_samples），
    跟直播续跑（接收端重启、「继续」）会按 0 算——清空 audio.wav 从头再转、句子接在这份后面重复一遍。
    补上 = audio.wav 有多长（这份转写就是转的它），续跑从这里往后接。跟直播自己写的（已经有了）不动。"""
    if not rec.has("transcript.json") or not rec.has("audio.wav"):
        return
    t = load_json(rec.p("transcript.json"))
    if "covered_samples" in t:
        return
    n = max(0, (rec.p("audio.wav").stat().st_size - 44) // 2)
    save_json(rec.p("transcript.json"), {**t, "covered": round(n / 16000, 2), "covered_samples": n})


def _mark_done(rec: Recording) -> None:
    """处理录播做完了：录播姬写完了这个文件的，跟直播的断点标成做完，接收端重启时不再从头跟一遍。"""
    if not rec.has("closed.json") and time.time() - rec.src.stat().st_mtime < 600:
        _resumable(rec)
        return  # 文件还在写（直播还没完）：留着断点，跟直播还能接着跟
    live = load_json(rec.p("live.json"))
    save_json(rec.p("live.json"), {**live, "status": "done", "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "by": "prepare"})


def _clip_sec(rec: Recording, c) -> float:
    """候选成片有多长（多段的加起来，不算转场重叠）：任务性能里的「处理的媒体时长」。"""
    c = store.get(rec, c) if isinstance(c, str) else c
    return sum(max(0.0, float(p["e"]) - float(p["s"])) for p in cut.parts_of(c))


@usage.timed("prepare", media=lambda rec, *a, **k: rec.meta.get("duration"))  # 做完记一条任务性能（耗时、资源占用）
@usage.scoped  # 里面调模型的用量记在这场录播名下（usage.py）
def prepare(rec: Recording, force: bool = False, log: Log = print, style: str | None = None, previews: bool = False,
            clip: bool = False, ai: bool = True) -> list[dict]:
    """clip：剪好的片段（Recording.open 也要带 clip）——只转写、认说话人，不分话题、不选片，直接建好一条从头到尾的候选。
    ai = False：整场录播不用 AI 挑，只转写、认说话人、算弹幕热度，片段人自己切。两种都不用大模型的 key。
    style：这一场用的风格（记进 meta.json，影响转写热词和选片）；None = 之前选过的或设置里的默认。
    previews：处理完顺便给每条候选截低清预览。"""
    t = time.time()
    if style is not None:
        styles.set_rec(rec, style)
    styles.bind_rec(rec)
    log(f"[{rec.id}] {rec.src.name}")
    from .follow import follow as run_follow
    from .follow import grown_after_idle

    more = grown_after_idle(rec.cfg, rec.work, rec.src) if rec.has("live.json") else 0.0
    if more:  # 跟直播等不到新数据当成录完了、录播姬后来又写了一段：接着跟后面那段就行，不用整份重转
        log(f"  跟直播上次等不到新数据当成录完了，录播后来又写了 {media.fmt_ts(more)}：从断点接着跟后面那段")
        return run_follow(rec.cfg, rec.src, idle_sec=5, log=log)
    redo = _after_follow(rec, log) or {}
    # 之前当剪好的片段导入过、或者没用 AI 挑，这次要 AI 选片：人切的都留着，AI 的候选加进来
    first_pick = ai and not clip and (rec.clip or rec.no_ai)
    if clip != rec.clip:
        meta = rec.meta
        save_json(rec.p("meta.json"), {**meta, "clip": True} if clip else {k: v for k, v in meta.items() if k != "clip"})
    log(f"  时长 {media.fmt_ts(rec.meta['duration'])}，{rec.meta['width']}x{rec.meta['height']}，"
        f"风格：{styles.label(styles.resolve(rec.cfg, log=log))}")

    log("① 转写")
    fresh_tx = force or redo.get("transcript", False)
    usage.note(fresh=fresh_tx or not rec.has("transcript.json"))  # 转写是不是这次做的（早就有了的不算进「每小时录播要处理多久」）
    usage.step("转写")
    bak = None
    if redo.get("transcript") and rec.has("transcript.json"):
        from . import retx

        # 跟直播转了一半的那份留着（审核页面「转写」里能换回），人在上面按编号标的说话人、拆并过的句子跟着收起来：
        # 整份重转的说话人编号是另一套（第一块都是 0:N），留着会标到别人头上
        bak = retx._save_version(rec, "处理录播重新转写前（跟直播没跑完）")
    try:
        asr.run_transcribe(rec, force=fresh_tx, log=log)
    except BaseException:
        if bak is not None:
            shutil.rmtree(bak, ignore_errors=True)  # 没转成：转写还是原来那份，留的这份多余
        raise
    if bak is not None:
        save_json(bak / "parked.json", store.park_edits(rec, load_json(rec.p("transcript.json")).get("segments") or []))
        retx._prune(rec)
    if rec.cfg["correct"]["enabled"]:
        log("①+ AI 修正转写（增强版原文，transcript_ai.json）")
        usage.step("AI 修正")
        try:
            correct.run_correct(rec, force=force, log=log)
        except Exception as e:  # noqa: BLE001 — 修正只是参考，失败了照样用原文往下走
            log(f"  AI 修正失败，用原文：{e}")
    log("② 弹幕")
    usage.step("弹幕")
    danmaku.run_parse(rec, force=force or redo.get("danmaku", False))
    if clip:
        c = store.add_whole(rec)
        log(f"③ 剪好的片段：不分话题、不选片，整段就是 {c['id']}（{media.fmt_ts(c['end'] - c['start'])}）")
        log(f"完成，用时 {time.time() - t:.0f}s。下一步：在审核页面改字幕、标说话人，写好标题和封面字就能出片")
        return store.load(rec)["candidates"]
    if not ai:
        start_by_hand(rec)
        log("③ 不用 AI 挑片段：在「话题时间轴」里边看边切，或者在审核页面「＋ 新建片段」")
        log(f"完成，用时 {time.time() - t:.0f}s")
        return store.load(rec)["candidates"]
    log("③ AI 定位切片" + ("（先分话题，topics.json）" if rec.cfg["topics"]["enabled"] else ""))
    usage.step("定位")
    select(rec, force=force or first_pick or redo.get("highlight", False), log=log)
    if rec.no_ai:
        save_json(rec.p("meta.json"), {k: v for k, v in rec.meta.items() if k != "no_ai"})
    doc = store.load(rec)
    if previews:
        log("④ 生成预览（落选的不生成，审核界面里打开时再点）")
        usage.step("预览")
        for c in doc["candidates"]:
            if not c.get("dropped"):
                render.render_preview(rec, c, force=force)
        store.save(rec, doc)
    else:
        log("④ 预览这里不截：审核页面直接播录播原片，要看预览视频时现截那一条（播放器下面「截全部预览」整场截；命令行 prepare --previews）")
    if redo:
        _mark_done(rec)
    log(f"完成，用时 {time.time() - t:.0f}s。下一步：asoul-cut review 打开审核界面")
    return doc["candidates"]


def start_by_hand(rec: Recording) -> None:
    """没用 AI 挑片段的一场：空的候选名单（场次列表里就有了），人切的已经在里面的不动；已经用 AI 挑过的什么都不改。"""
    with store.locked(rec):
        if rec.has("candidates.json") and not rec.no_ai and not all(c.get("source") == "manual" for c in store.load(rec)["candidates"]):
            return
        save_json(rec.p("meta.json"), {**rec.meta, "no_ai": True})
        store.save(rec, {**store.load(rec), "partial": False, "updated": time.strftime("%H:%M:%S")})


def select(rec: Recording, force: bool = False, log: Log = print) -> list[dict]:
    """选片（处理录播的第 ③ 步，重新转写后重新选片也用它）：AI 定位，再用规则补回应SC / 读弹幕候选、接上跨文件的、补类别。"""
    cands = highlight.run_highlight(rec, force=force)
    n = sum(not c.get("dropped") for c in cands)
    log(f"  得到 {n} 个候选（落选 {len(cands) - n} 个）")
    if sc.enabled(rec.cfg):  # 之前定稿的场次补上回应SC 候选（这次新定位的已经带了，不会重复加）
        try:
            sc.add_candidates(rec, log=log)
        except Exception as e:  # noqa: BLE001 — SC 联动是锦上添花，不挡预览
            log(f"  回应SC 候选没补上：{e}")
    if dmread.enabled(rec.cfg):  # 同上：之前定稿的场次补上读弹幕候选
        try:
            dmread.add_candidates(rec, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"  读弹幕候选没补上：{e}")
    highlight.merge_across(rec, log=log)  # 同一场直播被切成几个文件时，交界处同话题的候选接起来
    try:  # 规则补类别：回应SC、认出歌名的标歌舞·唱、弹幕刷跳舞的标歌舞·跳（认歌要联网，出错不挡预览）
        categories.fill(rec, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"  规则补类别没做成：{e}")
    return store.load(rec).get("candidates", [])


@usage.timed("finish", media=lambda rec, cid, *a, **k: _clip_sec(rec, cid))
@usage.scoped  # 用量记在这场录播的这条候选名下
def finish_clip(rec: Recording, cid: str, force: bool = False, log: Log = print, title_model: str | None = None,
                title_prompt: str | None = None, title_style: str | None = None, version: str | None = None,
                sc_on: bool | None = None) -> dict:
    """version：出哪一版成片（render.VERSIONS：sub 字幕版 / nosub 无字幕版 / danmaku 弹幕版 / danmaku_nosub 弹幕无字幕版）；
    sc_on = False 这次不贴 SC 卡片（审核页面出片那一行的「SC：不贴」）。version / sc_on 不给 = 按 render.finish_choice
    （这条单独选过的 > 设置页「出片默认」的全局）。每次出片新记一条出片记录、
    旧的成片不覆盖（render.render_output），清单指向这次出的这一条。
    第一次出这一版时（比如先投了无字幕版、改好字幕再出字幕版）封面已经有了就不重做（要重挑图，可能花 API 费用），同一版重出才按 force 重抽。
    字幕草稿不看 force：按它自己的缓存判断（审核过的字幕 / 范围 / 本场成员变了才重写），
    重新渲染不再强制重新送火山识别；要重写时 draft.ass 被人在 Aegisub 里改过的先另存一份（subdraft._save）。"""
    c = store.get(rec, cid)
    if version is None or sc_on is None:
        ch = render.finish_choice(rec.cfg, c)
        version = version or render.version_of(ch["subs"], ch["danmaku"])
        sc_on = ch["sc"] if sc_on is None else sc_on
    version = render.check_version(version)
    styles.bind_rec(rec)  # 字幕草稿重新识别时的热词跟这一场的风格走
    again = force and render.latest_output(rec, c, version) is not None
    usage.note(version=version)
    usage.step("标题")
    log(f"[{cid}] 标题")
    # 任务那一行显示现在在哪一步（runtime.progress；压片、量响度带百分比，见 render）
    # 剪好的片段、没用 AI 挑的一场、没填起标题用的 key：不自动起标题，标题、封面字人自己写（要 AI 的在页面上点「生成标题」）
    by_hand = not c.get("titles") and (rec.clip or rec.no_ai or not modules.llm_ready(rec.cfg, "title"))
    runtime.progress("标题（自己写的）" if by_hand else "起标题" if not c.get("titles") else "标题（沿用起好的）")
    # 0 = 整条都还没转写（直播中「切刚才的」切得早，第一块转写还没出来）：先不起标题、不出草稿，成片照出（急着发的出无字幕版）
    has_text = cut.transcribed_sec(rec, c) > 0
    if by_hand:
        log("  不自动起标题：" + (f"用你写的「{c['chosen_title']}」" if c.get("chosen_title") else
                                "标题、封面字在「② 标题与出片」里写，要 AI 给几条就点「生成标题」"))
    elif c.get("titles") or has_text:
        titles = title.generate(rec, c, force=False, log=log, model=title_model, prompt=title_prompt, style=title_style)
        c["titles"] = titles  # 下面挑封面字（cover.text_of）要看标题里的两种封面字
        store.update(rec, cid, lambda x: x.update(titles=titles))
    else:
        log(f"  {title.NO_TRANSCRIPT}。先出片")
    log(f"[{cid}] 渲染{render.label(version)}")
    usage.step("渲染")
    out = render.render_output(rec, c, force=force, log=log, version=version, sc_on=sc_on)
    usage.note(output=out["id"], params=out.get("params"))  # 任务性能里记这次是哪条出片记录、用的什么设置
    if rec.cfg["subtitle"].get("draft"):
        from . import subdraft

        if has_text or subdraft.source_for(rec.cfg, c) == "asr":  # 选了火山重新识别的不靠这边的转写
            log(f"[{cid}] 字幕草稿")
            usage.step("字幕草稿")
            runtime.progress("字幕草稿")
            draft(rec, c, log=log)
        else:
            log(f"[{cid}] 这条还没转写，先不出字幕草稿（转写跟上以后在「字幕草稿」那一行出）")
    log(f"[{cid}] 封面")
    usage.step("封面")
    runtime.progress("封面")  # 要重新抽画面时 cover.make_cover 里再细分（抽画面 / 看图模型挑 / 画封面）
    # 出片的时候审核页面也能改封面：这里现拿最新的（渲染那几十秒里人可能刚改过），和那边的修改排队（cover.locked），
    # 画完只写回封面和封面历史，不冲掉刚改的；画出来的记进封面历史，被刷新了能换回去
    with cover.locked(rec, cid):
        c = store.get(rec, cid)
        text = cover.text_of(rec, c)  # 人改过的封面字 > 这条封面样式默认的（大字：AI 写的；摞原话：照搬的原话）
        old = c.get("cover") or {}
        # 只是封面字变了：用原来的候选画面重画（不再抽帧、不再问看图模型）；重新渲染才重新抽，人挑过的画面不动。
        # 出片前在审核页面「只出封面」的（pre）沿用，出完就是正式的封面；那之后剪辑改了范围的重新抽
        moved = bool(old) and old.get("range") not in (None, cover.range_key(c))
        redo = again or not old or moved or (old.get("text") or "") != text  # 封面字删光了（""）也要重画：去掉原来的字
        cover.changing(rec, c, "重新出片" if again else "出片",
                       lambda: cover.make_cover(rec, c, text=text, force=redo, resample=again))
        c["cover"] = {k: v for k, v in (c.get("cover") or {}).items() if k != "pre"}
        keep = {"cover": c.get("cover"), **({"cover_hist": c["cover_hist"]} if "cover_hist" in c else {})}
        store.update(rec, cid, lambda x: x.update(keep))
    runtime.progress("写清单")
    manifest = write_manifest(rec, store.get(rec, cid), log=log, version=version, output=out["id"])
    log(f"[{cid}] 完成 → {out['path']}（出片记录 #{out.get('n')}）")
    return manifest


def delete_output(rec: Recording, cid: str, oid: str, log: Log = print) -> dict:
    """删一条出片记录和它的文件（render.delete_output）。清单正指着它的话，改指剩下最近的那条。"""
    o = render.delete_output(rec, cid, oid)
    mf = rec.p("clips", cid, MANIFEST)
    if mf.exists():
        from .session import load_json

        m = load_json(mf)
        if m.get("output") == oid or Path(m.get("video") or "").name == Path(o["file"]).name:
            c = store.get(rec, cid)
            if render.latest_output(rec, c):
                write_manifest(rec, c, log=log)
    return o


def draft(rec: Recording, c: dict, force: bool = False, log: Log = print):
    """给人在 Aegisub 里改的字幕草稿（重新送火山识别时要火山的密钥）；出错只提示，不挡出片。"""
    from . import subdraft
    from .config import load_secrets

    if subdraft.source_for(rec.cfg, c) == "asr" and not (load_secrets(cfg=rec.cfg).get("volcengine") or {}).get("api_key"):
        log("  没有火山引擎的密钥，跳过字幕草稿（这条选了重新识别；审核页面「字幕草稿」那一行能改回审核过的字幕）")
        return None
    try:
        return subdraft.clip_draft(rec, c, force=force, log=log)
    except Exception as e:  # noqa: BLE001 — 草稿是辅助产物，出什么错都不能挡住出片
        log(f"  字幕草稿失败：{e}")
        return None


def clip_desc(rec: Recording, c: dict, chosen: str) -> str:
    """没有就用选中那条标题对应的那份（带标题出处，title.compose_desc）；
    只换了开头【成员】的也算那一条（出处没变）；标题被人改过、对不上任何一条时，出处那行留【待确认】，不填好不让投。
    设置里关了「简介里写标题出处」（title.source_on）时去掉出处那行（老标题、人改过的简介里带着的也去掉）。"""
    desc = _clip_desc(rec, c, chosen)
    return desc if title.source_on(rec.cfg) else title.strip_source(desc)


def _clip_desc(rec: Recording, c: dict, chosen: str) -> str:
    titles = c.get("titles") or {}
    if c.get("desc"):
        return c["desc"]
    if not titles:  # 还没起标题（直播中切的、整条还没转写）：直播来源、成员主页这些不靠转写，照设置拼（title.desc_parts）
        return title.manual_desc(rec, "", c.get("start"))
    if "items" not in titles:  # 老版本生成的标题没有出处
        return titles.get("description", "")
    item = next((it for it in titles["items"] if it["title"] == chosen), None) \
        or next((it for it in titles["items"] if title.drop_prefix(it["title"]) == title.drop_prefix(chosen)), None)
    if item:
        return item["desc"]
    # 人起的标题：用起标题时拼好的那份（和页面上简介框里的一样；简介自动写的设置改了只影响之后起的标题）
    return titles["desc_manual"] if "desc_manual" in titles else title.manual_desc(rec, titles.get("description", ""), c.get("start"))


def clip_text(rec: Recording, c: dict) -> dict:
    """所以只改字不用重新出片。这条确认过不写标题出处（skip_source）时，去掉简介里带【待确认】的那行。"""
    titles = c.get("titles") or {}
    # 不再拿候选的内部描述（c["title"]，给剪辑看的）兜底：AI 标题全含违禁词时这里是空的，要人起
    chosen = title.chosen_title(rec.cfg, c)  # 没选过的用默认那种写法的第一条（[title] default_form）
    desc = clip_desc(rec, c, chosen)
    return {"title": chosen, "desc": title.drop_pending(desc) if c.get("skip_source") else desc}


def sync_manifest_text(rec: Recording, c: dict) -> None:
    """审核页面改了标题 / 简介 / 标签：出过片的同步改 info.json。"""
    from .session import load_json

    mf = rec.p("clips", c["id"], MANIFEST)
    if mf.exists():
        m = load_json(mf)
        m.update(clip_text(rec, c), tags=title.tags_of(c))
        save_json(mf, m)


def write_manifest(rec: Recording, c: dict, log: Log = print, version: str | None = None, output: str | None = None) -> dict:
    """这条片段的清单 info.json：成片、封面、字幕在哪，标题、简介、标签是什么。改了标题 / 简介 / 标签会跟着改。
    指向哪条出片记录：output 指定的 > version 这一版最近的那条 > 最近出的那条（都没出过按字幕版的文件名写）。"""
    o = render.find_output(rec, c, output) if output else None
    o = o or render.latest_output(rec, c, render.check_version(version) if version else None)
    if o is None and not version:
        o = render.latest_output(rec, c)
    version = o["version"] if o else render.check_version(version)
    video = render.output_path(rec, o) if o else render.version_file(rec, c["id"], version)
    srt = video.with_suffix(".srt")
    manifest = {
        "video": str(video),
        "version": version,  # 成片版本（字幕版 / 无字幕版 / 弹幕版）
        "output": o["id"] if o else None,  # 哪条出片记录（同一版可能出过几次）
        "cover": str(rec.p("clips", c["id"], "cover.jpg")),
        # 这条出片的 srt（压字幕的版本才有），没有就用字幕版那份
        "subtitle": str(srt if srt.exists() else rec.p("clips", c["id"], "clip.srt")),
        **clip_text(rec, c),  # title / desc
        "tags": title.tags_of(c),
        "source_range": [c["start"], c["end"]],
        "parts": cut.parts_of(c),  # 多段拼接时的各段（跨文件的带 rid）
    }
    save_json(rec.p("clips", c["id"], MANIFEST), manifest)
    return manifest
