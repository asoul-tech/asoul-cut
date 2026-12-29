"""配置：代码内置默认值，项目根目录的 config.toml（可选）覆盖。"""

from __future__ import annotations

import copy
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

DEFAULTS: dict = {
    "paths": {
        "work_dir": "data/work",
        "ffmpeg": "",  # 留空 = 自动查找（PATH / winget 安装目录）
        "ffprobe": "",
    },
    "asr": {
        # 默认用云端的火山（只要 secrets.toml 的 [volcengine] api_key）；qwen3 / funasr 是可选的本地模块，
        # 要 N 卡和 pip install -e ".[asr]"，写在 config.toml 里才用
        "backend": "volcengine",
        "device": "cuda:0",
        # qwen3 后端
        "qwen3_model": "Qwen/Qwen3-ASR-1.7B",
        "qwen3_aligner": "Qwen/Qwen3-ForcedAligner-0.6B",
        # 实时模式和 LLM 同时占显存，用小一号的识别模型
        "qwen3_live_model": "Qwen/Qwen3-ASR-0.6B",
        "chunk_sec": 120,
        "batch_size": 8,
        # 热词 / 背景提示，提高成员名和圈内梗的识别率
        "context": "A-SOUL 虚拟偶像直播。成员：嘉然 贝拉 乃琳。常见词：一个魂 枝江 嘉心糖 贝极星 奶淇琳 顶碗人 舰长 SC 上舰",
        # 固定热词：成员名、昵称、圈内词（云端识别用；qwen3 后端用上面的 context）
        "hotwords": [
            "嘉然", "贝拉", "乃琳", "然然", "小然", "拉拉",
            "一个魂", "枝江", "嘉心糖", "贝极星", "奶淇琳", "顶碗人", "A-SOUL", "舰长", "上舰",
        ],
        # 弹幕动态热词（见 hotwords.py）：每块音频取附近弹幕里刷得多的词，最多 danmaku_hotword_k 个，
        # 和固定热词合起来不超过 hotword_max 个
        "danmaku_hotwords": True,
        "danmaku_hotword_k": 30,
        "hotword_max": 100,
        # volcengine 后端（火山引擎豆包语音录音文件识别，见 asr/volcengine.py；密钥在 secrets.toml 的 [volcengine]）
        "volcengine": {
            # 2.0 标准版 0.8 元/小时（提交后轮询，5 分钟音频约 30 秒）；1.0 极速版 volc.bigasr.auc_turbo 4.5 元/小时、
            # 一次出结果（5 分钟约 8 秒）。加上补漏段后 2.0 在 10-04 片段上不比 1.0 差（字召回 92.8% 对 92.1%）
            "resource_id": "volc.seedasr.auc",
            # 离线整场按这个长度切块（在安静处切），几块并发送；块之间的说话人编号不连续，靠声纹统一
            "offline_chunk_sec": 600,
            "workers": 3,
            # 实时模式每块的长度（覆盖上面的 chunk_sec）。块越短，服务的说话人分离越容易把两个人并成一个编号
            # （2 分钟切块时声纹按编号认人只对 85%，靠逐句修正到 95%）；定位的滑窗本来就是 8 分钟，块长 5 分钟不拖慢
            "live_chunk_sec": 300,
            # 补漏段：接口偶尔整段漏掉十几秒的话，本地 VAD 判为说话却没字、连续超过 gap_min_sec 秒的地方错开起点重送
            # （要打开 [vad] 模块；这里是它下面的开关）
            "fill_gaps": True,
            "gap_min_sec": 2.0,
            "gap_max": 8,
            # 原样送漏一半的字，拉高后同一段多认出 80~90%
            "normalize": True,
            "retries": 4,
            "timeout": 600,
            # 接口一直失败时改用本地后端转这一块（qwen3 / funasr，要装本地转写模块；空 = 不兜底，直接报错）
            "fallback": "",
        },
        # funasr 后端
        "model": "paraformer-zh",
        "vad_model": "fsmn-vad",
        "punc_model": "ct-punc",
        "batch_size_s": 300,
    },
    "llm": {
        # 各环节用哪个模型：填下面 [models] 里的名字。命令行 --llm、审核界面的下拉框可以临时换
        "highlight": "deepseek",  # AI 定位、合并相邻候选、全局重排
        "title": "kimi",          # 标题 / 封面字 / 简介 / 标签
        "cover": "qwen-flash",    # 挑封面帧（要能看图的模型；cover.use_vlm = false 时不用）
        "check": "glm",           # 标题歪曲检查（只提示，不拦）；和起标题用不同的模型，自己查自己基本都说没问题
        "correct": "glm",         # AI 修正转写（correct.enabled 打开才用）：要改得少、不编，用编造最少的 glm
        "topics": "deepseek",     # 话题时间线（asoul-cut topics）
        # AI 校对一段（审核页面「AI 校对…」，proof.py）：故意没有默认，用户自己在设置页第 9 步看着实测结果（proof.TESTED）选一个才能用
        # 。空 = 没选，校对用不了
        "proof": "",
        # 本地 Ollama（[models] 里 backend = "ollama" 的模型用）
        "host": "http://127.0.0.1:11434",
        "model": "qwen3.5:9b",
        "num_ctx": 16384,
        "temperature": 0.3,
        "timeout": 600,
        # asoul-cut ollama / start 启动 Ollama 时设置的 OLLAMA_MODELS；留空用 Ollama 默认目录
        "models_dir": "",
    },
    # 可选的模型。backend = "ollama"（本地，model 留空用 llm.model / cover.vlm_model）或 "openai"。
    # response_format：json_schema（服务端按 schema 约束）/ json_object（只保证是 JSON，本地按 schema 校验，不合格重试）；
    # send_temperature = false：模型不接受自定义温度（kimi-k3 传了报 400）；concurrency：离线定位同时问几个窗口
    "models": {
        "local": {"backend": "ollama", "model": "", "desc": "本地 Ollama（占显卡）"},
        "local-vl": {"backend": "ollama", "model": "", "vision": True, "desc": "本地 Ollama 看图模型（占显卡）"},
        "deepseek": {"provider": "aliyun", "model": "deepseek-v4.1-flash", "response_format": "json_object",
                     "desc": "选片推荐：快、便宜，三场 approved 全中"},
        "qwen-flash": {"provider": "aliyun", "model": "qwen3.8-flash", "vision": True,
                       "desc": "最便宜，能看图；选片切得偏长"},
        "kimi": {"provider": "aliyun", "model": "kimi-k3", "response_format": "json_object", "send_temperature": False,
                 "desc": "标题推荐：盲评第一，约 4 分钱一条"},
        "glm": {"provider": "aliyun", "model": "glm-5.2", "response_format": "json_object",
                "desc": "标题备选：最快、编造最少，价格是 kimi 的三分之一"},
        "qwen-max": {"provider": "aliyun", "model": "qwen3.8-max", "desc": "贵，标题第二梯队"},
        "qwen-plus": {"provider": "aliyun", "model": "qwen3.7-plus", "desc": "便宜，标题中游、爱加表情符号；AI 校对查他 / 她 / 它不错"},
    },
    # OpenAI 兼容接口。base_url 留空的：阿里从 secrets 的 [aliyun] base_url（工作空间的 .../api/v1）推出 compatible-mode 地址，
    # 再没有就用新加坡通用地址。extra 原样并进请求体（百炼用 enable_thinking 关掉思考）
    "providers": {
        "aliyun": {"base_url": "", "secret": "aliyun", "extra": {"enable_thinking": False}},
        "stepfun": {"base_url": "https://api.stepfun.com/v1", "secret": "stepfun"},
        "deepseek": {"base_url": "https://api.deepseek.com/v1", "secret": "deepseek"},
    },
    # 推送通知：飞书 / 企业微信 / 钉钉群机器人的 Webhook 地址（可以几个），配了才发；设置页第 8 步能填、能试发
    "notify": {
        "webhooks": [],
        "secret": "",  # 机器人开了「签名校验」时填（飞书、钉钉；企业微信不用）
        "events": ["live_done", "disk", "api"],
        "min_free_gb": 20,  # 录播姬目录、工作目录所在的盘剩不到这么多 GB 就提醒（运行状态页也显示）；0 = 不查
    },
    # 模型调用记账（usage.py）：每次调云端 / 本地模型记一条用量，按标价估算费用（不扣免费额度、资源包），运行状态页「费用」看
    "usage": {
        "db": "data/usage.db",
        # 阿里百炼按哪个地域的价算：cn（北京）/ intl（新加坡）；空 = 按地址猜（dashscope.aliyuncs.com、cn-beijing 算北京，其余算新加坡）
        "region": "",
        # 连不上先存本机、连上补传；这台电脑的配置和资源占用随心跳传。false = 都不传（关着时记的以后打开也不补传）
        "sample_sec": 30,  # 资源占用多久采一次（秒）
        # 覆盖内置价格，按「提供方/模型」整条换：[usage.prices."aliyun/kimi-k3"] in = 20、out = 100（元 / 百万 token，
        # 分忙闲时的加 idle_in / idle_out）；转写 [usage.prices."volcengine/volc.seedasr.auc"] hour = 0.8（元 / 小时音频）
        "prices": {},
    },
    "danmaku": {
        # 观众反应相对画面的滞后（秒），计算热度时把弹幕往前挪
        "delay_sec": 6,
        "smooth_sec": 15,
        "baseline_sec": 300,
        "peak_min_gap_sec": 60,
        # 刷问号（danmaku.Danmaku._questions）：question_win 秒里问号弹幕 ≥ question_min 条、是附近平常的 question_ratio 倍以上、
        # 占这几秒弹幕的 question_share 以上
        "question_win": 10,
        "question_min": 10,
        "question_ratio": 5,
        "question_share": 0.3,
    },
    "highlight": {
        "window_sec": 480,
        "overlap_sec": 120,
        "min_clip_sec": 20,
        "max_clip_sec": 300,
        "pad_before": 0.8,
        "pad_after": 1.2,
        # 定稿时保留的候选数按时长算：每小时 top_k_per_hour 个，夹在 [top_k_min, top_k] 之间；
        # 没进前 K 的不删，标「落选」折叠在审核界面最下面
        "top_k_per_hour": 12,
        "top_k_min": 3,
        "top_k": 30,
        # 每个窗口最多让模型挑几个片段
        "per_window": 4,
        # 弹幕峰值没被 LLM 覆盖、且热度超过该倍数时，补一个候选
        "orphan_peak_ratio": 3.0,
        # 弹幕刷问号的地方没被候选盖住的，定稿时单独再问一次（同弹幕高峰），每小时最多问 question_per_hour 处（按问号多少挑；0 = 不问）
        "question_per_hour": 4,
        # 唱歌兜底（规则，不调模型）：话题时间线标了「唱歌」、至少 song_min_sec 秒、又没被候选盖住的段落出一个「歌舞」候选，
        # 被落选的候选盖住的把那条捞回来；和回应SC 一样不参加去重 / 合并 / 前 K 个。起点往前、终点往后补到相邻话题为止
        # （前奏、唱完后的尾奏和舞蹈），最多补 song_pad_before / song_pad_after 秒
        "song_topics": True,
        "song_min_sec": 60,
        "song_pad_before": 15,
        "song_pad_after": 60,
        # 回扣串：话题时间线里被回扣连起来的几个话题拼成一个多段候选（中间剪掉、出片时转场接上），
        # 紧挨着接着聊的连成一整段；后面回扣的话题长于 callback_part_sec 只要从回扣那一行起 callback_tail_sec 秒；
        # 和唱歌兜底一样不参加去重 / 合并 / 前 K 个，每小时最多放出 callback_per_hour 个、其余落选
        "callbacks": True,
        "callback_per_hour": 3,
        "callback_part_sec": 240,
        "callback_tail_sec": 120,
        # 长片段：短切片的选片一点不动；
        # 每个选片窗口问完以后再问一次长片段（频率和短切片一样）：给模型看最近 long_window_sec 秒的转写 + 这段时间里已经推荐过的切片
        # （AI 挑的、人切的、之前的长片段），只要 long_min_sec～long_max_sec 的完整长段、结尾落在这次新录的那段里，每次最多 long_per_window 个。
        # source = long，单独一类：不参加短切片的去重 / 合并 / 前 K 个，每小时最多放出 long_per_hour 个、其余落选。
        # 20 分钟的转写约 1.2 万输入 token，两小时直播多问 20 次左右（deepseek 约五毛钱）；long = false 关掉
        "long": True,
        "long_window_sec": 1200,
        "long_per_window": 2,
        "long_min_sec": 120,
        "long_max_sec": 900,
        "long_per_hour": 4,
        # question：片段里有刷问号的加分（按最多那 10 秒的问号条数，到 question_min 的两倍封顶），没有的不加；
        "weights": {"llm": 0.6, "danmaku": 0.3, "money": 0.1, "question": 0.1},
        # 定稿前把相邻、同一话题的候选合成一个（问一次 LLM）：前一个结束到后一个开始不超过 merge_gap_sec 秒，
        # 合并后不超过 max_clip_sec。LLM 判断中间那段无关时剪掉，出片时两段用转场接起来
        "merge": True,
        "merge_gap_sec": 30,
        # 同一场直播被录播姬切成两个文件时，前一个文件最后 merge_edge_sec 秒内结束、后一个文件开头 merge_edge_sec 秒内
        # 开始的两个候选也问一次要不要合并（两个文件之间断开不超过 merge_cross_gap_sec 秒）
        "merge_edge_sec": 30,
        "merge_cross_gap_sec": 300,
    },
    # SC 联动（sc.py）：弹幕 XML 里的 SC 在转写里找主播念到的地方（规则比对拼音 + 发送人名字，不调模型），对上的都出「回应SC」候选
    # （不限个数、不标落选），和别的候选重叠也不合并；定位时把这段时间的 SC 和念到的位置交给模型。成片里在开始念的时候贴一张 B 站样式的 SC 卡片
    "sc": {
        "enabled": True,
        "window_sec": 600,     # SC 发出后多久之内找（主播常常过几分钟集中念）
        "min_conf": 0.5,       # 匹配度门槛（0~1）
        "max_read_sec": 40,    # 念一条 SC 最多念多久
        "reply_gap_sec": 8,    # 念完以后的回应：停顿超过这么久算说完
        "max_reply_sec": 90,   # 念完以后的回应最多算多长
        "min_clip_sec": 12,    # 候选太短就往后补到这么长（不越过下一条 SC）
        # 一条候选只对应一条 SC：接连念的几条各切各的、首尾相接；回应很短的也单独成条，最短这么长（下一条紧跟着念时可以压到它开头一点）
        "shortest_sec": 5.0,
        # 卡片：默认一张都不贴，在审核页面「成片里的 SC」里勾了才贴
        # 贴多久：从开始念的时候出现，到「念完 + card_after_sec」和
        # 「出现 + 读完卡片要的时间」两者较晚的那个撤掉；读完要的时间 = read_base_sec + 字数 / read_cps（汉字一个算一个，
        # 连着的英文、数字两个算一个，标点不算），再限在 card_min_sec ~ card_max_sec 之间。下一张出来时上一张先撤，不重叠
        "read_cps": 4.0,       # 每秒读几个字
        "read_base_sec": 2.0,  # 看名字、金额的基础时间
        "card_after_sec": 2.0, # 念完以后再留几秒
        "card_min_sec": 4.0,
        "card_max_sec": 20.0,
        "card_pos": "left",    # left 左上 / right 右上（字幕在底部，不挡）；加了弹幕时在弹幕区下面靠边，左右看 [render.danmaku] sc_pos
        # 这段时间发出的 SC（成片范围里发出、这条片段没念的）：默认不贴，审核页面「成片里的 SC」里勾了才贴，从发出时起停这么多秒
        # （B 站给这条 SC 定的停留时间更短就照它的；原来弹幕版侧栏的 [render.danmaku] sc_sec）
        "sent_sec": 20.0,
    },
    # 读弹幕（dmread.py）：转写里找主播念出某条普通弹幕的地方（规则，复用念 SC 的拼音比对，不调模型），出「互动·读弹幕」候选，
    # 和别的候选重叠也不合并。分清三种：读弹幕（弹幕在前、只有一两条）/ 复读（主播先说、弹幕跟着刷）/ 刷梗（主播说之前已经刷屏），后两种不出候选
    "dmread": {
        "enabled": True,
        # 弹幕至少比主播开口早这么多秒才可能是被念的：跟着主播刷的弹幕最早在开口前 2 秒（转写时间有误差），
        # 录播画面又比弹幕晚好几秒
        "lead_sec": 7.0,
        # 每场按初判的结果自己量「主播最快多久念到」（单播主播马上念，挤在 14～20 秒，量出来 11.5～12.9 秒），
        # 比这还早对上的不可能是念的；散开的（团播）、初判的读弹幕不到 calib_min 处时只用 lead_sec，最多提前到 max_lead_sec
        "calibrate": True,
        "calib_min": 20,       # 初判的读弹幕至少这么多处才量（少了量不准，3D 团播那场只有十几处）
        "calib_share": 0.6,    # 最密的 6 秒里至少有这么多比例才算「挤在一起」（单播 66%～81%，3D 团播 53%）
        "max_lead_sec": 15.0,
        "window_sec": 45,      # 往前找多久之内的弹幕（单播主播看到马上念，转写里晚 14～22 秒；3D 团播晚 4～18 秒）
        "echo_sec": 20,        # 主播说完以后多久之内跟着发的算「跟着刷」（复读判断数的是这些；实测大多在说完 15 秒内）
        "said_sec": 60,        # 弹幕发出前这么多秒内主播已经说过这句：弹幕是跟着刷 / 学她说的，之后她再说也不算念它
        "min_chars": 4,        # 规范化后不到这么多字的弹幕不参与（哈哈哈、草、纯符号本来就不参与）
        "min_conf": 0.75,      # 匹配度门槛（0~1），比念 SC 的高：普通弹幕短、说法常见
        "flood_n": 4,          # 主播说之前已经有这么多人发了同一句：算跟弹幕刷梗
        "echo_n": 3,           # 主播说完以后这么多人跟着发（而且是之前的两倍以上）：算弹幕复读
        "sing_n": 3,           # 同一个人 sing_sec 秒内被「念」了这么多次：是在发歌词 / 台词（主播唱歌、看电影），算跟唱
        "sing_sec": 120,
        "max_read_sec": 20,    # 念一条弹幕最多念多久
        "reply_gap_sec": 6,    # 念完以后的回应：停顿超过这么久算说完
        "max_reply_sec": 60,   # 念完以后的回应最多算多长
        "min_clip_sec": 8,     # 候选太短就往后补到这么长（不越过下一处读弹幕）
        "shortest_sec": 5.0,   # 回应很短也单独成条，最短这么长
        # 每小时最多留几个读弹幕候选，其余标落选（折叠在列表最下面，不删）：按回应长度、引导语 / 念了名字、弹幕热度排；0 = 不限。
        # 单播主播一小时能念三五十条，大多念完说一两句就过去了，全放出来会淹没别的候选
        "per_hour": 6,
        # 成片里贴弹幕气泡（比 SC 卡片轻：半透明框 + 名字 + 原文，贴多久和 SC 卡片同一个规则，见 [sc] read_cps 等）：
        # 默认不贴，审核页面「念到的弹幕」里勾上才贴
        "card": False,
    },
    "render": {
        # 出片编码（encoder.py）：auto = 自动挑这台电脑能用的显卡编码（N 卡 → A 卡 → Intel，都不行用 CPU）；
        # 也能写死 libx264（CPU）/ h264_nvenc（N 卡）/ h264_amf（A 卡）/ h264_qsv（Intel）。设置页第 6 步能改，只改这台电脑
        "video_codec": "auto",
        "preset": "p5",  # 只给 N 卡用（p1 最快 ~ p7 最好）
        "cq": 21,  # 画质：CPU 的 crf（数越小越清楚、文件越大）；显卡在它上面加一点（encoder.CQ_OFFSET），文件和 CPU 差不多大
        "audio_bitrate": "192k",
        # 统一音量：出片前先量这段的响度，再整体调大 / 调小到 loudness（LUFS）；
        # 调大后超过 true_peak 的少数尖峰（笑声、音效）用限幅器压一下，最多压 6 dB（再多就少调一点）；最多调大 max_boost dB（太小声的不硬拉）。
        # 低清预览不调；设置页第 6 步能关
        "loudnorm": True,
        "loudness": -16.0,
        "true_peak": -1.5,
        "max_boost": 12.0,
        "max_height": 1080,
        "font": "Microsoft YaHei",
        "burn_subtitles": True,
        "preview_height": 480,
        "preview_pad_sec": 15,
        # 审核页面的低清预览（候选预览、成片效果预览）：一场下播后后台要一口气补几十条，1080p60 的录播解码全在 CPU 上，
        # 所以默认 30 帧、ffmpeg 最多 4 个线程、低优先级（打游戏、别的程序要 CPU 时先让给它们）。设置页第 6 步能改
        "preview_fps": 30,             # 帧率上限，0 = 跟录播一样
        "preview_threads": 4,          # 解码、缩放、编码最多几个线程，0 = 不限（ffmpeg 自己定，CPU 几乎占满）
        "preview_low_priority": True,  # 预览的 ffmpeg 用低优先级
        "preview_hwaccel": "",         # 预览用显卡解码：""（不用，CPU 解码）/ auto / cuda / d3d11va / qsv；会占一点显卡，失败自动改回 CPU
        # 多段拼接（合并的候选、审核时剪掉一段、跨录播文件）段与段之间的转场：ffmpeg xfade 的转场名，none = 硬切
        "transition": "fade",
        "transition_sec": 0.5,
        # 片尾：出片时在成片最后接一段自己的视频，字幕、弹幕、SC 卡片不压在它上面。
        # outro 是片尾文件夹 outro_dir 里的文件名，"" = 不加（默认）；设置页「出片默认」上传、选全局，审核页面出片那一行能给一条单独选（候选的 outro）
        "outro": "",
        "outro_dir": "data/outros",
        # 弹幕版（出片时打开「弹幕」，压字幕的 clip_danmaku.mp4 / 不压的 clip_danmaku_nosub.mp4，danmaku_render.py）：
        # 这段时间的弹幕按原时间滚动。弹幕区在画面上部、SC 卡片在它下面靠边（贴哪几张看审核页面「成片里的 SC」，[sc]）、字幕在底部，互不遮挡；
        # 违禁词命中的、表情弹幕、抽奖等自动弹幕不画。
        # 弹幕区大小、开关、偏移、滚动速度、不透明度、字号、行距、同屏条数是默认值：设置页能改，审核页面出弹幕版时能给一条单独改
        "danmaku": {
            "area": 0.45,          # 弹幕区从画面顶上往下占多少（0.1~0.9）
            "dm": True,            # 画滚动弹幕（关了就只有 SC 卡片）
            # 弹幕时间往后推几秒（-30~30，负数 = 提前）：录播姬记的是收到弹幕的时间，录下来的画面比它晚几秒
            # （跟着主播刷的弹幕最早比主播开口还早 2 秒，主播念弹幕晚 11~13 秒），推后一点看着才像观众在回应画面
            "offset": 4.0,
            "font_scale": 1.0,     # 字号倍数：1 = 横屏画面高的 4%（1080p 约 43）、竖屏画面宽的 5%
            "line_height": 1.1,    # 行距：每条轨道高 = 字号 × 它（1~3；越大上下隔得越开，弹幕区里的轨道越少）
            "opacity": 0.85,       # 弹幕不透明度（0~1）
            "scroll_sec": 10.0,    # 滚动弹幕从右边进来到左边出去走几秒
            "fixed_sec": 4.0,      # 顶部弹幕停几秒（底部弹幕会挡字幕，改成滚动）
            "max_onscreen": 0,     # 同屏最多几条；0 = 轨道排得下就画（排不下的略过，不重叠）
            "sc_pos": "left",      # 加了弹幕时 SC 卡片在弹幕区下面的 left 左边 / right 右边
        },
        # 出片那一行三个开关的全局默认（render.finish_choice；设置页「出片默认」改）。审核页面每条显示「全局」= 跟这里，
        # 也能给这一条单独选（候选的 finish_opts），单独选的不改全局。弹幕、SC 是可选环节，默认不加
        "finish": {
            "subs": True,      # 压字幕
            "danmaku": False,  # 加滚动弹幕（弹幕版）
            "sc": False,       # 贴 SC 卡片（贴哪几张看审核页面「成片里的 SC」勾的）
        },
    },
    "voiceprint": {
        # 声纹认成员（voiceprint.py）：转写服务给的说话人编号 → 成员名。声纹库从人工精听字幕注册。
        # 可选模块，在 CPU 上跑（onnxruntime）。"auto" = 模型和声纹库都有就用（完整包自带），true = 缺了提示，false = 不用。
        # 不开时说话人只留服务给的编号：单播字幕用主播的样式，团播的字幕草稿标「待定」、Name 栏是编号，人工在 Aegisub 里改
        "enabled": "auto",
        "file": "data/voiceprints.json",
        "threshold": 0.75,         # 最像的成员相似度要达到它
        "margin": 0.05,            # 且比第二像的高出这么多，否则标「待定」
        "min_seg_sec": 1.0,        # 算声纹用的句子最短多长（太短不准）
        "max_seg_sec": 10.0,       # 每句最多取前多少秒
        "max_segs": 30,            # 每个说话人编号最多取几句（挑最长的）
        "min_spk_sec": 3.0,        # 一个编号能用的音频不到这么多秒就不认
        # 逐句修正：≥ refine_min_sec 秒的句子自己算声纹，比按编号认的成员高出 refine_gap、且达到 refine_min_sim 就改
        "refine": True,
        "refine_min_sec": 1.5,
        "refine_gap": 0.15,
        "refine_min_sim": 0.5,
    },
    "vad": {
        # 本地 VAD（silero-vad，CPU，asr/vad.py）：找云端识别整段漏掉的话重送（asr.volcengine.fill_gaps）、
        # 字幕草稿的起点微调。可选模块，要 pip install -e ".[voice]"；不开时这两样都不做
        "enabled": "auto",
    },
    "subtitle": {
        # 字幕样式名 → 描边色（#RRGGBB）。按主播名自动选成员样式（标题里有「团播」用通用），审核界面里可以改。
        # 除「通用」外的名字也是审核页面「本场成员」和按键标人的名单
        "colors": {"通用": "#292929", "嘉然": "#E799B0", "贝拉": "#BD7D74", "乃琳": "#576690"},
        # 设置页「字幕配色」里每个样式能点的预设颜色（也能用取色器自己挑），选好的写进上面的 colors。
        # 只列有出处的颜色，不自己编；第一个就是上面的默认值
        "palette": {
            "通用": [{"color": "#292929", "note": "深灰（默认）"}, {"color": "#000000", "note": "黑"},
                     {"color": "#FF6A00", "note": "A-SOUL 橙"}],
            "嘉然": [{"color": "#E799B0", "note": "Aegisub 样式库里的（默认）"},
                     {"color": "#F07299", "note": "更艳"}],
            "贝拉": [{"color": "#BD7D74", "note": "Aegisub 样式库里的（默认）"},
                     {"color": "#DB7D74", "note": "偏橙"}],
            "乃琳": [{"color": "#576690", "note": "Aegisub 样式库里的（默认）"}],
        },
        # 每句说完后字幕多停几秒再消失。不压到下一句：
        # 下一句在这之前就开始的，直接接到下一句开头；多停以后离下一句不到 chain_gap 秒的也直接接上（不闪空白）。设置页第 5 步改
        "lead_out": 0.8,
        "chain_gap": 0.3,
        "lyrics": True,         # 唱歌段用歌词库里的歌词纠正字幕、行首加 ♪；歌词库是空的就什么都不做
        "lyrics_dir": "data/lyrics",  # 歌词库：自己放 .lrc 文件，文件名「歌手 - 歌名.lrc」
        # 声纹认出成员的句子按成员色描边（云端转写 + 声纹库才有成员），其余句子用候选的字幕样式
        "by_member": True,
        # 「其他」字幕：不是成员说的（游戏、影视里的角色、NPC、放的歌……）。声纹认不准的「待定」、审核页面标成「其他」的都用它，
        # 是成员的靠人工标回成员；没开声纹、没认过人的句子还是片段的字幕样式。
        # 描边色中性，字号是成员字幕的 other_scale 倍（"比任意成员的小一号"），位置和成员字幕一样在底部；by_member 关了也不用
        "other_color": "#606060",
        "other_scale": 0.85,
        # 字幕描边粗细：1080p 横屏、字号 90 时描边几像素（别的尺寸、「其他」小一号的按字号等比缩）。
        # 设置页第 5 步改（OUTLINES 那几档），2～16
        "outline": 6,
        # 字幕字体：字体编号（fonts.py，和封面同一套：
        # 「sys:系统字体的文件名」/「lib:字体文件夹 [cover] fonts 里的路径」，字体集接 #第几个），"" = [render] font（微软雅黑）加粗。
        # 设置页第 5 步选，列这台电脑装的能写中文的字体和字体文件夹里放的（可变字体不列：libass 只画默认那一档）
        "font": "",
        # 字幕字号：1080p 横屏时的像素，别的分辨率按短边等比缩；描边跟着字号等比变。设置页第 5 步改，40～160
        "size": 90,
        # 字幕往上抬画面高的百分之几：0 = 原来的位置（贴着底边），0～75。
        # 设置页第 5 步改全局；审核页面出片那一行「字幕位置」能给一条单独调（候选的 sub_lift），说明文字、弹幕、SC 卡片的位置不跟着动
        "lift": 0,
        # 出片时顺手出一份给人在 Aegisub 里改的字幕草稿 clips/<id>/draft.ass（subdraft.py；审核页面「字幕草稿」那一行也能一条条单独出）
        "draft": True,
        # 没单独选过的候选的草稿从哪来（一条条选的存在候选的 draft_source）：review = 审核过的字幕（和成片里烧的一样，不送火山）；
        # asr = 按成片范围重新送云端识别一次（说话人编号在整段里一致，声纹认成员，按 B 站习惯重切、微调起止；不带审核页面改过的字），下面几项只管 asr
        "draft_source": "review",
        "draft_max_chars": 20,
        "draft_snap_start": 0.15,  # 起点吸到这么近的开口处（[vad] 模块开着才做）
        "draft_snap_end": 0.0,     # 终点吸附、出点后延、短间隙连接：参考字幕审完前先关着（见 subdraft.adjust_timing）
        "draft_lead_out": 0.0,
        "draft_chain_gap": 0.0,
    },
    "cover": {
        "width": 1920,
        "height": 1080,
        "font_file": "C:/Windows/Fonts/HarmonyOS_Sans_SC_Bold.ttf",
        # 封面字能选的字体：这台电脑装的能写中文的字体 + 这个文件夹里放的 .ttf / .otf / .ttc（不用安装，放进去点「刷新」）。
        # 每条在审核页面封面下面「字体」那里选（候选的 cover_typo），编辑器里每层字也能单独选；字体授权自己负责
        "fonts": "data/fonts",
        "sample_count": 24,
        "use_vlm": True,
        "vlm_model": "gemma4:e4b",
        # 叠在画面上、封面字下面的图（速度线、表情贴纸，PNG 带透明，素材自己准备）：
        # [{"file": "assets/cover/速度线.png", "x": 0.5, "y": 0.5, "w": 1.0, "opacity": 1.0}]，见 cover._overlays
        "overlays": [],
        # 封面样式的默认（cover.LAYOUTS）：""（大字：黄白两色大字在下面）/ "quote"（摞原话：几句原话一句一行摞在上面，白字 + 成员色描边）。
        # 每条在审核页面「② 标题与出片」封面字旁边单独选，和标题风格、选片风格分开
        "layout": "",
        # 大字样式的封面字默认用哪种写法（title.COVER_FORMS）：summary 概括（两三行讲清前因后果）/ key 关键原话 / retell 原话复述 / short 简短大字。
        # 几种起标题时一起起，审核页面封面字下面点一条换上；摞原话样式默认照旧用原话复述
        "text_form": "summary",
        # 背景压暗的全局默认（cover.GLOBAL_SHADES）：none 不压暗 / bottom 下面压暗 / top 上面压暗 / auto 按封面样式。默认不压暗：直播画面里人常在下半截，压暗下面等于把人压暗了。
        # 设置页「出片默认」改；每条在封面编辑器「压暗」里单独选，选「全局」就跟这里
        "shade": "none",
        # 表情库（stickers.py，审核页面左边「表情库」管）：封面编辑器里贴的表情、emoji、图片都在这，一个子文件夹一组，素材版权自己负责。
        # 成员名的组（乃琳 / 嘉然…，团播找 A-SOUL）是「摞原话」封面右下角自动贴的 Q 版表情，几张时每条固定挑一张，没有就不贴。见 cover.sticker_for
        "stickers": "data/stickers",
        "auto_sticker": True,  # 「摞原话」封面右下角自动贴成员表情；关了就不自动贴（封面编辑器里照样能自己贴）
    },
    "title": {
        "count": 5,  # forms 写 [] 时（不分写法）起几条
        # 标题写法：summary 概括 / retell 原话复述 / key 关键原话 / short 简短，一次一起起、每种 per_form 条，
        # 审核页面每条标着是哪种、按这里的顺序排。写 [] = 不分写法，照原来起 count 条
        "forms": ["summary", "retell", "key", "short"],
        "per_form": 2,
        # 没点别的就投哪种写法的第一条（设置页第 7 步「出片默认」改；全局的，审核页面没选过标题的片段跟着变）
        "default_form": "summary",
        "samples_file": "assets/title_samples.txt",
        # 自己添加的违禁词（每行一个，明文）；
        "banned_file": "data/banned_words.txt",
        # 标题 / 封面字 / 简介含违禁词时让模型换个说法重来，最多问这么多轮；还是凑不出一条干净的标题就停下让人起
        "banned_rounds": 10,
        "check": True,  # 起完标题再让 llm.check 查一遍有没有歪曲事实（只在审核界面提示）
        # 默认不写：标题依据照样生成、
        # 简介里照样留「直播：日期 直播间《标题》」那行
        "desc_source": False,
        # members 本场成员的主页（「@嘉然今天吃什么 https://space.bilibili.com/672328094」一行一个）。起标题时按它拼，已经起过的不变；
        "desc_parts": ["live", "members"],
    },
    "prompts": {"highlight": "", "title": "", "check": "", "correct": "", "topics": ""},
    # 内置 纯良温和 / 搞笑幽默 / 凸显感情 / 吸睛引流；
    "style": {
        "default": "纯良温和",  # 默认用哪个；处理录播、起标题时还能临时换
        "dir": "data/styles",   # 本机自定义的风格
    },
    # AI 修正（可选）：让大模型改转写里的错字、补漏字，保留口语（重复、改口、半句话），存成 transcript_ai.json，
    # 定位和起标题时当"增强版原文"参考，审核界面里逐句显示、可以一键采用。不改 transcript.json，也不直接上字幕
    "correct": {
        "enabled": False,
        "batch_lines": 60,     # 一次送多少句
        "context_lines": 8,    # 每批前面再给几句上文（只看不改）
        # 常见的识别错误（"错 → 对（说明）"），写进提示词让模型认得出；只是提示，不做替换，改不改照样过读音检查（plausible）。
        "known_errors": ["小人 → 小然（嘉然自称「我们小然」）", "奶宝 → 乃宝（叫乃琳）", "坨坨 → 驼驼（圈内词）"],
        # 审核页面转写栏「AI 校对…」（proof.py：人点了才跑，只看指定的那几句，和上面 enabled 无关）一次最多送多少句
        "proof_max_lines": 400,
    },
    # 话题时间线（asoul-cut topics）：按时间把转写分成一个个话题，带摘要和回扣（callback）
    "topics": {
        # 定位前先分话题（离线 prepare / 实时 follow 都是），定位时每个窗口附上话题和回扣、候选起止对齐话题边界，
        # 起标题时告诉模型片段回扣了前面什么梗。关掉就和以前一样
        "enabled": True,
        "snap_sec": 20,        # 候选起点在话题开头之后不到这么多秒，就往前补到话题开头（补上开场和铺垫）
        "block_sec": 300,      # 每次往后读多少秒的转写（实时模式每转写完这么多问一次）
        "confirm_sec": 60,     # 新话题持续这么久才算前一个话题结束（聊两句又绕回去时不来回跳）
        "max_open_lines": 400,  # 还没结束的话题太长时只给开头和最近的这么多行
    },
    # 提示词里当背景知识带上（不进 AI 修正、不进转写热词）。
    "lore": {
        "enabled": True,
        "file": "assets/lore.txt",  # 本地的那份（随发布包带；只给自己用的也写这里）
        "warn_chars": 2000,          # 现在每次全部带上，超过这么多字提示一次（多了挤占上下文、多花钱；以后改成按相关度挑）
    },
    "review": {
        "host": "127.0.0.1",
        "port": 8765,
        # 同一房间的下一个录播文件在上一个结束后这么多秒内开始，就算同一场直播（断流重连、录播姬分段），审核界面里合成一条。
        "merge_gap_sec": 300,
        # 上面的间隔以内、标题变了的前后两个文件：接收端收到过「下播」，或者空了这么多秒以上，就算换了一场（0 = 只看下播）；
        "title_split_gap_sec": 180,
    },
    "hook": {
        # 录播姬 Webhook V2 填 http://<host>:<port>/bililive
        "host": "127.0.0.1",
        "port": 8766,
        # 录播姬的工作目录：Webhook 只给相对路径，要靠它拼出完整路径
        "recorder_dir": "",
        # 只跟随这些房间号；空 = 录播姬录的房间全跟
        "rooms": [],
        # 收不到「文件写完」通知时，多少秒没有新数据视为录制结束
        "idle_sec": 60,
        # 同时最多跟几个录播文件（同一场断流重连、几个房间同时开播）；本地转写（asr.backend 是本地模型、
        # 或者 asr.volcengine.fallback 用本地兜底）时显存只够一个，不管这里填几都只跑一个
        "max_jobs": 3,
        # 跟直播时每隔几秒问一次 B 站直播间信息（公开接口，不用登录）：没断流改了标题 / 分区时记下来（roomlog），0 = 不问
    },
    # 看直播服务（asoul-cut watch，见 src/asoul_cut/watch/）：在切片工具里看正在录的直播、选最近录的文件往回看，
    # 不从 B 站再拉一份流，追着读录播目录里正在写的文件。左边导航「看直播」点了才起来，单独一个命令行窗口，关掉它 = 停止
    "watch": {
        "host": "127.0.0.1",
        "port": 8772,          # 看直播页面和接口
        "idle_min": 0,         # 没有页面开着、也没在放这么多分钟就自己退出（0 = 不自己退，关窗口才停）
    },
    # listen 填 "0.0.0.0" 三个都听局域网
    # （以后放服务器、手机打开也是这条路），别的设备要先输访问密码（asoul-cut web password 设）；没设访问密码时别的设备一律打不开
    "web": {
        "listen": "",           # 空 = 各自的 host（默认 127.0.0.1）；填了就是 review / recorder / watch 三个的 host（接收端不跟着变）
        "trust_local": True,    # 这台电脑自己打开不用输密码；放服务器、前面有反向代理（请求都从 127.0.0.1 来）时改 false
        "session_days": 30,     # 输过一次访问密码，这个浏览器多少天内不用再输（改密码后都要重输）
        "auth_file": "data/web_auth.json",
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


LLM_TASKS = ("highlight", "title", "cover", "check", "correct", "topics", "proof")


def apply_overrides(cfg: dict, llm: str = "") -> dict:
    """命令行临时换模型。llm："deepseek"（定位和标题都换）或 "title=glm,highlight=deepseek"。"""
    for part in filter(None, (x.strip() for x in llm.split(","))):
        task, _, name = part.rpartition("=")
        if task and task not in LLM_TASKS:
            raise SystemExit(f"--llm 里的 {task} 不对，可选：{'、'.join(LLM_TASKS)}")
        if name not in cfg["models"]:
            raise SystemExit(f"没有叫 {name} 的模型，可选：{'、'.join(cfg['models'])}")
        for t in [task] if task else ("highlight", "title"):
            cfg["llm"][t] = name
    return cfg


def load_config(path: str | Path | None = None) -> dict:
    """命令行的 --llm 通过环境变量 ASOUL_LLM 传进来，录播姬接收端开的 follow 子进程也照样生效。"""
    import os

    cfg_path = Path(path) if path else ROOT / "config.toml"
    cfg = copy.deepcopy(DEFAULTS)
    if cfg_path.exists():
        with open(cfg_path, "rb") as f:
            cfg = _merge(cfg, tomllib.load(f))
    listen = str(cfg["web"].get("listen") or "").strip()
    if listen:
        for k in ("review", "watch"):
            cfg[k]["host"] = listen
    cfg["_config_path"] = str(Path(path).resolve()) if path else ""  # 设置页面改配置时写回这个文件（空 = 根目录的 config.toml）
    return apply_overrides(cfg, os.environ.get("ASOUL_LLM", ""))


def _local_secrets(path: str | Path | None = None) -> dict:
    import os

    p = Path(path) if path else ROOT / "secrets.toml"
    sec: dict = {}
    if p.exists():
        with open(p, "rb") as f:
            sec = tomllib.load(f)
    for k, v in os.environ.items():
        if k.endswith("_API_KEY") and v:
            one = sec.setdefault(k[: -len("_API_KEY")].lower(), {})
            one["api_key"] = one.get("api_key") or v  # 文件里填了用文件的；模板里留空的 "" 不算填了
    return sec


def _filled(sec: dict | None) -> bool:
    return bool(sec) and any(v for k, v in sec.items() if k not in ("base_url", "region", "host"))


def secret_section(cfg: dict | None, name: str, path: str | Path | None = None) -> tuple[dict, str]:
    """某一家的密钥（secrets.toml 里的一节 / 环境变量）和来源（"local"，没有是 ""）。"""
    sec = _local_secrets(path).get(name) or {}
    return (dict(sec), "local") if _filled(sec) else ({}, "")


def load_secrets(path: str | Path | None = None, cfg: dict | None = None) -> dict:
    """各家 API 密钥：项目根目录的 secrets.toml（不进 git，模板 secrets.example.toml），
    也可以用环境变量，如 VOLCENGINE_API_KEY 对应 [volcengine] api_key。"""
    return _local_secrets(path)


def resolve_path(p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else ROOT / p


def bypass_proxy(url: str) -> bool:
    """本机 / 局域网的地址不走系统代理：httpx 调用传 trust_env=not bypass_proxy(url)。

    httpx 在 Windows 上会读系统代理设置，却不认里面「本地地址不使用代理」那张例外表：开着 Clash 这类代理时
    连 127.0.0.1 也绕到代理那里，对面没在跑时代理回一个空的 502，而不是「连不上」。"""
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(url if "://" in url else f"http://{url}").hostname or "").lower()
    if host in ("", "localhost") or "." not in host and ":" not in host:  # 没有点的机器名，Windows 例外表的 <local>
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host.endswith(".localhost")
    return ip.is_loopback or ip.is_private or ip.is_link_local


def installed(*modules: str) -> bool:
    """可选模块的 Python 依赖装了没有（只查找、不导入：torch 这类导入一次要好几秒）。"""
    from importlib.util import find_spec

    try:
        return all(find_spec(m) is not None for m in modules)
    except (ImportError, ValueError):  # 查 a.b 时 a 没装
        return False
