"""命令行入口：asoul-cut <命令> ..."""

from __future__ import annotations

import argparse
import time
import sys

from .config import load_config


def _rec(cfg, src):
    """按路径打开；文件名是录播姬格式、但只当剪好的片段导入过（prepare --clip）的，用片段那个工作目录。"""
    from .session import Recording, clip_dir_for, work_dir_for
    clip = not (work_dir_for(cfg, src) / "meta.json").exists() and (clip_dir_for(cfg, src) / "meta.json").exists()
    return Recording.open(cfg, src, clip=clip)


def _by_hand(cfg, src) -> bool:
    """这个文件是不是当剪好的片段导入的、或者没用 AI 挑（出片不自动起标题，不要大模型的 key）。只看，不建工作目录。"""
    from .session import clip_dir_for, load_json, work_dir_for
    for d in (work_dir_for(cfg, src), clip_dir_for(cfg, src)):
        if (d / "meta.json").exists():
            m = load_json(d / "meta.json")
            return bool(m.get("clip") or m.get("no_ai"))
    return False


FIN_DEFAULT = "。不写 = 这条在审核页面单独选的，没选过就按设置页「出片默认」（[render.finish]，默认压字幕、不加弹幕）"


def _sc_args(sp) -> None:
    """--sc / --no-sc：这次贴不贴 SC 卡片；都不写 = 这条单独选的，没选过按设置页「出片默认」（默认不贴）。"""
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--sc", dest="sc", action="store_const", const=True, default=None,
                   help="这次贴 SC 卡片（贴哪几张在审核页面「成片里的 SC」里勾）")
    g.add_argument("--no-sc", dest="sc", action="store_const", const=False, help="这次不贴 SC 卡片")


def main(argv: list[str] | None = None) -> None:
    # Windows 控制台默认 GBK，统一 UTF-8 输出
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    from .llm import LLMError

    try:
        _main(argv)
    except LLMError as e:  # key 不对、连不上之类：说清楚就行，不打一屏 traceback
        print(f"大模型调用失败：{e}", file=sys.stderr)
        sys.exit(1)


def _main(argv: list[str] | None = None) -> None:
    from .render import VERSIONS  # 成片版本（--version 的可选值）

    p = argparse.ArgumentParser(prog="asoul-cut", description="A-SOUL 直播切片半自动流水线")
    p.add_argument("--config", help="配置文件，默认项目根目录 config.toml")
    p.add_argument("--llm", help="临时换模型：deepseek（定位和标题都用它）或 title=glm,highlight=deepseek；"
                                  "可选的见 asoul-cut models")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="命令")

    def add(name: str, help: str):
        # description 和 help 一样：asoul-cut <命令> --help 时也说清楚这个命令是干嘛的
        return sub.add_parser(name, help=help, description=help)

    def rec_cmd(name: str, help: str, ids: str = "", force: str = "忽略已有产物重新跑"):
        sp = add(name, help)
        sp.add_argument("src", help="录播 FLV 路径（同名 .xml 弹幕文件放在旁边）")
        if force:
            sp.add_argument("--force", action="store_true", help=force)
        if ids:
            sp.add_argument("--ids", help=ids)
        return sp

    approved = "候选 id，逗号分隔，如 c01,c03；不写 = 所有已通过的"

    sp = rec_cmd("prepare", "全自动部分：转写 → 弹幕 → AI 定位（预览默认不截，审核页面要看时再截）")
    sp.add_argument("--clip", action="store_true",
                    help="这是已经剪好的片段（.mp4 等也行）：只出字幕和说话人，不分话题、不选片，整段建成一条候选；出片时不自动起标题")
    sp.add_argument("--no-ai", action="store_true",
                    help="整场录播不用 AI 挑片段：只转写、认说话人、算弹幕热度，片段自己切；不要大模型的 key")
    sp.add_argument("--previews", action="store_true",
                    help="处理完顺便给每条候选截低清预览（原来的做法；默认不截：审核页面直接播录播原片，要看预览时现截那一条）")
    sp.add_argument("--style", help="这一场用的风格（影响转写热词和选片，记下来以后起标题也默认用它）；不写 = 之前选过的或设置里的默认；"
                                    "可选的见 asoul-cut styles")
    rec_cmd("transcribe", "只跑转写")
    sp = rec_cmd("retranscribe", "重新转写整个文件、替换现在的（旧的留一份，--undo 换回；要花火山的钱）", force="")
    sp.add_argument("--reselect", action="store_true", help="转完重新选片（候选都没人审核过、动过时才重选）")
    sp.add_argument("--undo", action="store_true", help="换回上一份留着的转写（现在这份也留一份，能再换回来）")
    sp.add_argument("--list", action="store_true", help="列出现在这份和留着的旧转写")
    sp.add_argument("--part", action="store_true", help="跟直播中只重转已经转完的部分，转好交给跟直播那边换上")
    rec_cmd("danmaku", "只解析弹幕并打印热度峰值")
    rec_cmd("highlight", "只跑 AI 定位（需要已有转写）")
    rec_cmd("correct", "AI 修正转写：改错字、补漏字，保留口语（transcript_ai.json，不动原文；不用打开 correct.enabled 也能单独跑）")
    rec_cmd("topics", "话题时间线：按时间分话题、写摘要、找回扣（topics.json / topics.txt）")
    sp = rec_cmd("sc", "SC 联动：在转写里找主播念 SC 的地方（规则比对，不调模型），列出对上的；"
                       "--add 给已经定稿的场次补上「回应SC」候选", force="")
    sp.add_argument("--add", action="store_true", help="把对上的 SC 加成回应SC 候选（已经有的不重复加，审核过的不动；"
                                                       "没审过、没动过起止的老候选按一条一条 SC 重切）")
    sp = rec_cmd("long", "长片段：给已经定稿的场次补问长片段（每个选片窗口问一次模型，给往前 20 分钟的转写和已经推荐过的切片，"
                         "只要 2～15 分钟的完整长段；要花模型的钱，两小时直播约 20 次请求）", force="")
    sp.add_argument("--dry-run", action="store_true", help="只问、列出来，不加进候选")
    sp = rec_cmd("dmread", "读弹幕：在转写里找主播念出普通弹幕的地方（规则比对，不调模型），分成读弹幕 / 复读 / 刷梗 / 跟唱，列出念了的；"
                           "--add 给已经定稿的场次补上「互动·读弹幕」候选（不用打开 dmread.enabled）", force="")
    sp.add_argument("--add", action="store_true", help="把念了的加成读弹幕候选（已经有的不重复加，审核过的不动；每小时超过 dmread.per_hour 个的标落选）")
    sp = add("dmsync", "弹幕和画面对不上：录播中途悄悄缺了一段（服务器扔掉了画面、时间戳却接着编，.txt 里没记）时，量出每一段缺了多少，"
                       "存下来以后弹幕版、热度、搜弹幕都按它对齐。联动场 --ref 给同一场别的直播间的录播（拿两边转写里一样的话对，准）；"
                       "单播不给 --ref，按弹幕复读台词的延迟找（复读多才准）。先列出来，--save 才存")
    sp.add_argument("src", help="录播 FLV 路径，或者工作目录名（房间号-日期-时间）")
    sp.add_argument("--ref", action="append", help="同一场联动别的直播间的录播（路径或工作目录名，要有转写），可以给几个")
    sp.add_argument("--save", action="store_true", help="存进工作目录的 dm_steps.json（换算弹幕时只用它）")
    sp.add_argument("--clear", action="store_true", help="删掉存的 dm_steps.json（回到按 .txt 断点算）")
    sp = rec_cmd("categories", "候选的类别：用规则补（不调模型）——补上回应SC 候选、认出歌名的标「歌舞·唱」、几乎没说话又刷跳舞的标「歌舞·跳」，"
                               "老名字（唱歌、情感、整活、名场面、杂谈）换成新的；列出每条的类别和从哪来的（模型 / 规则 / 人工）", force="")
    sp.add_argument("--no-songs", action="store_true", help="不认歌（认歌用歌词库 [subtitle] lyrics_dir 里的 .lrc）")
    rec_cmd("preview", "给候选生成低清预览")
    rec_cmd("list", "列出候选片段（编号、起止、分数、审核状态）", force="")
    rec_cmd("outputs", "列出候选的出片记录（每出一次片一条，旧的不覆盖）",
            ids="候选 id，逗号分隔；不写 = 所有已通过的", force="")
    sp = rec_cmd("title", "给已通过的候选生成标题候选（审核页面里也能点）", ids=approved)
    sp.add_argument("--style", help="这次起标题临时换风格（只影响标题语气和发挥尺度）；不写 = 这一场的风格")
    versions = ("成片版本：sub 字幕版（clip.mp4，默认）/ nosub 无字幕版（clip_nosub.mp4，不压字幕）/ "
                "danmaku 弹幕版（clip_danmaku.mp4，字幕 + 这段的弹幕）/ danmaku_nosub 弹幕无字幕版（clip_danmaku_nosub.mp4，"
                "只有弹幕、不压字幕）；SC 卡片每一版都能贴（--sc / --no-sc）；每出一次片新记一条出片记录，"
                "同一版再出是 clip_<n>.mp4 这样的新文件，旧的不覆盖")
    sp = rec_cmd("render", "渲染成片：精确剪切 + 字幕压制（审核页面里也能点）", ids=approved)
    sp.add_argument("--version", choices=list(VERSIONS), help=versions + FIN_DEFAULT)
    _sc_args(sp)
    rec_cmd("cover", "生成封面", ids=approved)
    sp = rec_cmd("finish", "出片：标题 → 渲染 → 封面 → 清单 info.json（审核页面的「渲染成片 + 封面」就是它）", ids=approved)
    sp.add_argument("--style", help="还没有标题时，起标题临时换风格；不写 = 这一场的风格")
    sp.add_argument("--version", choices=list(VERSIONS), help=versions + FIN_DEFAULT)
    _sc_args(sp)
    sp = rec_cmd("draft", "给候选出字幕草稿 clips/<id>/draft.ass（和 clip.mp4 时间对得上），给人在 Aegisub 里精修；"
                          "默认按 [subtitle] draft_source：审核过的字幕 / 重新送火山识别", ids=approved,
                 force="重新送火山识别时不用缓存的识别结果，再送一次")
    sp.add_argument("--source", choices=["review", "asr"],
                    help="这次从哪来：review 审核过的字幕（和成片里的一样，不送火山）/ asr 重新送火山识别；不写 = 设置里的")
    rec_cmd("approve", "命令行里直接通过候选（不开审核页面时用）", ids="要通过的候选 id，逗号分隔（必填）", force="")
    sp = rec_cmd("lineup", "标本场成员（审核页面顶栏「本场成员」也能标）：声纹自动认人只在这几位里挑，同一场的几个录播文件一起改",
                 force="")
    sp.add_argument("members", nargs="?", help="成员，逗号分隔，如 嘉然 或 嘉然,贝拉；「不限」= 去掉；不写 = 看现在标的")
    sp = rec_cmd("retitle", "直播中途没断流改了标题 / 分区：列出记下的；--at 时:分:秒 --title … 手动补一条（录播里的时间），"
                            "之后的片段起标题、简介按新标题（还算同一场）", force="")
    sp.add_argument("--at", help="录播文件里从第几秒起是新标题，如 2:43:00 或 9780")
    sp.add_argument("--title", help="新标题")
    sp.add_argument("--area", default="", help="新分区（子分区，如 鸣潮），不写 = 不改")
    sp.add_argument("--remove", type=int, help="去掉第几条（按列出来的编号）")
    add("models", "列出可选的模型、key 从哪来、各环节现在用哪个")
    add("modules", "各模块开没开、开了缺什么（本地模型等都是配了才用的可选模块）；装好后先跑一次")
    add("lore", "成员常识：现在给模型带了哪几条（assets/lore.txt），多少字")
    sp = add("prompts", "各环节的提示词：现在用哪份；show <环节> [名字] 打印全文")
    sp.add_argument("action", nargs="?", choices=["list", "show"], default="list")
    sp.add_argument("stage", nargs="?", help="环节：highlight / title / check / correct / topics")
    sp.add_argument("name", nargs="?", help="show：data/prompts/<环节>/ 下的名字或 .txt 路径；不填 = 现在用的；内置 = 内置的")
    sp = add("styles", "风格（选片偏好 + 标题语气 + 发挥尺度 + 热词）：有哪些、现在默认哪个；show <名字> 打印模型实际看到的完整提示词；"
                       "审核页面左边「风格」里也能看、改")
    sp.add_argument("action", nargs="?", choices=["list", "show"], default="list")
    sp.add_argument("name", nargs="?", help="风格名字；show 不写 = 默认的")
    sp = add("follow", "实时模式：跟随正在录制的 FLV，边录边转写、定位；中断后再跑会从断点继续（接入录播姬后由接收端自动启动）")
    sp.add_argument("src")
    sp.add_argument("--idle", type=float, default=60, help="多少秒没有新数据视为录制结束")
    sp.add_argument("--force", action="store_true", help="不续跑，从头重来")
    sp = add("review", "审核页面：挑片段、调切点、改字幕、标说话人、出片（浏览器打开它打印的地址）")
    sp.add_argument("--host", help="默认 config 的 review.host（127.0.0.1，只有本机能打开）")
    sp.add_argument("--port", type=int, help="默认 config 的 review.port（8765）")
    sp = add("hook", "录播姬 Webhook 接收端：开始录制自动跟随，写完文件自动收尾；浏览器打开它的地址看状态")
    sp.add_argument("--host", help="默认 config 的 hook.host（127.0.0.1）")
    sp.add_argument("--port", type=int, help="默认 config 的 hook.port（8766）")
    sp = add("watch", "看直播服务：在切片工具里看正在录的直播、选最近录的文件往回看（追着读录播目录里正在写的文件）；"
                      "单独一个命令行窗口，关掉它 = 停止；审核页面左边导航「看直播」点「启动」也是开这个窗口")
    sp.add_argument("--host", help="默认 config 的 watch.host（127.0.0.1）")
    sp.add_argument("--port", type=int, help="默认 config 的 watch.port（8772）")
    sp.add_argument("--no-browser", action="store_true", help="起来以后不自动打开看直播页面（审核页面拉起时用）")
    sp = add("voiceprint", "可选的声纹模块：从人工精听字幕注册成员声纹（enroll），查看已注册的（list）")
    sp.add_argument("action", choices=["enroll-clip", "enroll", "list"],
                    help="enroll-clip <录播> 用审核页面里人工标过说话人的句子注册（--ids 只用这几条片段的）/ enroll <字幕.ass> <录播> 用打好轴的字幕注册 / list 看注册过谁")
    sp.add_argument("ass", nargs="?", help="精听字幕 .ass（样式名是成员名）")
    sp.add_argument("src", nargs="?", help="对应的录播 FLV（或已有工作目录的录播）")
    sp.add_argument("--offset", type=float, default=0.0, help="字幕时间 + offset = 录播里的秒数（字幕按片段打轴时填片段起点）")
    sp.add_argument("--members", help="enroll：只注册这些成员，逗号分隔")
    sp.add_argument("--ids", help="enroll-clip：只用这几条片段里标过的句子，如 c01,c03；不写 = 整场标过的")
    sp = add("eval", "选片评测：AI 挑的片段和审核结果比——漏了多少（召回）、挑错多少（精确）、边界差几秒；"
                     "标完的场次（审核页面顶栏「这场标完了」）才算漏切，没标完的只数审过的里通过了多少。不调模型")
    sp.add_argument("srcs", nargs="*", help="录播 FLV 路径或工作目录名；不写 = 有候选的全部场次")
    sp.add_argument("--iou", type=float, default=0.3, help="AI 的片段和好片段重合多少（交集 / 并集）才算配上，默认 0.3")
    sp.add_argument("--pred", help="拿另一份 candidates.json（改了提示词 / 模型后在副本上重跑的选片）当 AI 的答案，和这一场的审核结果比")
    sp.add_argument("--holdout", help="留出的场次（工作目录名，逗号分隔）：单独算一份，调提示词时别看它们")
    sp.add_argument("--json", action="store_true", help="输出 JSON")
    sp = add("storage", "存储空间：工作目录每场直播占了多少；clean 清掉能重新生成的预览 / 成片 / 转写音频（审核结果、标题、字幕都不动；"
                        "审核页面左边「存储空间」也能清，那边还会避开正在出片的场次）；delete 删除整场（连审核结果一起挪进回收站），"
                        "trash 看回收站、restore 恢复、purge 彻底删除")
    sp.add_argument("action", nargs="?", choices=["list", "clean", "delete", "trash", "restore", "purge"], default="list")
    sp.add_argument("ids", nargs="*", help="clean / delete：场次编号（list 里第一列，写这场任意一个录播文件的编号都行）；"
                                           "restore / purge：回收站里的那一份（trash 里第一列）")
    sp.add_argument("--kinds", help="清哪几类，逗号分隔：previews 预览、clips 成片、audio 转写音频；默认 previews,clips")
    sp.add_argument("--older-days", type=int, help="clean：再加上 N 天以前的场次；purge：删了 N 天以上的")
    sp.add_argument("--missing-src", action="store_true", help="录播文件已经不在的场次也清（清了就没法重新生成）")
    sp.add_argument("--all", action="store_true", help="purge：整个回收站")
    sp.add_argument("--yes", action="store_true", help="真删；不加只列出会清 / 删多少")
    add("start", "一键启动（start_live.cmd 就是它）：审核页面 + 录播姬接收端在当前窗口里一起跑（日志在 data/logs 和审核页面"
                 "「运行状态」里看）；选了本地大模型时先另开一个窗口跑 Ollama")
    add("ollama", "可选的本地大模型：在当前窗口运行 Ollama（使用配置里的模型目录 llm.models_dir）")
    sp = add("web", "网络访问：别的电脑 / 手机打开审核页面、看直播时要输的访问密码（config.toml 的 [web] listen = \"0.0.0.0\" "
                    "让它们听局域网；没设访问密码时别的设备一律打不开）")
    sp.add_argument("action", nargs="?", choices=["status", "password", "clear"], default="status",
                    help="status 看现在听哪、设没设访问密码（默认）/ password 设或改访问密码（输过的设备都要重输）/ clear 去掉访问密码")

    a = p.parse_args(argv)
    import os

    # 通过环境变量传给 load_config：录播姬接收端开的 follow 子进程也照样生效
    if a.llm:
        os.environ["ASOUL_LLM"] = a.llm
    cfg = load_config(a.config)

    if a.cmd == "models":
        from . import llm
        use = {}
        names = {"highlight": "定位", "title": "标题", "cover": "封面", "check": "歪曲检查", "correct": "AI修正",
                 "topics": "话题", "proof": "AI校对"}
        for t, n in names.items():
            use.setdefault(cfg["llm"][t], []).append(n)
        src = {"local": "有 key", "ollama": "本地显卡", "": "没有 key"}
        for m in llm.choices(cfg):
            print(f"  {m['name']:<11} {m['model']:<22} {src[m['source']]:<8} {'、'.join(use.get(m['name'], [])):<8} {m['desc']}")
        return
    if a.cmd == "modules":
        from . import modules
        modules.show(cfg)
        return
    if a.cmd == "lore":
        from . import lore
        lore.show(cfg)
        return
    if a.cmd == "eval":
        from . import evaluate
        evaluate.cli(cfg, a)
        return
    if a.cmd == "storage":
        from . import storage
        storage.cli(cfg, a)
        return
    if a.cmd == "web":
        from . import webauth
        sys.exit(webauth.cli(cfg, a.action))
    if a.cmd == "prompts":
        from . import prompts
        if a.action == "show":
            if a.stage not in prompts.STAGES:
                p.error(f"环节只能是：{'、'.join(prompts.STAGES)}")
            name = "" if a.name == "内置" else a.name
            print(prompts.get(cfg, a.stage, name))
            if a.stage == "title" or a.stage == "check":
                print("\n——标题发挥边界（起标题和歪曲检查都带上）——")
                print(prompts.boundary(cfg))
            return
        for stage, d in prompts.listing(cfg).items():
            print(f"{d['label']}（{stage}）：现在用 {d['current'] or '内置'}")
        print("换用：config.toml 的 [prompts] 里写 <环节> = \"名字\"；写自己的：asoul-cut prompts show <环节> 内置 > data/prompts/<环节>/<名字>.txt，改完在 [prompts] 里写那个名字")
        return
    if a.cmd == "styles":
        from . import styles
        if a.action == "show":
            st = styles.find(cfg, a.name or styles.default_ref(cfg))
            if not st:
                p.error(f"没有风格「{a.name}」，可选的见 asoul-cut styles")
            f = styles.full(cfg, st)
            print(f"——风格「{st['name']}」（{styles.SOURCES[st['source']]}）：{st['note']}——")
            print(f"\n【选片】选片标准用 {f['highlight_base']}，后面接风格的选片偏好和自己定的选片原则：\n{f['highlight']}")
            print(f"\n【起标题的要求】用 {f['title_base']}，后面接风格的标题语气：\n{f['title']}")
            print(f"\n【标题发挥边界】风格的尺度接在后面：\n{f['boundary']}")
            print(f"\n【热词】固定的 {len(f['hotwords_team'])} 个，风格加 {len(f['hotwords_style'])} 个："
                  f"{' '.join(f['hotwords_style']) or '（无）'}")
            return
        cur = styles.default_ref(cfg)
        for st in styles.listing(cfg):
            print(f"{'*' if st['key'] == cur else ' '} {st['key']}（{styles.SOURCES[st['source']]}）：{st['note']}")
        print("* = 默认（config.toml 的 [style] default）；处理录播时 prepare --style 换这一场的，起标题时 title --style 临时换")
        return
    from .modules import missing

    need = a.cmd
    if a.cmd == "prepare" and (a.clip or a.no_ai):
        need = "no_ai"
    elif a.cmd == "finish" and _by_hand(cfg, a.src):
        need = "no_ai_finish"
    elif a.cmd in ("follow", "finish"):  # 没填大模型的 key：跟直播只转写，片段自己切；出片不自动起标题
        from .modules import llm_ready

        if not llm_ready(cfg, "highlight" if a.cmd == "follow" else "title"):
            need = "no_ai" if a.cmd == "follow" else "no_ai_finish"
    miss = missing(cfg, need)
    if miss:  # 开工前查齐要用的 key：别等转写的钱花了才发现定位用的 key 没填
        print("开工前检查没通过，先补上：")
        for m in miss:
            print(f"  - {m}")
        print("（asoul-cut modules 看全部模块）")
        sys.exit(1)

    if a.cmd in ("start", "ollama"):
        from pathlib import Path

        from . import launcher
        if a.cmd == "ollama":
            sys.exit(launcher.run_ollama(cfg))
        sys.exit(launcher.start_all(cfg, config_path=str(Path(a.config).resolve()) if a.config else None))

    if a.cmd == "review":
        from .review.server import serve
        serve(cfg, host=a.host, port=a.port)
        return
    if a.cmd == "follow":
        from . import notify, outage
        from .follow import FollowBlocked, follow
        try:
            follow(cfg, a.src, idle_sec=a.idle, force=a.force)
        except FollowBlocked as e:  # 云端服务没钱 / 失败：断点存好了，退出码告诉接收端「等恢复」
            print(f"停下了：{e}", flush=True)
            notify.flush(5)
            raise SystemExit(outage.BLOCKED_EXIT) from None
        return
    if a.cmd == "hook":
        from pathlib import Path

        from .hook import serve
        # follow 子进程用同一份配置
        serve(cfg, config_path=str(Path(a.config).resolve()) if a.config else None, host=a.host, port=a.port)
        return

    if a.cmd == "watch":
        from .watch.service import serve as watch_serve

        sys.exit(watch_serve(cfg, host=a.host, port=a.port, open_browser=not a.no_browser))

    if a.cmd == "voiceprint":
        from . import voiceprint as vp
        if a.action == "list":
            for m, v in vp.load_bank(cfg).items():
                print(f"{m}：{v['n']} 段 {v['sec']:.0f} 秒，来自 {'、'.join(v['sources'])}")
            return
        if a.action == "enroll-clip":
            if not a.ass:
                p.error("enroll-clip 需要 <录播>")
            if not vp.deps_ready():
                raise SystemExit(f"注册声纹要 onnxruntime 和 {vp.MODEL}（看说明书「自动认说话人」）")
            from .asr import ensure_audio
            rec = _rec(cfg, a.ass)
            try:
                vp.enroll_from_clips(cfg, rec, a.ids, ensure_audio(rec))
            except ValueError as e:
                raise SystemExit(str(e)) from None
            return
        if not (a.ass and a.src):
            p.error("enroll 需要 <字幕.ass> <录播>")
        if not vp.deps_ready():
            raise SystemExit("注册声纹要 onnxruntime：pip install -e .")
        from pathlib import Path

        from .asr import ensure_audio
        rec = _rec(cfg, a.src)
        vp.enroll_from_ass(cfg, Path(a.ass), ensure_audio(rec), a.offset, f"{rec.id}+{a.offset:.0f}",
                           members=tuple(a.members.split(",")) if a.members else ())
        return

    if a.cmd == "dmsync":
        from . import dmsync, dmtime, media
        try:
            rec = dmsync.open_any(cfg, a.src)
            refs = [dmsync.open_any(cfg, x) for x in a.ref or []]
        except FileNotFoundError as e:
            raise SystemExit(str(e)) from None
        if a.clear:
            print("删掉了 dm_steps.json，回到按 .txt 断点换算" if dmsync.clear(rec) else "本来就没存 dm_steps.json")
            return
        if not rec.has("transcript.json"):
            raise SystemExit("还没有转写：先 asoul-cut prepare（跟直播的等它转一段）")
        pieces, how, n = dmsync.measure(rec, refs)
        print(f"{rec.id}：{how}，{n} 个点" + (f"（对的是 {'、'.join(r.id for r in refs)}）" if refs else ""))
        if not pieces:
            raise SystemExit("点太少，量不出来" + ("：两边转写里一样的话太少（不是连麦的联动？）" if refs else "：复读台词的弹幕太少，单播这样量不准"))
        for p in pieces:
            print(f"  画面 {media.fmt_ts(p['v0'])} 起  弹幕比画面晚 {p['lag']:+7.1f} 秒（{p['n']} 处）")
        old = dmtime.inner_lags(rec)
        print(f"现在 .txt 里记的：{len(old)} 处断点，到结尾一共 {old[-1][1]:.1f} 秒" if old else "现在 .txt 里没记断点")
        if a.save:
            print(f"存好了：{dmsync.save(rec, pieces, how, refs, n)}（审核页面、看直播下次读弹幕时就按它；不对就 --clear）")
        else:
            print("看着对就加 --save 存下来")
        return

    from . import pipeline, store, styles

    if a.cmd == "prepare":
        from .session import Recording

        if a.style and not styles.find(cfg, a.style):
            p.error(f"没有风格「{a.style}」，可选的见 asoul-cut styles")
        pipeline.prepare(Recording.open(cfg, a.src, clip=a.clip), force=a.force, style=a.style, previews=a.previews, clip=a.clip,
                         ai=not a.no_ai)
        return
    rec = _rec(cfg, a.src)
    styles.bind_rec(rec)  # 转写热词、选片跟这一场的风格走
    if a.cmd == "transcribe":
        from . import asr
        asr.run_transcribe(rec, force=a.force)
    elif a.cmd == "retranscribe":
        from . import retx
        if a.list:
            cur = retx.plan(rec)["current"]
            print(f"现在：{cur['n']} 句，到 {cur['end']:.0f} 秒，{cur['model']}" if cur else "现在还没有转写")
            for b in retx.backups(rec):
                part = f"，只换了 0～{b['upto']:.0f} 秒" if b.get("upto") is not None else ""
                print(f"  留着 {b['id']}（{b['why']}{part}）：{b['n']} 句，到 {b['end']:.0f} 秒，{b['model']}")
        elif a.undo:
            retx.undo(rec)
        elif a.part:
            retx.run_part(rec)
        else:
            retx.run(rec, reselect=a.reselect)
    elif a.cmd == "danmaku":
        from . import danmaku, media
        danmaku.run_parse(rec, force=a.force)
        d = danmaku.Danmaku.load(rec)
        print(f"{len(d.events)} 条事件")
        for t, r in d.peaks()[:20]:
            w = d.window(t - 15, t + 15, top_n=5)
            print(f"  {media.fmt_ts(t)}  x{r:.1f}  {' '.join(f'{x}({n})' for x, n in w['top'])}")
    elif a.cmd == "highlight":
        from . import highlight
        highlight.run_highlight(rec, force=a.force)
        a.cmd = "list"
    elif a.cmd == "outputs":
        from . import render
        from .media import fmt_ts
        chosen = store.select(rec, a.ids)
        if not chosen:
            print("没有选中的候选（用 --ids 指定，或先在审核界面里通过）")
        for c in chosen:
            print(f"[{c['id']}] {c.get('chosen_title') or c.get('title') or ''}")
            for o in render.output_rows(rec, c):
                flags = "".join(x for x, on in (("（文件没了）", not o["exists"]), ("（出完又改过字）", o.get("stale")),
                                                ("（出完又改过 SC 卡片）", o.get("cards_stale"))) if on)
                when = time.strftime("%m-%d %H:%M", time.localtime(o["at"])) if o.get("at") else ""
                print(f"    {o['id']:>7} #{o['n']} {o['label']} {when} {o['file']}{flags}  {render.params_text(o)}".rstrip())
            if not c.get("outputs") and not render.output_rows(rec, c):
                print("    还没出过片")

    elif a.cmd == "correct":
        from . import correct
        correct.run_correct(rec, force=a.force)
        print(f"  结果在 {rec.p(correct.FILE)}；审核界面的转写里逐句显示，定位 / 起标题要 correct.enabled = true 才用")
    elif a.cmd == "long":
        from . import highlight
        try:
            got = highlight.add_longs(rec, dry_run=a.dry_run)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        if a.dry_run:
            for c in got:
                print(f"  {'落选 ' if c.get('dropped') else ''}{c['start']:.0f}–{c['end']:.0f}（{(c['end'] - c['start']) / 60:.1f} 分钟）{c['title']}")
    elif a.cmd == "sc":
        from . import danmaku, media, sc
        from .transcript import load_named
        if not rec.has("transcript.json"):
            raise SystemExit("还没有转写：先 asoul-cut prepare")
        danmaku.run_parse(rec)
        if a.add:
            if not rec.has("candidates.json"):
                raise SystemExit("还没有候选：先 asoul-cut prepare（定位时会一起出回应SC 候选）")
            sc.add_candidates(rec)
            return
        scs = sc.load(rec)
        ms = sc.match(scs, load_named(rec), cfg)
        for s in sorted((s for s in scs if s["key"] in ms), key=lambda s: ms[s["key"]]["s"]):
            m = ms[s["key"]]
            text = s["text"] if len(s["text"]) <= 40 else s["text"][:38] + "……"
            print(f"  发出 {media.fmt_ts(s['t'])}  念到 {media.fmt_ts(m['s'])}（+{m['delay']:.0f}s）  ¥{s['price']:g}  "
                  f"{s['user']}：{text}  [{m['how']} {m['conf']:.2f}]")
        print(f"共 {len(scs)} 条 SC，对上念的位置 {len(ms)} 条；--add 把它们加成回应SC 候选")
    elif a.cmd == "dmread":
        from . import danmaku, dmread, media
        if not rec.has("transcript.json"):
            raise SystemExit("还没有转写：先 asoul-cut prepare")
        danmaku.run_parse(rec)
        rec.cfg.setdefault("dmread", {})["enabled"] = True  # 命令行点名要跑：不看开关
        if a.add:
            if not rec.has("candidates.json"):
                raise SystemExit("还没有候选：先 asoul-cut prepare")
            dmread.add_candidates(rec)
            return
        res = dmread.run(rec)
        for r in res["reads"]:
            d = r["dm"]
            text = d["text"] if len(d["text"]) <= 40 else d["text"][:38] + "……"
            print(f"  发出 {media.fmt_ts(d['t'])}  念到 {media.fmt_ts(r['s'])}（+{r['delay']:.0f}s）  {d['user']}：{text}  "
                  f"[{r['how']} {r['conf']:.2f}，之前 {r['users_before']} 人发、之后 {r['users_after']} 人跟]")
        print(f"念了 {len(res['reads'])} 处；排除：弹幕复读主播 {len(res['echo'])} 处、跟弹幕刷梗 {len(res['flood'])} 处、"
              f"跟唱歌词 / 台词 {len(res['sing'])} 处（这场弹幕要比主播开口早 {res['lead']:g} 秒以上才算念的）；--add 加成读弹幕候选")
    elif a.cmd == "categories":
        from . import categories
        from .media import fmt_ts
        if not rec.has("candidates.json"):
            raise SystemExit("还没有候选：先 asoul-cut prepare")
        st = categories.fill(rec, songs=not a.no_songs, add_sc=True)
        src = {"model": "模型", "rule": "规则", "manual": "人工", "": ""}
        for c in store.load(rec)["candidates"]:
            if c.get("status") == "merged":
                continue
            v = categories.view(c)
            songs = f" ♪{'、'.join(v['songs'])}" if v["songs"] and v["label"] != "歌舞·唱" else ""
            print(f"  {c['id']} {fmt_ts(c['start'])} {v['label']:<8} {src[v['src']]:<2}{'（落选）' if c.get('dropped') else ''}"
                  f"  {c.get('title', '')[:30]}{songs}")
            if v["src"] == "rule" and v["why"]:
                print(f"      {v['why']}" + (f"（模型原来说是「{v['ai']}」）" if v["ai"] and v["ai"] != v["name"] else ""))
        print("共：" + "、".join(f"{k} {n}" for k, n in sorted(st["label"].items(), key=lambda x: -x[1])))
        print(f"来源：模型 {st['src']['model']}、规则 {st['src']['rule']}、人工 {st['src']['manual']}、未分类 {st['src']['']}")
    elif a.cmd == "topics":
        from . import topics
        st = topics.run_topics(rec, force=a.force)
        print(topics.timeline_text(st))
        print(f"\n共 {len(st['closed'])} 个话题，{st['calls']} 次请求；时间轴另存在 {rec.p('topics.txt')}")
    elif a.cmd == "preview":
        from . import render
        doc = store.load(rec)
        for c in doc["candidates"]:
            render.render_preview(rec, c, force=a.force)
            print(f"  {c['id']} ok")
        store.save(rec, doc)
    elif a.cmd == "lineup":
        from . import stream, voiceprint as vp
        g = [r for r, _ in stream.group_of(cfg, rec.id, all_recs=True) or [(rec, 0)]]
        if a.members is not None:
            members = [] if a.members == "不限" else [m for m in a.members.replace("，", ",").split(",") if m.strip()]
            bad = [m for m in members if m.strip() not in cfg["subtitle"]["colors"] or m.strip() == "通用"]
            if bad:
                p.error(f"不认识的成员：{'、'.join(bad)}（可选：{'、'.join(k for k in cfg['subtitle']['colors'] if k != '通用')}）")
            for r in g:
                store.set_lineup(r, members)
        cur = vp.lineup_of(rec)
        print(f"本场成员：{'、'.join(cur) if cur else '不限（声纹在库里所有成员里认）'}（{len(g)} 个录播文件：{'、'.join(r.id for r in g)}）")
    elif a.cmd == "retitle":
        from . import media, roomlog
        if a.remove:
            try:
                gone = roomlog.remove(rec.work, a.remove)
            except IndexError as e:
                p.error(str(e))
            print(f"去掉了：{media.fmt_ts(float(gone['t']))} 起「{gone['title']}」")
        elif a.at or a.title:
            if not (a.at and a.title):
                p.error("手动补一条要同时写 --at 和 --title")
            try:
                t = sum(float(x) * 60 ** i for i, x in enumerate(reversed(a.at.replace("：", ":").split(":"))))
            except ValueError:
                p.error(f"看不懂的时间：{a.at}（写成 2:43:00 或秒数）")
            ch = roomlog.record(rec.work, t, a.title, child=a.area, src="manual", base=rec.meta.get("record_info", {}))
            print(f"记下了：{media.fmt_ts(t)} 起「{a.title}」" if ch else f"{media.fmt_ts(t)} 那时已经是这个标题了，没记")
        info = rec.meta.get("record_info", {})
        print(f"开录时：「{info.get('title', '')}」（分区 {info.get('areanamechild', '') or '未知'}）")
        cs = roomlog.changes(rec)
        for n, ch in enumerate(cs, 1):
            area = ch.get("child") or ch.get("parent") or ""
            how = {"poll": "接收端问到的", "manual": "手动补的"}.get(ch.get("src", ""), ch.get("src", ""))
            print(f"  {n}. {media.fmt_ts(float(ch['t']))} 起「{ch['title']}」" + (f"（分区 {area}）" if area else "") + (f" · {how}" if how else ""))
        if not cs:
            print("  中途没改过标题")
    elif a.cmd == "approve":
        if not a.ids:
            p.error("approve 需要 --ids")
        for c in store.select(rec, a.ids):
            store.update(rec, c["id"], lambda x: x.update(status="approved"))
            print(f"  {c['id']} 已通过")
    elif a.cmd == "draft":
        chosen = store.select(rec, a.ids)
        if not chosen:
            print("没有选中的候选（用 --ids 指定，或先在审核界面里通过）")
        for c in chosen:
            from . import subdraft
            subdraft.clip_draft(rec, c, force=a.force, source=a.source)
    elif a.cmd in ("title", "render", "cover", "finish"):
        from . import cover, render, title
        chosen = store.select(rec, a.ids)
        if not chosen:
            print("没有选中的候选（用 --ids 指定，或先在审核界面里通过）")
        for c in chosen:
            if a.cmd == "finish":
                m = pipeline.finish_clip(rec, c["id"], force=a.force, title_style=a.style, version=a.version, sc_on=a.sc)
                print(f"  标题：{m['title']}  成片（{render.label(m.get('version') or a.version)}，出片记录 {m.get('output')}）：{m['video']}")
            elif a.cmd == "title":
                res = title.generate(rec, c, force=a.force, style=a.style)
                store.update(rec, c["id"], lambda x: x.update(titles=res))
                print(f"[{c['id']}] {c['title']}")
                if res.get("need_manual"):
                    print(f"    {res['need_manual']}")
                for it in res.get("items") or [{"title": t} for t in res["titles"]]:
                    qs = "".join(f"「{q['text'][:30]}」" for q in it.get("quotes", []))
                    ck = it.get("check") or {}
                    form = title.FORMS.get(it.get("form") or "", ("",))[0]
                    print(f"    · {it['title']}  [{form + '·' if form else ''}{it.get('basis', '')}]{qs}"
                          + (f"\n      ⚠ 可能歪曲：{ck['issue']}" if ck and not ck["ok"] else ""))
                for cv in res.get("covers") or [{"form": "short", "text": res["cover_text"]}]:
                    print(f"    封面字（{title.COVER_FORMS.get(cv['form'], cv['form'])}）：{cv['text']}")
                print(f"    标签：{' '.join(res['tags'])}")
                if res.get("banned"):
                    print(f"    含违禁词换掉了 {len(res['banned'])} 条（{res.get('rounds')} 轮）")
            elif a.cmd == "render":
                o = render.render_output(rec, c, force=a.force, version=a.version, sc_on=a.sc)
                print(f"  {o['path']}（出片记录 {o['id']}{'，设置一样，用上次出的' if o.get('reused') else ''}）")
            elif a.cmd == "cover":
                print(f"  {cover.make_cover(rec, c, force=a.force)}  {c['cover']['why']}")
                store.update(rec, c["id"], lambda x: x.update(cover=c["cover"]))

    if a.cmd == "list":
        from .categories import label
        from .media import fmt_ts
        for c in store.load(rec)["candidates"]:
            d = c["end"] - c["start"]
            st = "落选" if c.get("dropped") else c["status"]
            print(f"{c['id']} [{st:8}] {fmt_ts(c['start'])} +{d:4.0f}s  {c['score']:.2f} "
                  f"(llm {c['llm_score']}, 热度x{c['signals']['peak_heat']:.1f}) {label(c)}｜{c['title']}")


if __name__ == "__main__":
    main()
