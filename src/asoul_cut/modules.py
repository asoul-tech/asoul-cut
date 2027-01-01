"""模块一览（asoul-cut modules）：流水线按「搭积木」组织，哪些开着、哪些没开、开了却缺什么。

必需的只有 ffmpeg、云端转写（火山）和云端大模型（默认阿里百炼）的 key。其余都是可选模块：
config.toml / secrets.toml 里配了才用，不配就不用，也不会因为没装它的依赖而报错——
本地模型（本地转写、声纹、VAD、Ollama）、显卡编码（N 卡 / A 卡 / Intel，默认自动挑）都在这里。
"""

from __future__ import annotations

import shutil

from .config import resolve_path, secret_section

ON, OFF, MISSING = "开", "关", "缺"


def _row(group: str, name: str, state: str, note: str) -> dict:
    return {"group": group, "name": name, "state": state, "note": note}


def _encoder_row(cfg: dict) -> dict:
    """显卡编码（encoder.py）：只看记下的检测结果，不去试显卡。开 = 出片会用显卡；缺 = 选了显卡却试过不能用（出片时会改用 CPU）。"""
    from . import encoder

    try:
        st = encoder.status(cfg)
    except Exception as e:  # noqa: BLE001 — 读不到显卡信息也别挡模块列表
        return _row("可选", "显卡编码", OFF, f"render.video_codec = {encoder.configured(cfg)}（{type(e).__name__}: {e}）")
    want, eff = st["value"], st["effective"]
    gpus = "、".join(a["name"] + ("（核显）" if a.get("igpu") else "") for a in st["adapters"] if a["vendor"]) or "没检测到能编码的显卡"
    item = {x["value"]: x for x in st["items"]}
    if want == encoder.AUTO:
        if eff is None:
            return _row("可选", "显卡编码", OFF, f"自动：第一次出片时试一下用哪个（这台电脑：{gpus}）；设置页第 6 步能改")
        if encoder.is_hw(eff):
            return _row("可选", "显卡编码", ON, f"自动 → {encoder.enc_text(eff)}（{gpus}）")
        if not st["candidates"] and st.get("present"):
            return _row("可选", "显卡编码", OFF, f"自动：只有核显（{gpus}），用 CPU（核显一般比 CPU 慢）；要用核显在设置页第 6 步手动选")
        why = next((x["test"].get("tip") or x["test"].get("error") for c in st["candidates"]
                    if (x := item.get(c) or {}).get("test") and not x["test"].get("ok")), "")
        return _row("可选", "显卡编码", OFF, f"自动：没有能用的显卡编码，用 CPU（这台电脑：{gpus}）" + (f"；{why}" if why else ""))
    if not encoder.is_hw(want):
        hint = (f"；检测到 {'、'.join(encoder.label(c) for c in st['candidates'])}，设置页第 6 步选「自动」改用显卡编码（出片时 CPU 不会占满）"
                if st["candidates"] else "")
        return _row("可选", "显卡编码", OFF, f"render.video_codec = {want}（{encoder.enc_text(want)}）{hint}")
    t = (item.get(want) or {}).get("test")
    if t and not t.get("ok"):
        return _row("可选", "显卡编码", MISSING, f"选了{encoder.enc_text(want)}，但试过不能用（{t.get('tip') or t.get('error')}），出片时会改用 CPU")
    if want in encoder.HW and want not in st.get("present", []) and not (t and t.get("ok")):
        return _row("可选", "显卡编码", MISSING, f"选了{encoder.enc_text(want)}，但这台电脑没检测到 {(item.get(want) or {}).get('vendor', '')} 显卡，"
                                               "出片时多半会改用 CPU；设置页第 6 步换成「自动」")
    return _row("可选", "显卡编码", ON, f"render.video_codec = {want}（{encoder.enc_text(want)}）")


def _proof_row(cfg: dict) -> dict:
    """AI 校对一段：没有默认模型，用户在设置页选过才能用（proof.model_of）。"""
    from . import proof

    try:
        name = proof.model_of(cfg)
    except proof.NoModel as e:
        return _row("可选", "AI 校对", OFF, str(e))
    return _row("可选", "AI 校对", ON, f"用 {name}，审核页面转写上面「AI 校对…」点了才跑")


def _llm_rows(cfg: dict) -> list[dict]:
    """各环节用的大模型：云端的看 key 有没有，本地的看 Ollama 装没装。"""
    from .llm import LLMError, model_spec

    tasks = {"highlight": "定位", "title": "标题"}
    if cfg["cover"]["use_vlm"]:
        tasks["cover"] = "封面"
    if cfg["title"].get("check"):
        tasks["check"] = "歪曲检查"
    if cfg["topics"]["enabled"]:
        tasks["topics"] = "话题"
    if cfg["correct"]["enabled"]:
        tasks["correct"] = "AI修正"
    cloud: dict[str, list[str]] = {}
    local: list[str] = []
    bad: list[str] = []
    for t, n in tasks.items():
        try:
            spec = model_spec(cfg, cfg["llm"][t])
        except LLMError as e:
            bad.append(f"{n}：{e}")
            continue
        if spec["backend"] == "ollama":
            local.append(n)
        else:
            cloud.setdefault(spec["secret"], []).append(f"{n} {cfg['llm'][t]}")
    rows = []
    for secret, uses in cloud.items():
        src = secret_section(cfg, secret)[1]
        rows.append(_row("可选", f"云端大模型（{secret}）", ON if src else OFF, "、".join(uses) + (
            "" if src else "：没填 key，这几样用不了；片段自己切、标题自己写照样能出片")))
    for b in bad:
        rows.append(_row("必需", "云端大模型", MISSING, b))
    if local:
        has = shutil.which("ollama") is not None
        rows.append(_row("可选", "本地大模型（Ollama）", ON if has else MISSING,
                         "、".join(local) + " 用本地模型" + ("" if has else "，但没装 Ollama（https://ollama.com）")))
    else:
        rows.append(_row("可选", "本地大模型（Ollama）", OFF, '[llm] 里某个环节填 "local"；要 N 卡和 Ollama'))
    return rows


def status(cfg: dict) -> list[dict]:
    from . import media, voiceprint as vp
    from .asr import LOCAL, local_ready

    rows = []
    try:
        rows.append(_row("必需", "ffmpeg", ON, media.ffmpeg(cfg)))
    except FileNotFoundError as e:
        rows.append(_row("必需", "ffmpeg", MISSING, str(e)))

    asr = cfg["asr"]
    volc_src = secret_section(cfg, "volcengine")[1]
    if asr["backend"] == "volcengine":
        rows.append(_row("必需", "云端转写（火山）", ON if volc_src else MISSING,
                         "key 填好了" if volc_src else "secrets.toml 的 [volcengine] api_key 没填"))
    llm = _llm_rows(cfg)
    rows += [r for r in llm if r["group"] == "必需" or r["name"].startswith("云端大模型")]

    if asr["backend"] in LOCAL:
        ok = local_ready(asr["backend"])
        rows.append(_row("可选", "本地转写", ON if ok else MISSING,
                         f"asr.backend = {asr['backend']}" + ("" if ok else '，但没装：pip install -e ".[asr]"（要 N 卡）')))
    else:
        fb = asr["volcengine"].get("fallback")
        if fb:
            ok = local_ready(fb)
            rows.append(_row("可选", "本地转写（火山失败时兜底）", ON if ok else MISSING,
                             f"asr.volcengine.fallback = {fb}" + ("" if ok else '，但没装：pip install -e ".[asr]"')))
        else:
            rows.append(_row("可选", "本地转写", OFF, '[asr] backend = "qwen3"，或 [asr.volcengine] fallback = "qwen3" 只兜底；'
                                                    '要 N 卡和 pip install -e ".[asr]"'))

    if not vp.active(cfg):
        rows.append(_row("可选", "声纹认成员", OFF, f"要 {vp.MODEL} 和声纹库（asoul-cut voiceprint enroll 注册），[voiceprint] enabled = false 可以关掉"))
    else:
        miss = []
        if not vp.deps_ready():
            miss.append("没装 onnxruntime（pip install -e .）")
        bank = vp.load_bank(cfg)
        if not bank:
            miss.append(f"声纹库是空的（{vp.bank_path(cfg)}）")
        if not vp.model_path().exists():
            miss.append(f"没有声纹模型（{vp.MODEL}）")
        rows.append(_row("可选", "声纹认成员", MISSING if miss else ON, "；".join(miss) if miss else "、".join(bank)))

    from .asr import vad as vadmod

    vv = cfg["vad"]["enabled"]
    bk = vadmod.backend()
    if vv is False or str(vv).lower() in ("false", "0", "off", ""):
        rows.append(_row("可选", "VAD（补漏段、草稿起点）", OFF, '[vad] enabled = "auto"'))
    elif bk:
        rows.append(_row("可选", "VAD（补漏段、草稿起点）", ON,
                         f"{'ONNX' if bk == 'onnx' else 'torch'}；补漏段" + ("开" if asr["volcengine"].get("fill_gaps", True) else "关")))
    else:
        rows.append(_row("可选", "VAD（补漏段、草稿起点）", OFF if vv == "auto" else MISSING,
                         '没装：pip install -e ".[voice]"'))

    rows += [r for r in llm if r["group"] == "可选"]
    rows.append(_proof_row(cfg))
    rows.append(_encoder_row(cfg))

    sub = cfg["subtitle"]
    from .subdraft import source_of

    if not sub["draft"]:
        rows.append(_row("可选", "字幕草稿", OFF, "subtitle.draft = true"))
    elif source_of(cfg) == "review":
        rows.append(_row("可选", "字幕草稿", ON, "用审核过的字幕（和成片里的一样，不送火山）"))
    else:
        rows.append(_row("可选", "字幕草稿", ON if volc_src else MISSING,
                         "每条片段多送一次火山识别" if volc_src else "要火山的 key，没有就跳过"))
    rows.append(_row("可选", "话题时间线", ON if cfg["topics"]["enabled"] else OFF, "topics.enabled"))
    rows.append(_row("可选", "AI 修正转写", ON if cfg["correct"]["enabled"] else OFF, "correct.enabled"))
    rows.append(_row("可选", "唱歌段认歌", ON if sub["lyrics"] else OFF, "歌词库 [subtitle] lyrics_dir 里的 .lrc（字幕换成歌词、认出歌名的候选标「歌舞·唱」）"))

    from . import webauth

    rv = cfg["review"]
    if webauth.is_network(rv["host"]):
        rows.append(_row("可选", "网络访问", ON if webauth.has_password(cfg) else MISSING,
                         f"审核页面听 {rv['host']}；{webauth.hint(cfg, rv['host'], rv['port'])}"))
    else:
        rows.append(_row("可选", "网络访问", OFF, '[web] listen = "0.0.0.0" + asoul-cut web password：别的电脑 / 手机输访问密码打开'))

    return rows


NO_SECRETS = "还没有 secrets.toml：在项目根目录 copy secrets.example.toml secrets.toml，再填上火山和阿里的 api_key"

# 各命令开工前要用到什么：asr = 转写，其余是大模型环节（没开的环节不算）
NEEDS = {
    "prepare": ("asr", "highlight", "topics", "correct"), "follow": ("asr", "highlight", "topics", "correct"),
    "transcribe": ("asr",), "highlight": ("highlight", "topics", "correct"), "topics": ("topics",),
    "correct": ("correct",), "title": ("title",), "finish": ("title",),
    # 剪好的片段（prepare --clip）、不用 AI 挑（prepare --no-ai）：处理只要转写的 key，出片不起标题、不要模型
    "no_ai": ("asr", "correct"), "no_ai_finish": (),
}
TASK_NAMES = {"highlight": "AI 定位", "topics": "话题时间线", "correct": "AI 修正", "title": "起标题"}


def llm_ready(cfg: dict, task: str) -> bool:
    """这个环节的大模型能不能用：填了 key，或者用本地模型。没填的不算出错：不用 AI，片段自己切、标题自己写。
    模型名写错了也算能用：照旧报错，别悄悄当成不用 AI。"""
    from .llm import LLMError, model_spec

    try:
        spec = model_spec(cfg, cfg["llm"][task])
    except LLMError:
        return True
    return spec["backend"] == "ollama" or bool(secret_section(cfg, spec["secret"])[1])


def missing(cfg: dict, cmd: str) -> list[str]:
    """这个命令开工前缺的东西（一次列全，免得转写的钱花了才发现定位用的 key 没填）；不在 NEEDS 里的命令不查。"""
    from . import media
    from .asr import LOCAL, local_ready
    from .llm import LLMError, model_spec

    if cmd not in NEEDS:
        return []
    out = []
    try:
        media.ffmpeg(cfg)
    except FileNotFoundError as e:
        out.append(str(e))
    if not resolve_path("secrets.toml").exists():
        out.append(NO_SECRETS)
    for t in NEEDS[cmd]:
        if t == "asr":
            b = cfg["asr"]["backend"]
            if b == "volcengine" and not secret_section(cfg, "volcengine")[1]:
                out.append("转写要火山引擎的 key：secrets.toml 的 [volcengine] api_key")
            elif b in LOCAL and not local_ready(b):
                out.append(f'asr.backend = {b} 是本地模型：要 N 卡和 pip install -e ".[asr]"；没有就删掉这一项用火山')
            continue
        if (t == "topics" and not cfg["topics"]["enabled"]) or (t == "correct" and not cfg["correct"]["enabled"]):
            continue
        name = cfg["llm"][t]
        try:
            spec = model_spec(cfg, name)
        except LLMError as e:
            out.append(f"{TASK_NAMES[t]}：{e}")
            continue
        if spec["backend"] != "ollama" and not secret_section(cfg, spec["secret"])[1]:
            out.append(f"{TASK_NAMES[t]}用的模型 {name} 要 secrets.toml 的 [{spec['secret']}] api_key")
    return list(dict.fromkeys(out))


def show(cfg: dict) -> None:
    rows = status(cfg)
    if not resolve_path("secrets.toml").exists():
        print(NO_SECRETS, end="\n\n")
    for group, title in (("必需", "必需"), ("可选", "可选模块（配了才用，不配不用）")):
        print(title)
        for r in rows:
            if r["group"] == group:
                print(f"  [{r['state']}] {r['name']}：{r['note']}")
    bad = [r for r in rows if r["state"] == MISSING]
    if bad:
        print(f"\n有 {len(bad)} 项「缺」：必需的缺了跑不起来；可选的开着却缺东西会跳过并提示")
