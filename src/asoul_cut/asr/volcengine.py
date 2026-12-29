"""火山引擎后端：豆包语音「录音文件识别」，自带说话人分离。

- 默认 2.0 标准版（资源 ID volc.seedasr.auc，0.8 元/小时）：/submit 提交、同一个 Request-Id 轮询 /query，
  5 分钟音频约 30 秒，66 分钟整场按 10 分钟一块 3 路并发约 2.6 分钟。
- 1.0 极速版（volc.bigasr.auc_turbo，4.5 元/小时）一次请求出结果，5 分钟约 8 秒、66 分钟一次送 55 秒；
  加上补漏段后准确率不如 2.0（10-04 片段字召回 92.1% 对 92.8%）。2.0 极速版（volc.seedasr.auc_turbo）这个账号没开通。
- 音频 base64 放进请求体（不用公网 URL），送 ogg/opus 32kbps：66 分钟约 16 MB。
- 返回句子（utterances）+ 逐字时间戳（words，不带标点），每句带说话人编号（additions.speaker）。
  **编号只在一次请求内有效**：分块送时每块重新从 1 编，这里写成「块起点秒:编号」，之后靠声纹统一认成员（voiceprint.py）。
- 热词：固定热词 + 弹幕动态热词（hotwords.py），放进 corpus.context 的 hotwords；上一块的末尾作为对话上下文
  （context_type=dialog_ctx），帮它接上话题。
- **会随机漏掉一整段话**：同一段 3 分钟音频原样送 6 次，5 次漏掉中间同一处约 15 秒的对话，
  只有 1 次完整；换个起点就没事。所以每次识别后用本地 VAD 找「明显在说话却一个字都没有」的长空档
  （fill_gaps），把空档前后错开再送一次，补回来的句子插进去（可选的 [vad] 模块，不开就不补）。
- 送之前把轻声拉高（lift_quiet，够响的地方不动）：ASMR、耳语的场次原样送会漏一半的字，VAD 也听不出耳语，补漏段帮不上。
- 一句里两个字之间空出 2 秒以上就切开（SPLIT_GAP）：接口会把隔着几十秒道具声 / 安静的两截话并成一句。
一直失败时用 fallback 指定的本地后端转这一块（没有说话人；
  要装本地转写模块，默认不兜底）。
- **交上去的任务不重交**：标准版交一次就按音频时长收一次钱，原来轮询 timeout 秒还在「处理中」（20000001）
  就当失败、换个任务号重交，一块 3.4 小时的音频 1 小时里交了 7 次。现在交之前按（资源 ID、哪把 key、音频内容）把任务号记进
  data/volc_tasks/（TaskBook，几个进程共用），重试、重启跟直播、点「现在重试」都先问原来那个任务：还在跑就接着等，
  出结果了直接用，火山说没这个任务（45000092）/ 任务失败了才重交。为了认得出「同一段音频」，ogg 按 bitexact 编（同样的输入字节一样）。
- 一次请求最多 MAX_REQ_SEC 秒（recognize_audio 里在安静处切开、一段段送）：太长的一块火山要处理很久，一直等不到结果。
评测和接口细节见 tools/asr_bench/providers/volcengine.py 和 docs/转写与字幕改进方案.md。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np

from .. import media, outage, usage
from ..config import resolve_path, secret_section
from . import vad

SR = 16000
BASE = "https://openspeech.bytedance.com/api/v3/auc/bigmodel"
URL = f"{BASE}/recognize/flash"
OK = "20000000"
PENDING = {"20000001", "20000002"}  # 标准版：处理中 / 排队中
SILENT = "20000003"  # 静音音频：没识别出东西，不算失败
# 参数、鉴权类错误重试也没用，直接报错
FATAL = re.compile(r"^450000(0[0-9]|1[0-9]|30)$")
KEY_CODES = {"45000010", "45000030"}  # key 不对、资源没授权（控制台没开通）：算 key 类（outage），别的 FATAL 是请求本身的问题
NOT_FOUND = "45000092"  # 标准版 /query：没有这个任务号
TASK_DIR = "data/volc_tasks"  # 交上去的标准版任务（TaskBook），一个任务一个文件
TASK_KEEP_SEC = 2 * 86400     # 记了这么久还没拿到结果的不再问，当它没了
# 一次请求最多送这么多秒：再长的在 recognize_audio 里切开一段段送。
# 火山 10 分钟没处理完（5 分钟的块平常 30 秒），被当成失败重交了好几次
MAX_REQ_SEC = 1200
_PUNCT = set("，。！？、；：,.!?;:…~～")
_END = set("。！？!?…")
# 一句超过这么多字就在标点 / 停顿处切开（LLM 定位和字幕都用句子，太长不好用）
MAX_SENT = 40
# 句子里两个字之间空出这么多秒就切成两句：ASMR 场里接口会把隔着几十秒道具声的两截话并成一句（最长空 58 秒），
# 字幕会挂在屏幕上不走。正常直播里字间空过 2 秒的 1258 句里只有 4 句，都是本来就该断开的地方
SPLIT_GAP = 2.0
# 轻声拉高（config 的 asr.volcengine.normalize，lift_quiet）：局部音量低于 LIFT_TARGET_DB 的地方拉到它，最多拉高 LIFT_MAX_DB。
# 正常直播的局部音量 95% 以上在 −30 dB 之上（10-04 整场），ASMR 耳语段中位数 −49 dB
LIFT_TARGET_DB = -30.0
LIFT_MAX_DB = 30.0


def model_name(cfg: dict) -> str:
    return f"volcengine:{cfg['asr']['volcengine']['resource_id']}"


def lift_quiet(audio: np.ndarray) -> np.ndarray:
    """把轻声拉高再送识别：每 0.5 秒算一次 RMS，前后 5 秒内取第 90 百分位当局部音量，低于 LIFT_TARGET_DB 的拉到它
    （最多拉高 LIFT_MAX_DB），够响的地方一个样本都不动；拉高后超过 0.9 的样本软限幅。时长不变，字的时间戳不受影响。

    没见道具声被认成字。先试过 ffmpeg dynaudnorm（整段都动）：ASMR 一样好，但 10-04 评测片段（正常音量）字错误率
    9.0% → 9.9%、三次都更差，所以改成只动轻的地方。静音处的底噪也会被拉高，ASMR 场里没见因此多出乱字。"""
    f = SR // 2
    n = len(audio) // f
    if n == 0:
        return audio
    rms = 20 * np.log10(np.sqrt(np.mean(audio[: n * f].astype(np.float64).reshape(n, f) ** 2, axis=1)) + 1e-9)
    win = np.lib.stride_tricks.sliding_window_view(np.pad(rms, 10, mode="edge"), 21)
    gain_db = np.clip(LIFT_TARGET_DB - np.percentile(win, 90, axis=1), 0, LIFT_MAX_DB)
    if not gain_db.any():
        return audio
    # 增益按每 10 ms 插值，避免帧边界上突变出咔哒声
    hop = SR // 100
    steps = np.interp((np.arange(-(-len(audio) // hop)) + 0.5) * hop, (np.arange(n) + 0.5) * f, gain_db)
    y = audio * np.repeat(10 ** (steps / 20), hop)[: len(audio)].astype(np.float32)
    a = np.abs(y)
    over = a > 0.9
    y[over] = np.sign(y[over]) * (0.9 + 0.1 * np.tanh((a[over] - 0.9) / 0.1))
    return y


def encode_ogg(cfg: dict, audio: np.ndarray | None = None, wav: Path | None = None,
               t0: float = 0.0, dur: float | None = None) -> bytes:
    """16k float32 数组或 wav 文件的一段 → ogg/opus 32kbps 的字节（按配置先把轻声拉高）。"""
    ff = media.ffmpeg(cfg)
    if audio is None:
        cmd = [ff, "-v", "error", "-ss", f"{t0:.3f}", *(["-t", f"{dur:.3f}"] if dur else []), "-i", str(wav),
               "-ac", "1", "-ar", str(SR), "-f", "s16le", "pipe:1"]
        pcm = subprocess.run(cmd, capture_output=True, check=True).stdout
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if cfg["asr"]["volcengine"].get("normalize", True):
        audio = lift_quiet(audio)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    # bitexact：不加的话 ogg 的流序号每次随机，同一段音频编出来字节不一样，TaskBook 认不出「这段交过了」
    cmd = [ff, "-v", "error", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", "pipe:0",
           "-fflags", "+bitexact", "-flags:a", "+bitexact",
           "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1"]
    return subprocess.run(cmd, input=pcm, capture_output=True, check=True).stdout


def task_dir(cfg: dict) -> Path:
    return resolve_path(cfg.get("paths", {}).get("volc_tasks") or TASK_DIR)


class TaskBook:
    """交给标准版的任务号，按（资源 ID、哪把 key、音频内容）记：同一段音频再送（重试、跟直播重启、「现在重试」）先问原来那个任务，
    不重交（交一次收一次钱）。一个任务一个文件、写完换名，几个进程（跟直播的子进程、审核页面）同时用不用加锁；
    文件里只有任务号和时间，不放 key（文件名里的是哈希）。"""

    def __init__(self, root: Path, resource: str, key: str):
        self.root = root
        self.tag = hashlib.sha1(f"{resource}\n{key}".encode()).hexdigest()

    def digest(self, req: dict) -> str:
        return hashlib.sha1(f"{self.tag}\n{req['audio']['data']}".encode()).hexdigest()

    def get(self, d: str) -> str | None:
        p = self.root / f"{d}.json"
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - float(rec.get("t") or 0) > TASK_KEEP_SEC:
            self.drop(d)
            return None
        return rec.get("id") or None

    def put(self, d: str, rid: str) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            p = self.root / f"{d}.json"
            tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"id": rid, "t": time.time()}), encoding="utf-8")
            os.replace(tmp, p)
            now = time.time()
            for q in self.root.glob("*.json"):  # 顺手清掉早就过期的
                try:
                    if now - q.stat().st_mtime > TASK_KEEP_SEC:
                        q.unlink()
                except OSError:
                    pass
        except OSError:
            pass  # 记不下来照样识别（只是这一次重试时认不出来）

    def drop(self, d: str) -> None:
        try:
            (self.root / f"{d}.json").unlink()
        except OSError:
            pass


class ApiError(RuntimeError):
    """火山识别失败。kind 是 outage 的分类（money 没钱 / key 不对或没开通 / temp 连不上、服务出错；"" = 请求本身的问题）。"""

    provider = "volcengine"

    def __init__(self, msg: str, kind: str = "temp"):
        super().__init__(msg)
        self.kind = kind


class Client:
    def __init__(self, cfg: dict, log=print, stage: str = "transcribe"):
        """stage：记账用的环节（transcribe 转写 / draft 字幕草稿重新识别）。"""
        sec = secret_section(cfg, "volcengine")[0]
        v = cfg["asr"]["volcengine"]
        key = sec.get("api_key")
        if not key:
            raise SystemExit("没有火山引擎的 API key：写进项目根目录 secrets.toml 的 [volcengine] api_key，"
                             "或设环境变量 VOLCENGINE_API_KEY。"
                             "有 N 卡想用本地模型转写：config.toml 写 [asr] backend = \"qwen3\"（见 README「可选模块」）")
        self.key, self.v, self.log = key, v, log
        self.tasks = TaskBook(task_dir(cfg), v["resource_id"], key)  # 交上去的任务：重试先问它，不重交
        self.context = cfg["asr"].get("context", "")
        self.sent_sec = 0.0  # 累计送出的音频秒数（估费用）
        # 每次识别成功按音频时长记账（补漏段重送的也算，也收费）；建的时候记下属于哪场录播
        self.meter = usage.Meter(cfg, stage, "volcengine", v["resource_id"])

    def recognize(self, ogg: bytes, dur: float, hotwords: list[str], prev_text: str = "") -> dict:
        ctx: dict = {}
        if hotwords:
            ctx["hotwords"] = [{"word": w} for w in hotwords]
        dialog = [x for x in (self.context, prev_text[-200:]) if x]
        if dialog:
            ctx["context_type"] = "dialog_ctx"
            ctx["context_data"] = [{"text": x} for x in dialog]
        req = {
            "user": {"uid": "asoul-cut"},
            "audio": {"data": base64.b64encode(ogg).decode("ascii"), "format": "ogg"},
            "request": {
                "model_name": "bigmodel", "enable_itn": True, "enable_punc": True,
                "enable_ddc": False,  # 不做顺滑：语气词、重复都留着，字幕要逐字
                "enable_speaker_info": True, "show_utterances": True,
                **({"corpus": {"context": json.dumps(ctx, ensure_ascii=False)}} if ctx else {}),
            },
        }
        tries = self.v["retries"] + 1
        for i in range(tries):
            headers = {"X-Api-Key": self.key, "X-Api-Resource-Id": self.v["resource_id"],
                       "X-Api-Request-Id": str(uuid.uuid4()), "X-Api-Sequence": "-1"}
            try:
                resp = self._post(req, headers)
                code = resp.headers.get("X-Api-Status-Code", "")
                if resp.status_code == 200 and code == OK:
                    self._count(dur)
                    return resp.json()
                if code == SILENT:
                    self._count(dur)
                    return {}
                # 报错只带状态码、消息和 logid，不带请求头（里面有密钥）
                msg = resp.headers.get("X-Api-Message") or ""
                err = f"HTTP {resp.status_code}，状态码 {code}，{msg}，logid {resp.headers.get('X-Tt-Logid')}"
                if code in PENDING:  # 等了 timeout 秒火山还没处理完：任务还在跑，下次接着问它
                    again = "接着等同一个任务，不重新交" if getattr(self, "tasks", None) else "会重新交"
                    err = (f"火山 {self.v.get('timeout', 0) / 60:.0f} 分钟还没处理完（{'排队中' if code == '20000002' else '处理中'}，"
                           f"{again}），状态码 {code}，logid {resp.headers.get('X-Tt-Logid')}")
                kind = outage.classify(resp.status_code, code, msg)
                if kind == "money":  # 没钱了：重试也没用
                    raise ApiError(f"火山识别失败（余额不足 / 欠费，不重试）：{err}", kind="money")
                if FATAL.match(code) or resp.status_code in (401, 403):
                    key = code in KEY_CODES or resp.status_code in (401, 403) or kind == "key"
                    raise ApiError(f"火山识别失败（不重试）：{err}", kind="key" if key else "")
            except httpx.HTTPError as e:
                err = f"{type(e).__name__}: {e}"
            if i + 1 < tries:
                wait = min(60, 3 * 2 ** i)
                self.log(f"  火山识别失败，{wait}s 后重试（{i + 1}/{tries - 1}）：{err}")
                time.sleep(wait)
        raise ApiError(f"火山识别失败（重试 {tries - 1} 次）：{err}")

    def _count(self, dur: float) -> None:
        self.sent_sec += dur
        meter = getattr(self, "meter", None)  # 测试里有绕过 __init__ 建的
        if meter:
            meter.audio(dur)

    def _post(self, req: dict, headers: dict) -> httpx.Response:
        """极速版（资源 ID 以 _turbo 结尾）一次请求出结果；标准版先 /submit，再用同一个 Request-Id 轮询 /query。
        标准版同一段音频交过了（TaskBook 里有任务号）就不再交，先问原来那个：还在跑 / 一时问不到 → 原样返回，下次接着问；
        出结果了 → 用它；火山说没这个任务 / 任务失败了 → 才重新交。"""
        if self.v["resource_id"].endswith("_turbo"):
            return httpx.post(URL, json=req, headers=headers, timeout=self.v["timeout"])
        book: TaskBook | None = getattr(self, "tasks", None)
        d = book.digest(req) if book else ""
        rid = book.get(d) if book else None
        if rid:
            resp = self._poll({**headers, "X-Api-Request-Id": rid})
            code = resp.headers.get("X-Api-Status-Code")
            if resp.status_code != 200 or code in PENDING:
                return resp
            book.drop(d)
            if code in (OK, SILENT):
                return resp
            self.log(f"  这段音频之前交过，火山那边没有结果了（状态码 {code}），重新交一次")
        if book:  # 先记下再交：交的时候断了（超时、连接断开），下次先问这个任务号，火山收到了就不重交
            book.put(d, headers["X-Api-Request-Id"])
        resp = httpx.post(f"{BASE}/submit", json=req, headers=headers, timeout=120)
        if resp.status_code != 200 or resp.headers.get("X-Api-Status-Code") != OK:
            if book and resp.status_code == 200:  # 火山明确没收（参数不对、没钱……）：没有这个任务
                book.drop(d)
            return resp
        resp = self._poll(headers)
        if book and resp.status_code == 200 and resp.headers.get("X-Api-Status-Code") not in PENDING:
            book.drop(d)  # 出结果了 / 任务失败了：不用再问它
        return resp

    def _poll(self, headers: dict) -> httpx.Response:
        """每 2 秒问一次，出结果、出错或者等满 timeout 秒（还在处理中）就返回。"""
        deadline = time.time() + self.v["timeout"]
        while True:
            time.sleep(2)
            resp = httpx.post(f"{BASE}/query", json={}, headers=headers, timeout=60)
            if resp.headers.get("X-Api-Status-Code") not in PENDING or time.time() > deadline:
                return resp


def attach_punct(text: str, words: list[dict]) -> list[dict]:
    """逐字结果不带标点：按顺序把句子文本里的标点挂到前一个字后面，重切句子时要用。"""
    pos = 0
    for k, w in enumerate(words):
        idx = text.find(w["t"], pos)
        if idx < 0:
            continue
        if k > 0:
            p = "".join(c for c in text[pos:idx] if c in _PUNCT)
            words[k - 1]["t"] += p
        pos = idx + len(w["t"])
    if words:
        words[-1]["t"] += "".join(c for c in text[pos:] if c in _PUNCT)
    return words


def _join(words: list[dict]) -> str:
    """逐字结果拼回句子：英文单词之间补空格（「I'm right here」），中文直接连。"""
    out = ""
    for w in words:
        if out and out[-1].isascii() and out[-1].isalnum() and w["t"][:1].isascii() and w["t"][:1].isalnum():
            out += " "
        out += w["t"]
    return out


def _piece(sent: dict, ws: list[dict]) -> dict:
    return {**sent, "s": ws[0]["s"], "e": ws[-1]["e"], "t": _join(ws), "w": [[w["s"], w["e"], w["t"]] for w in ws]}


def _split_gaps(sent: dict, words: list[dict]) -> list[tuple[dict, list[dict]]]:
    """字间空出 SPLIT_GAP 秒以上的地方切开（没有长空档时原样返回）。"""
    cuts = [k + 1 for k in range(len(words) - 1) if words[k + 1]["s"] - words[k]["e"] > SPLIT_GAP]
    if not cuts:
        return [(sent, words)]
    groups = [words[a:b] for a, b in zip([0, *cuts], [*cuts, len(words)])]
    return [(_piece(sent, ws), ws) for ws in groups]


def _split_long(sent: dict, words: list[dict]) -> list[dict]:
    """超长句在句末标点、逗号或最长停顿处切开，时间取逐字时间戳。"""
    if len(sent["t"]) <= MAX_SENT or len(words) < 2:
        return [sent]
    n = len(words)

    def score(k):  # 在第 k 个字后面切的好坏：句末标点 > 逗号 > 停顿；离中点越近越好
        last = words[k]["t"][-1:]
        gap = words[k + 1]["s"] - words[k]["e"]
        return (3 if last in _END else 2 if last in _PUNCT else 0) + min(gap, 1.0) - abs(k - n / 2) / n

    k = max(range(1, n - 1), key=score) if n > 2 else 0
    parts = []
    for ws in (words[: k + 1], words[k + 1 :]):
        parts += _split_long(_piece(sent, ws), ws)
    return parts


def parse(raw: dict, offset: float, tag: str) -> list[dict]:
    """接口结果 → 转写句子 [{"s", "e", "t", "spk", "w": [[s, e, 字], ...]}]，时间加上 offset 换成整场的秒数。
    tag 加在说话人编号前面（块的起点秒），保证不同块的编号不混。"""
    out = []
    for u in (raw.get("result") or {}).get("utterances") or []:
        text = (u.get("text") or "").strip()
        if not text:
            continue
        spk = (u.get("additions") or {}).get("speaker")
        words = [{"s": round(w["start_time"] / 1000 + offset, 3), "e": round(w["end_time"] / 1000 + offset, 3),
                  "t": w["text"]} for w in u.get("words") or []
                 if w.get("start_time", -1) >= 0 and (w.get("text") or "").strip()]
        attach_punct(text, words)
        sent = {"s": round(u["start_time"] / 1000 + offset, 3), "e": round(u["end_time"] / 1000 + offset, 3),
                "t": text, "spk": f"{tag}:{spk}" if spk is not None else None,
                "w": [[w["s"], w["e"], w["t"]] for w in words]}
        for part, ws in _split_gaps(sent, words):
            out += _split_long(part, ws)
    return out


def fill_gaps(client: Client, cfg: dict, audio: np.ndarray, offset: float, segs: list[dict],
              hotwords: list[str], tag: str, log=print, left: list | None = None) -> list[dict]:
    """补漏段：本地 VAD 找「在说话却没字」的空档（vad.find_gaps），每处往前多带 15 秒（不行再试 35 秒）、
    往后多带 10 秒重新送一次，取落在空档里的句子补进去。笑声、音乐也会被 VAD 当成说话、重送也没字，
    最多补 gap_max 处，费用有限。left：补不回来的空档（整场的秒数）加进去。"""
    from .vad import REFILL_AFTER, REFILL_BEFORE, find_gaps

    v = cfg["asr"]["volcengine"]
    spans = [(w[0] - offset, w[1] - offset) for s in segs for w in (s.get("w") or [[s["s"], s["e"], ""]])]
    gaps = find_gaps(audio, spans, v["gap_min_sec"])
    if not gaps:
        return segs
    total = len(audio) / SR
    added = []
    for k, (g0, g1) in enumerate(gaps):
        ok = False
        for before in REFILL_BEFORE if k < v["gap_max"] else ():  # 超过 gap_max 处的不送，记成补不回来
            w0, w1 = max(0.0, g0 - before), min(total, g1 + REFILL_AFTER)
            piece = audio[int(w0 * SR) : int(w1 * SR)]
            try:
                got = parse(client.recognize(encode_ogg(cfg, audio=piece), w1 - w0, hotwords), offset + w0,
                            f"{tag}r{k}")
            except ApiError:
                break
            got = [x for x in got if g0 - 0.3 <= (x["s"] + x["e"]) / 2 - offset <= g1 + 0.3]
            if got:
                added += got
                ok = True
                break
        if not ok and left is not None:
            left.append([round(offset + g0, 2), round(offset + g1, 2)])
    log(f"  识别漏段 {len(gaps)} 处（共 {sum(b - a for a, b in gaps):.0f}s），补回 {len(added)} 句"
        f"{'（' + '、'.join(media.fmt_ts(offset + a) for a, _ in gaps[:6]) + '）' if gaps else ''}")
    return sorted(segs + added, key=lambda x: x["s"])


def recognize_audio(client: Client, cfg: dict, audio: np.ndarray, offset: float, hotwords: list[str], tag: str,
                    prev_text: str = "", log=print, left: list | None = None) -> list[dict]:
    """识别一段音频（16k float32，在整场里从 offset 秒开始）→ 句子，按配置补漏段。
    超过 MAX_REQ_SEC 秒的在安静处切成 offline_chunk_sec 左右的几段、一段段送（说话人编号每段各自独立，tag 用每段的起点）。"""
    if len(audio) > MAX_REQ_SEC * SR:
        step = min(float(cfg["asr"]["volcengine"].get("offline_chunk_sec") or 600), MAX_REQ_SEC / 1.3)
        pts = split_points(audio, step)
        log(f"  这一段 {len(audio) / SR / 60:.0f} 分钟，一次送太长：切成 {len(pts) - 1} 段一段段送")
        out: list[dict] = []
        for a, b in zip(pts, pts[1:]):
            t = offset + a / SR
            got = recognize_audio(client, cfg, audio[a:b], t, hotwords, f"{t:.0f}", prev_text, log, left)
            if got:
                prev_text = "".join(s["t"] for s in got)[-200:]
            out += got
        return out
    raw = client.recognize(encode_ogg(cfg, audio=audio), len(audio) / SR, hotwords, prev_text)
    segs = parse(raw, offset, tag)
    if cfg["asr"]["volcengine"].get("fill_gaps", True) and segs and vad.enabled(cfg, log):
        segs = fill_gaps(client, cfg, audio, offset, segs, hotwords, tag, log, left=left)
    return segs


class Transcriber:
    """实时模式按块调用：tr(audio, offset, hotwords) -> 句子。上一块的末尾自动作为下一块的对话上下文。"""

    uses_hotwords = True

    def __init__(self, cfg: dict, log=print, live: bool = False):
        self.cfg, self.log, self.live = cfg, log, live
        self.client = Client(cfg, log)
        self.prev_text = ""
        self.unheard: list[list[float]] = []  # 补漏也没补回来的空档（整场的秒数，fill_gaps 的 left）：跟直播 / 整场转写写进 transcript.json
        self._fallback = None
        self._lock = threading.Lock()  # 离线并发时几块同时失败，本地模型只加载一份、一次转一块
        log(f"  转写用火山引擎 {cfg['asr']['volcengine']['resource_id']}（云端）")

    def __call__(self, audio: np.ndarray, offset: float = 0.0, hotwords: list[str] | None = None) -> list[dict]:
        if len(audio) < SR // 2:
            return []
        from .. import hotwords as hw

        words = hotwords if hotwords is not None else hw.fixed(self.cfg)
        try:
            segs = recognize_audio(self.client, self.cfg, audio, offset, words, f"{offset:.0f}", self.prev_text,
                                   self.log, left=self.unheard)
        except ApiError as e:
            segs = self.fallback(audio, offset, e)
        if segs:
            self.prev_text = "".join(s["t"] for s in segs)[-200:]
        return segs

    def fallback(self, audio: np.ndarray, offset: float, err: Exception) -> list[dict]:
        name = self.cfg["asr"]["volcengine"].get("fallback")
        if not name:
            raise err
        from . import local_ready

        if not local_ready(name):
            self.log(f"  asr.volcengine.fallback = {name}，但没装本地转写模块，不能兜底")
            raise err
        self.log(f"  {err}；这一块改用本地 {name} 转写")
        kind = getattr(err, "kind", "")
        if kind in outage.KINDS:  # 兜底能接着转，但要让人知道火山出问题了（没有说话人分离、占显卡）
            outage.report(self.cfg, "volcengine", kind, str(err), log=self.log,
                          note=f"火山失败的那几块改用本地 {name} 转了（没有说话人分离，占显卡）")
        with self._lock:
            if self._fallback is None:
                from . import load_transcriber

                self._fallback = load_transcriber({**self.cfg, "asr": {**self.cfg["asr"], "backend": name}},
                                                  self.log, live=self.live)
            return self._fallback(audio, offset)

    def trim(self) -> None:
        if self._fallback is not None:
            self._fallback.trim()

    def close(self) -> None:
        if self._fallback is not None:
            self._fallback.close()
            self._fallback = None


def split_points(audio: np.ndarray, chunk_sec: float, search_sec: float = 10.0) -> list[int]:
    """整场切块的切点（样本下标）：每 chunk_sec 秒附近 ±search_sec 内找最安静的 100ms。"""
    win = SR // 10
    pts, pos, n = [0], 0, len(audio)
    while n - pos > chunk_sec * SR * 1.3:
        target = pos + int(chunk_sec * SR)
        lo, hi = target - int(search_sec * SR), min(n, target + int(search_sec * SR))
        c = np.concatenate([[0.0], np.cumsum(np.abs(audio[lo:hi]), dtype=np.float64)])
        pos = lo + int(np.argmin(c[win:] - c[:-win])) + win // 2
        pts.append(pos)
    pts.append(n)
    return pts


def transcribe(wav: Path | None, cfg: dict, log, events: list[dict] | None = None, audio: np.ndarray | None = None,
               ckpt: Path | None = None) -> list[dict]:
    """离线整场：按 offline_chunk_sec 在安静处切块，每块配上附近的弹幕热词，并发送出去。
    audio 给了就转它（16k float32，从第 0 秒开始；跟直播中重转已转完的那段用，retx.run_part），不读 wav。
    ckpt：转好的块存进这个文件（每块转完就存），中途失败（没钱、断网）再转时已经转好的块直接用，不再花钱。调用的人整场转完以后删掉它。"""
    from .. import hotwords as hw
    from .qwen3 import load_wav

    v = cfg["asr"]["volcengine"]
    audio = load_wav(wav) if audio is None else audio
    total = len(audio) / SR
    chunk = v["offline_chunk_sec"] or total
    pts = split_points(audio, chunk)
    blocks = [(a / SR, (b - a) / SR) for a, b in zip(pts, pts[1:])]
    tr = Transcriber(cfg, log)
    saved: dict = {}
    if ckpt is not None and ckpt.exists():
        try:
            saved = json.loads(ckpt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
    lock = threading.Lock()
    have = [b for b in blocks if f"{b[0]:.2f}/{b[1]:.2f}" in saved]
    log(f"  {total / 60:.1f} 分钟切成 {len(blocks)} 块，{v['workers']} 路并发"
        + (f"；上次转好的 {len(have)} 块直接用" if have else ""))
    t = time.time()
    done = [0.0]

    def one(blk):
        t0, dur = blk
        k = f"{t0:.2f}/{dur:.2f}"
        if k in saved:
            tr.unheard.extend(saved[k].get("unheard") or [])
            return saved[k]["segs"]
        words = hw.for_window(cfg, events, t0, t0 + dur)
        block = audio[int(t0 * SR) : int((t0 + dur) * SR)]
        try:
            segs = recognize_audio(tr.client, cfg, block, t0, words, f"{t0:.0f}", log=log, left=tr.unheard)
        except ApiError as e:
            segs = tr.fallback(block, t0, e)
        done[0] += dur
        log(f"  {done[0] / 60:5.1f}/{total / 60:.1f} 分钟  块 {media.fmt_ts(t0)} {len(segs)} 句，"
            f"热词 {len(words)} 个  {time.time() - t:.0f}s")
        if ckpt is not None:
            with lock:
                saved[k] = {"segs": segs, "unheard": [g for g in tr.unheard if t0 <= g[0] < t0 + dur]}
                try:
                    tmp = ckpt.with_suffix(".tmp")
                    tmp.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(ckpt)
                except OSError:
                    pass
        return segs

    try:
        with ThreadPoolExecutor(max_workers=v["workers"]) as ex:
            parts = list(ex.map(one, blocks))
    finally:
        tr.close()
    log(f"  送出音频 {tr.client.sent_sec / 3600:.2f} 小时")
    transcribe.unheard = sorted(tr.unheard)  # 补漏也没补回来的空档（run_transcribe 存进 transcript.json）
    return [s for p in parts for s in p]
