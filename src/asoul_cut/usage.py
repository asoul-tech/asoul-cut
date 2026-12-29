"""模型调用记账和任务性能：每次调云端 / 本地模型记一条用量，按标价估算费用（人民币）；处理录播 / 出片 / 跟直播每做完一个
记一条耗时和资源占用。都只存在这台电脑上，运行状态页看汇总。

- 记什么：时间、环节（定位 / 起标题 / 转写……）、提供方、模型、输入 / 输出 token（转写是音频秒数）、估算费用、属于哪场录播 / 哪条候选、
  用的风格。本地模型（Ollama、本地转写）照记用量，费用 0。
- 存哪：data/usage.db（SQLite，[usage] db 可改；测试用环境变量 ASOUL_USAGE_DB 换到临时目录）。录播姬接收端开的 follow 子进程
  也写同一个库，SQLite 自己管多进程。**记账失败只打一行提示，不影响干活**。
- 属于哪场：Meter 建的时候记下当时的范围（scope），在线程池里调用也能对上；范围由 @scoped 装饰的入口函数设
  （第一个参数是录播、第二个参数是候选或候选编号，style= 参数是临时换的风格），见 pipeline.prepare / finish_clip、title.generate 等。
- 价格：PRICES 是内置的标价（PRICES_CHECKED 那天查的官网），config 的 [usage.prices] 可以按「提供方/模型」整条覆盖。
  只按标价估算：免费额度、资源包、上下文缓存的折扣都不扣，页面上写明「估算」。查不到价的模型费用记成空（页面显示「价格未知」）。
- 任务性能（task / timed）：耗时、处理的媒体时长、各步用时、本进程 / 整机 CPU、内存峰值、N 卡占用（sysinfo.TaskWatch）、
  用的模型和后端、这个任务花了多少钱；电脑配置（sysinfo.specs）一起记。不记用户名、计算机名、路径（出错信息里的路径换掉）。
"""

from __future__ import annotations

import functools
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlparse

from .config import resolve_path

# ---------- 价格（内置标价，查询日期见 PRICES_CHECKED） ----------

PRICES_CHECKED = "2026-11-01"
PRICE_SOURCES = [
    ("阿里百炼 模型价格", "https://help.aliyun.com/zh/model-studio/model-pricing"),
    ("阿里百炼 国际站（美元价，对照用）", "https://www.alibabacloud.com/help/en/model-studio/model-pricing"),
    ("火山引擎 豆包语音 计费说明（页面更新 2026-09-29）", "https://docs.volcengine.com/docs/6561/1359370"),
]
# 键是「提供方/模型」。大模型：元 / 百万 token，in 输入、out 输出；有 idle_in / idle_out 的分忙闲时（北京时间 22:00～次日 8:00 是闲时）。
# 阿里百炼同一个模型不同地域价格不同：cn = 华北2（北京），intl = 新加坡（国际），help.aliyun.com 上国际站的价也写成人民币。
# 转写：hour = 元 / 小时音频（后付费价，资源包更便宜，这里不算）。
# 没列的（例如火山 2.0 极速版 volc.seedasr.auc_turbo：计费页只写了「录音文件识别模型 2.0」一个价，没分标准版 / 极速版）记成价格未知。
PRICES: dict[str, dict] = {
    "aliyun/deepseek-v4.1-flash": {"cn": {"in": 2, "out": 8, "idle_in": 1, "idle_out": 4},
                                   "intl": {"in": 2.188, "out": 8.75, "idle_in": 1.094, "idle_out": 4.375}},
    "aliyun/kimi-k3": {"cn": {"in": 20, "out": 100}, "intl": {"in": 21.875, "out": 109.376}},
    "aliyun/glm-5.2": {"cn": {"in": 8, "out": 28}, "intl": {"in": 10.492, "out": 32.974}},
    "aliyun/qwen3.8-flash": {"cn": {"in": 0.8, "out": 2.7}, "intl": {"in": 1.094, "out": 3.427}},
    "aliyun/qwen3.8-max": {"cn": {"in": 12, "out": 36}, "intl": {"in": 14.988, "out": 44.965}},
    "aliyun/qwen3.7-plus": {"cn": {"in": 2, "out": 8}, "intl": {"in": 2.998, "out": 11.991}},  # 原价（≤256K 档、不思考；限时折扣没算）
    "volcengine/volc.seedasr.auc": {"hour": 0.8},        # 豆包录音文件识别模型 2.0（默认）
    "volcengine/volc.bigasr.auc": {"hour": 2.3},         # 1.0 标准版（历史模型）
    "volcengine/volc.bigasr.auc_turbo": {"hour": 4.5},   # 1.0 极速版（历史模型）
}
REGIONS = {"cn": "北京", "intl": "新加坡"}
IDLE = (22, 8)  # 忙闲时分界（北京时间）：22 点到次日 8 点是闲时

STAGES = {"highlight": "AI 定位", "title": "起标题", "cover": "挑封面", "check": "歪曲检查", "correct": "AI 修正", "proof": "AI 校对",
          "topics": "话题时间线", "transcribe": "转写", "draft": "字幕草稿"}
PROVIDERS = {"aliyun": "阿里百炼", "volcengine": "火山引擎", "ollama": "本地 Ollama", "local": "本地转写",
             "deepseek": "DeepSeek", "stepfun": "阶跃星辰"}


def region_of(cfg: dict, base_url: str) -> str:
    """阿里百炼按哪个地域的价算：[usage] region 写了就用它；否则按地址猜——dashscope.aliyuncs.com、cn-beijing 的工作空间地址是北京，
    其余（dashscope-intl、ap-southeast-1、美国、香港……）按新加坡（国际）价，宁可估高一点。"""
    r = (cfg.get("usage") or {}).get("region") or ""
    if r in REGIONS:
        return r
    host = (urlparse(base_url).hostname or "").lower()
    return "cn" if host == "dashscope.aliyuncs.com" or "cn-beijing" in host else "intl"


def price_of(cfg: dict | None, provider: str, model: str, region: str = "") -> tuple[dict | None, str]:
    """（这一条的单价, 说明）。config 的 [usage.prices."提供方/模型"] 整条覆盖内置的；查不到是 (None, "")。"""
    key = f"{provider}/{model}"
    over = ((cfg or {}).get("usage") or {}).get("prices") or {}
    entry = over.get(key, PRICES.get(key))
    if not isinstance(entry, dict):
        return None, ""
    note = "自定价格" if key in over else ""
    if any(k in entry for k in REGIONS):
        r = region if region in entry else ("intl" if "intl" in entry else next(k for k in REGIONS if k in entry))
        entry, note = entry[r], "·".join(x for x in (note, REGIONS[r] + "价") if x)
    return entry, note


def is_idle(t: float) -> bool:
    h = time.gmtime(t + 8 * 3600).tm_hour  # 北京时间
    return h >= IDLE[0] or h < IDLE[1]


def cost_of(entry: dict, t: float, input_tokens: int = 0, output_tokens: int = 0, audio_sec: float = 0) -> tuple[float, str]:
    """按单价算一条的费用（元）和忙闲时说明。"""
    if "hour" in entry:
        return audio_sec / 3600 * float(entry["hour"]), ""
    idle = "idle_in" in entry and is_idle(t)
    pin = float(entry["idle_in" if idle else "in"])
    pout = float(entry.get("idle_out" if idle else "out", entry.get("out", 0)))
    return (input_tokens * pin + output_tokens * pout) / 1e6, ("闲时" if idle else "忙时" if "idle_in" in entry else "")


def price_table(cfg: dict) -> list[dict]:
    """运行状态页「价格表」：内置的 + config 里加的，每条一行。"""
    over = (cfg.get("usage") or {}).get("prices") or {}
    out = []
    for key in list(PRICES) + [k for k in over if k not in PRICES]:
        prov, _, model = key.partition("/")
        entry = over.get(key, PRICES.get(key))
        if not isinstance(entry, dict):
            continue
        parts = entry.items() if any(k in entry for k in REGIONS) else [("", entry)]
        for r, e in parts:
            if not isinstance(e, dict):
                continue
            if "hour" in e:
                text = f"{e['hour']:g} 元 / 小时音频"
            else:
                text = f"输入 {e.get('in', 0):g} · 输出 {e.get('out', 0):g} 元 / 百万 token"
                if "idle_in" in e:
                    text += f"（闲时 {e['idle_in']:g} · {e.get('idle_out', e.get('out', 0)):g}）"
            out.append({"provider": prov, "provider_name": PROVIDERS.get(prov, prov), "model": model,
                        "region": REGIONS.get(r, ""), "text": text, "custom": key in over})
    return out


# ---------- 属于哪场录播 / 哪条候选 ----------

_scope: ContextVar[dict] = ContextVar("asoul_usage_scope", default={})


def current() -> dict:
    return dict(_scope.get())


def _rec_label(rec) -> str:
    try:
        info = rec.meta.get("record_info") or {}
    except Exception:  # noqa: BLE001 — 只是起个好认的名字
        info = {}
    return " ".join(x for x in (info.get("name"), info.get("title")) if x)


def _rec_style(rec, style: str | None = None) -> str:
    """这场录播用的风格（style 给了就是临时换的那个；"" = 设置里的默认）。拿不到返回空。"""
    try:
        from . import styles

        if style:
            return style
        return styles.default_ref(rec.cfg) if style == "" else styles.of_rec(rec)
    except Exception:  # noqa: BLE001 — 只是记一下
        return ""


def _scope_of(rec, cand=None, style: str | None = None) -> dict:
    cur = _scope.get()
    rid = getattr(rec, "id", None) or (rec if isinstance(rec, str) else None)
    if not rid:
        return dict(cur)
    cid = cand.get("id") if isinstance(cand, dict) else cand if isinstance(cand, str) else ""
    same = cur.get("rec") == rid
    if not cid and same:
        cid = cur.get("cand", "")
    label = cur.get("label", "") if same else (_rec_label(rec) if not isinstance(rec, str) else "")
    if style is None and same and cur.get("style"):
        st = cur["style"]
    else:
        st = _rec_style(rec, style) if not isinstance(rec, str) else (style or "")
    return {"rec": rid, "cand": cid or "", "label": label, "style": st}


@contextmanager
def scope(rec, cand=None, style: str | None = None):
    """with usage.scope(rec, c): 里面调模型记成这场录播（这条候选）的。rec 是 Recording 或录播编号；style 是临时换的风格。"""
    token = _scope.set(_scope_of(rec, cand, style))
    try:
        yield
    finally:
        _scope.reset(token)


def scoped(fn):
    """装饰入口函数：第一个参数是录播、第二个参数（候选 dict 或候选编号）有的话也记上；里面调模型都算这场的。
    有 style= 参数的（起标题临时换风格、处理录播选的风格）按它记风格，不然是这场录播的风格。"""
    @functools.wraps(fn)
    def wrap(*args, **kw):
        rec = args[0] if args else kw.get("rec")
        cand = args[1] if len(args) > 1 else kw.get("c", kw.get("cid"))
        style = kw.get("style")
        with scope(rec, cand if isinstance(cand, (dict, str)) else None, style if isinstance(style, str) else None):
            return fn(*args, **kw)
    return wrap


# ---------- 本机账本（SQLite） ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL NOT NULL, day TEXT NOT NULL, stage TEXT, provider TEXT, model TEXT,
  local INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0, audio_sec REAL NOT NULL DEFAULT 0, cost REAL, note TEXT,
  rec TEXT, rec_label TEXT, cand TEXT, style TEXT);
CREATE INDEX IF NOT EXISTS calls_by_day ON calls (day);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, state TEXT, t_start REAL, t_end REAL,
  day TEXT, elapsed REAL, media_sec REAL, rec TEXT, rec_label TEXT, cand TEXT, style TEXT, cost REAL, info TEXT);
CREATE INDEX IF NOT EXISTS tasks_by_day ON tasks (day);
"""
_ready: set[str] = set()
_lock = threading.Lock()
_warned: set[str] = set()


def db_path(cfg: dict | None) -> Path:
    env = os.environ.get("ASOUL_USAGE_DB")
    if env:
        return Path(env)
    return resolve_path(((cfg or {}).get("usage") or {}).get("db") or "data/usage.db")


def _connect(cfg: dict | None) -> sqlite3.Connection:
    p = db_path(cfg)
    con = sqlite3.connect(str(p), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    key = str(p)
    if key not in _ready:
        with _lock:
            if key not in _ready:
                p.parent.mkdir(parents=True, exist_ok=True)
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(SCHEMA)
                _ready.add(key)
    return con


@contextmanager
def _db(cfg: dict | None):
    con = _connect(cfg)
    try:
        yield con
    finally:
        con.close()


def _warn(msg: str) -> None:
    """记账出错只提示一次（同样的错不刷屏）。"""
    if msg in _warned:
        return
    _warned.add(msg)
    print(f"记模型用量失败（不影响干活）：{msg}")


def record(cfg: dict | None, stage: str, provider: str, model: str, *, input_tokens: int = 0, output_tokens: int = 0,
           cached_tokens: int = 0, audio_sec: float = 0.0, local: bool = False, region: str = "",
           where: dict | None = None, t: float | None = None) -> dict | None:
    """记一条用量，返回记下的内容；出错返回 None（只提示，不抛异常）。"""
    try:
        t = time.time() if t is None else t
        if local:
            cost, note = 0.0, "本地"
        else:
            entry, note = price_of(cfg, provider, model, region)
            if entry is None:
                cost, note = None, "价格未知"
            else:
                cost, when = cost_of(entry, t, input_tokens, output_tokens, audio_sec)
                cost = round(cost, 6)
                note = "·".join(x for x in (note, when) if x)
        w = where if where is not None else current()
        row = {"t": round(t, 3), "day": time.strftime("%Y-%m-%d", time.localtime(t)), "stage": stage, "provider": provider,
               "model": model, "local": int(bool(local)), "input_tokens": int(input_tokens or 0),
               "output_tokens": int(output_tokens or 0), "cached_tokens": int(cached_tokens or 0),
               "audio_sec": round(float(audio_sec or 0), 3), "cost": cost, "note": note,
               "rec": w.get("rec", ""), "rec_label": w.get("label", ""), "cand": w.get("cand", ""),
               "style": w.get("style", "")}
        with _db(cfg) as con:
            row["id"] = con.execute(f"INSERT INTO calls ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                                    list(row.values())).lastrowid
        return row
    except Exception as e:  # noqa: BLE001 — 记账不能影响干活
        _warn(f"{type(e).__name__}: {e}")
        return None


class Meter:
    """一个模型客户端的计量器：make_llm、火山 Client 建好时挂上去，每调一次记一条。
    建的时候记下当时的范围（哪场录播 / 哪条候选）：之后在线程池里调用，ContextVar 带不过去，就用这份。"""

    def __init__(self, cfg: dict | None, stage: str, provider: str, model: str, region: str = "", local: bool = False):
        self.cfg, self.stage, self.provider, self.model, self.region, self.local = cfg, stage, provider, model, region, local
        self.scope = current()

    def _where(self) -> dict:
        cur = current()
        return cur if cur.get("rec") else self.scope

    def llm(self, input_tokens: int = 0, output_tokens: int = 0, cached_tokens: int = 0) -> dict | None:
        return record(self.cfg, self.stage, self.provider, self.model, input_tokens=input_tokens,
                      output_tokens=output_tokens, cached_tokens=cached_tokens, local=self.local, region=self.region,
                      where=self._where())

    def audio(self, sec: float) -> dict | None:
        return record(self.cfg, self.stage, self.provider, self.model, audio_sec=sec, local=self.local,
                      region=self.region, where=self._where())


# ---------- 汇总（运行状态页） ----------

_SUMS = ("COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens, "
         "COALESCE(SUM(audio_sec), 0) AS audio_sec, COALESCE(SUM(cost), 0) AS cost, "
         "COALESCE(SUM(cost IS NULL AND local = 0), 0) AS unpriced, MAX(t) AS last_t")


def _rows(con, sql: str, args=()) -> list[dict]:
    out = []
    for r in con.execute(sql, args):
        d = dict(r)
        if "cost" in d:
            d["cost"] = round(d["cost"] or 0, 4)
        if "audio_sec" in d:
            d["audio_sec"] = round(d["audio_sec"] or 0, 1)
        out.append(d)
    return out


def summary(cfg: dict, now: float | None = None, recent_days: int = 14) -> dict:
    """今天、本月的合计，本月按模型 / 按环节 / 按录播，最近几天每天的费用。读不了账本就返回 error。"""
    now = time.time() if now is None else now
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    month = today[:7]
    since = time.strftime("%Y-%m-%d", time.localtime(now - (recent_days - 1) * 86400))
    base = {"today_day": today, "month": month, "checked": PRICES_CHECKED, "sources": PRICE_SOURCES,
            "prices": price_table(cfg), "stages": STAGES, "providers": PROVIDERS,
            "note": "按各家标价估算：免费额度、资源包、上下文缓存的折扣都没扣，实际以账单为准。"}
    try:
        with _db(cfg) as con:
            tot = lambda where, args: _rows(con, f"SELECT {_SUMS} FROM calls WHERE {where}", args)[0]  # noqa: E731
            m = (month + "%",)
            out = {
                "today": tot("day = ?", (today,)), "month_total": tot("day LIKE ?", m),
                "by_model": _rows(con, f"SELECT provider, model, local, {_SUMS} FROM calls WHERE day LIKE ? "
                                       "GROUP BY provider, model, local ORDER BY cost DESC, calls DESC", m),
                "by_stage": _rows(con, f"SELECT stage, {_SUMS} FROM calls WHERE day LIKE ? GROUP BY stage "
                                       "ORDER BY cost DESC, calls DESC", m),
                "by_rec": _rows(con, f"SELECT rec, MAX(rec_label) AS label, COUNT(DISTINCT NULLIF(cand, '')) AS cands, {_SUMS} "
                                     "FROM calls WHERE day LIKE ? AND rec <> '' GROUP BY rec ORDER BY last_t DESC LIMIT 30", m),
                "by_day": _rows(con, "SELECT day, COUNT(*) AS calls, COALESCE(SUM(cost), 0) AS cost FROM calls "
                                     "WHERE day >= ? GROUP BY day ORDER BY day", (since,)),
                "first_t": con.execute("SELECT MIN(t) FROM calls").fetchone()[0],
            }
            out["tasks"] = [_task_view(dict(r)) for r in con.execute("SELECT * FROM tasks ORDER BY t_end DESC LIMIT 10")]
        days = [time.strftime("%Y-%m-%d", time.localtime(now - i * 86400)) for i in range(recent_days - 1, -1, -1)]
        have = {d["day"]: d for d in out["by_day"]}
        out["by_day"] = [have.get(d, {"day": d, "calls": 0, "cost": 0}) for d in days]
        out["kinds"] = KINDS
        return {**base, **out}
    except Exception as e:  # noqa: BLE001 — 账本坏了不挡状态页
        return {**base, "error": f"读不了用量记录（{db_path(cfg)}）：{e}"}



# ---------- 任务性能：处理录播 / 出片 / 跟直播每做完一个记一条 ----------

KINDS = {"prepare": "处理录播", "finish": "出片", "follow": "跟直播"}
_task: ContextVar = ContextVar("asoul_usage_task", default=None)
# 出错信息里的路径（Windows 盘符 / 共享路径、常见的 Unix 目录）换掉；再把用户名、计算机名抹掉（路径里有空格时剩下的半截）
_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\[^\s\\]+\\|/(?:home|Users|mnt|media|opt|tmp|var|root|data|srv)/)[^\s'\"“”，。；：（）()]*")


def _clean_error(e: BaseException) -> str:
    """出错信息只留类型和第一行，路径换成「<路径>」，用户名、计算机名抹掉，最多 200 个字。"""
    import getpass
    import platform

    text = str(e).strip()
    msg = _PATH.sub("<路径>", text.splitlines()[0]) if text else ""
    for secret in {getpass.getuser(), platform.node()} - {""}:
        if len(secret) >= 2:
            msg = msg.replace(secret, "…")
    return (f"{type(e).__name__}: {msg}" if msg else type(e).__name__)[:200]


def backend_of(cfg: dict, kind: str) -> dict:
    """这个任务按配置用的后端：转写（服务 / 模型）、各环节的大模型、编码器（实际调到的模型看任务里的 models）。"""
    out: dict = {}
    try:
        stages: list[str] = []
        if kind in ("prepare", "follow"):
            a = cfg.get("asr") or {}
            b = a.get("backend", "")
            model = {"volcengine": (a.get("volcengine") or {}).get("resource_id"),
                     "qwen3": a.get("qwen3_live_model" if kind == "follow" else "qwen3_model"),
                     "funasr": a.get("model")}.get(b)
            out["asr"] = f"{b}/{model}" if model else b
            out["voiceprint"] = bool((cfg.get("voiceprint") or {}).get("enabled"))
            try:
                from .asr import vad as _vad

                out["vad"] = _vad.enabled(cfg)
            except Exception:  # noqa: BLE001
                out["vad"] = False
            stages = ["highlight"] + [s for s in ("topics", "correct") if (cfg.get(s) or {}).get("enabled")]
        elif kind == "finish":
            # 这次真出了片的，Task.finish 换成实际用的（render._encode 记的 note）；没出片（沿用老的）按设置、记下的检测结果算，不去试显卡
            from . import encoder

            out["codec"] = encoder.peek(cfg) or encoder.configured(cfg)
            stages = ["title", "check"] + (["cover"] if (cfg.get("cover") or {}).get("use_vlm") else [])
        if stages:
            from .llm import model_spec

            llm = {}
            for st in stages:
                name = (cfg.get("llm") or {}).get(st) or "local"
                try:
                    spec = model_spec(cfg, name)
                    llm[st] = f"{spec.get('provider') or 'ollama'}/{spec['model']}"
                except Exception:  # noqa: BLE001
                    llm[st] = name
            out["llm"] = llm
    except Exception:  # noqa: BLE001 — 只是记一下
        pass
    return out


class Task:
    """一个正在跑的任务（usage.task 建）：step() 开始下一步（记各步用时），info 里记版本之类的，media_sec = 处理了多长的录播 / 片段。"""

    def __init__(self, cfg: dict | None, kind: str, rec=None, cand=None, info: dict | None = None):
        from . import sysinfo

        self.cfg, self.kind = cfg, kind
        self.where = _scope_of(rec, cand) if rec is not None else current()
        self.t0 = time.time()
        self.media_sec: float | None = None
        self.info = dict(info or {})
        self.steps: list[list] = []
        self._step: tuple[str, float] | None = None
        self.skipped = False
        self.watch = sysinfo.TaskWatch().start()

    def step(self, name: str | None) -> None:
        now = time.time()
        if self._step:
            self.steps.append([self._step[0], round(now - self._step[1], 1)])
        self._step = (name, now) if name else None

    def _models(self, t1: float) -> tuple[list[dict], float | None]:
        """这个任务里调了哪些模型、花了多少（按账本里这场录播 / 这条候选、这段时间的记录算）。"""
        rid, cid = self.where.get("rec"), self.where.get("cand")
        if not rid:
            return [], None
        sql = ("SELECT provider, model, stage, local, COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
               "COALESCE(SUM(output_tokens), 0) AS output_tokens, COALESCE(SUM(audio_sec), 0) AS audio_sec, "
               "COALESCE(SUM(cost), 0) AS cost FROM calls WHERE rec = ? AND t >= ? AND t <= ?")
        args: list = [rid, self.t0 - 1, t1 + 1]
        if cid:
            sql += " AND cand = ?"
            args.append(cid)
        with _db(self.cfg) as con:
            rows = _rows(con, sql + " GROUP BY provider, model, stage, local ORDER BY cost DESC, calls DESC", args)
        return rows, round(sum(r["cost"] for r in rows), 6)

    def finish(self, err: BaseException | None = None) -> dict | None:
        res = self.watch.stop()
        if self.skipped:
            return None
        try:
            from . import sysinfo

            t1 = time.time()
            self.step(None)
            models, cost = self._models(t1)
            state = "done" if err is None else "stopped" if isinstance(err, (KeyboardInterrupt, SystemExit)) else "error"
            backend = backend_of(self.cfg or {}, self.kind)
            info = {**self.info, "steps": self.steps, "backend": backend, "models": models,
                    "res": res, "system": sysinfo.specs()}
            if info.get("codec"):  # 出片时实际用的编码器（显卡失败换了 CPU 的是 libx264，原因在 codec_fallback）
                backend["codec"] = info.pop("codec")
            if err is not None:
                info["error"] = _clean_error(err)
            w = self.where
            row = {"kind": self.kind, "state": state, "t_start": round(self.t0, 3),
                   "t_end": round(t1, 3), "day": time.strftime("%Y-%m-%d", time.localtime(t1)),
                   "elapsed": round(t1 - self.t0, 2),
                   "media_sec": round(float(self.media_sec), 2) if self.media_sec else None,
                   "rec": w.get("rec", ""), "rec_label": w.get("label", ""), "cand": w.get("cand", ""),
                   "style": w.get("style", ""), "cost": cost, "info": json.dumps(info, ensure_ascii=False)}
            with _db(self.cfg) as con:
                row["id"] = con.execute(f"INSERT INTO tasks ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                                        list(row.values())).lastrowid
            return row
        except Exception as e:  # noqa: BLE001 — 记不了不影响干活
            _warn(f"任务性能 {type(e).__name__}: {e}")
            return None


class _NoTask:
    """建不了任务记录时（出了怪错）给调用处的替身：什么都不记。"""
    media_sec = None

    def __init__(self):
        self.info: dict = {}

    def step(self, name) -> None:
        pass


@contextmanager
def task(cfg: dict | None, kind: str, rec=None, cand=None, **info):
    """with usage.task(cfg, "finish", rec, c) as tk: ……  做完（出错也算）记一条任务性能。
    tk.media_sec = 处理了多长的录播 / 片段；tk.step("渲染") 开始下一步；里面调到的函数可以 usage.step / note / skip。"""
    try:
        tk = Task(cfg, kind, rec, cand, info)
    except Exception as e:  # noqa: BLE001 — 记不了不影响干活
        _warn(f"任务性能 {type(e).__name__}: {e}")
        yield _NoTask()
        return
    token = _task.set(tk)
    where = _scope.set(tk.where) if rec is not None else None  # 里面调模型也记在这场录播（这条候选）名下
    err = None
    try:
        yield tk
    except BaseException as e:
        err = e
        raise
    finally:
        if where is not None:
            _scope.reset(where)
        _task.reset(token)
        tk.finish(err)


def step(name: str) -> None:
    """当前任务开始下一步（没有任务就什么都不做）。"""
    t = _task.get()
    if t:
        t.step(name)


def note(**kw) -> None:
    """给当前任务记点别的（版本、是不是从头转写的……）。"""
    t = _task.get()
    if t:
        t.info.update(kw)


def skip() -> None:
    """当前任务其实什么都没做（直接返回了）：不记。"""
    t = _task.get()
    if t:
        t.skipped = True


def timed(kind: str, media=None):
    """装饰任务入口（第一个参数是录播，第二个是候选或候选编号）：做完记一条任务性能。dry_run=True 的不记；
    media(*args, **kw) 算处理了多长的录播 / 片段；返回的 dict 里有 state 也记上。"""
    def deco(fn):
        @functools.wraps(fn)
        def wrap(*args, **kw):
            if kw.get("dry_run"):
                return fn(*args, **kw)
            rec = args[0] if args else kw.get("rec")
            cand = args[1] if len(args) > 1 else kw.get("c", kw.get("cid"))
            with task(getattr(rec, "cfg", None), kind, rec, cand if isinstance(cand, (dict, str)) else None) as tk:
                if media is not None:
                    try:
                        tk.media_sec = media(*args, **kw)
                    except Exception:  # noqa: BLE001
                        pass
                out = fn(*args, **kw)
                if isinstance(out, dict) and isinstance(out.get("state"), str):
                    tk.info["result"] = out["state"]
                return out
        return wrap
    return deco


def _task_view(r: dict) -> dict:
    """运行状态页「最近的任务」：一条任务的要点。"""
    try:
        info = json.loads(r.get("info") or "{}")
    except ValueError:
        info = {}
    res = info.get("res") or {}
    return {"kind": r["kind"], "kind_name": KINDS.get(r["kind"], r["kind"]), "state": r["state"], "t_end": r["t_end"],
            "elapsed": r["elapsed"], "media_sec": r["media_sec"], "rec": r["rec"], "rec_label": r["rec_label"],
            "cand": r["cand"], "cost": r["cost"], "steps": info.get("steps") or [], "result": info.get("result"),
            "error": info.get("error"), "version": info.get("version"),
            "res": {k: res.get(k) for k in ("proc_cpu", "sys_cpu", "sys_cpu_max", "proc_mem_mb", "gpu_util", "gpu_mem_mb")}}
