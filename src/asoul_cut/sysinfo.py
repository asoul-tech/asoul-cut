"""这台电脑的配置和资源占用（运行状态页「这台电脑」，看哪一步吃资源）。

- 只用标准库：Windows 用 ctypes 调系统接口（内存、CPU 时间）、winreg 读 CPU 型号和显卡名；Linux 读 /proc；
  N 卡用 `nvidia-smi --query-gpu` 查（只查询，不占显卡），没有 nvidia-smi 就不报显卡占用。发布包是嵌入式 Python，不加 psutil 这类依赖。
- 配置：CPU 型号、线程数（逻辑核）、内存、显卡型号和显存、系统版本、程序版本。不含用户名、计算机名、路径。
- 资源占用：后台线程每 [usage] sample_sec 秒（默认 30）采一次本进程 CPU / 内存、整机 CPU / 内存、显卡利用率 / 显存，
  在内存里留最近 24 小时，按「当时有没有任务在跑」（出片、处理录播、跟直播）分开算平均和峰值。
  本进程 = 审核页面 + 接收端这个进程；跟直播的 follow 子进程、ffmpeg 不算在里面，看整机的数。
- 任务性能（TaskWatch）：处理录播 / 出片 / 跟直播从开始到结束单独采一份（平均按首尾读数算、峰值按 5 秒一次的采样），
  记进 usage 的任务记录；跟直播是在 follow 子进程里采的，本进程就是那个子进程。
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque

KEEP_SEC = 24 * 3600


def _run(cmd: list[str], timeout: float = 5) -> str:
    """跑个查询命令拿输出（Windows 上不弹黑窗口）；出错返回空字符串。"""
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=flags,
                           encoding="utf-8", errors="replace")
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------- 配置 ----------

def _cpu_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    elif sys.platform.startswith("linux"):
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as f:
                for line in f:
                    if line.lower().startswith(("model name", "hardware")):
                        return line.split(":", 1)[1].strip()
        except OSError:
            pass
    elif sys.platform == "darwin":
        name = _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()
        if name:
            return name
    return platform.processor() or platform.machine()


def _memory() -> tuple[int, int] | None:
    """（总内存, 可用内存），字节。"""
    if sys.platform == "win32":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return int(st.ullTotalPhys), int(st.ullAvailPhys)
        return None
    if sys.platform.startswith("linux"):
        try:
            info = {}
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    info[k] = int(v.split()[0]) * 1024
            return info["MemTotal"], info.get("MemAvailable", info.get("MemFree", 0))
        except (OSError, KeyError, ValueError):
            return None
    if sys.platform == "darwin":
        total = _run(["sysctl", "-n", "hw.memsize"]).strip()
        return (int(total), 0) if total.isdigit() else None
    return None


def _nvidia() -> list[dict]:
    """N 卡：名字、显存（MB）、已用显存、利用率（%）。没有 nvidia-smi 返回空。"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    out = _run([exe, "--query-gpu=name,memory.total,memory.used,utilization.gpu", "--format=csv,noheader,nounits"])
    gpus = []
    for line in out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 4:
            continue
        num = lambda s: float(s) if re.fullmatch(r"\d+(\.\d+)?", s) else None  # noqa: E731 — [N/A] 之类的
        gpus.append({"name": parts[0], "memory_mb": num(parts[1]), "used_mb": num(parts[2]), "util": num(parts[3])})
    return gpus


def _display_adapters(driver: bool = False) -> list[dict]:
    """Windows 注册表里的显卡（A 卡、核显也有名字；显存只有部分驱动写了）。
    driver=True 时再带上驱动版本（encoder.py 换了驱动要重新试显卡编码）。"""
    if sys.platform != "win32":
        return []
    out = []
    try:
        import winreg

        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for i in range(64):
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, sub) as k:
                        name = str(winreg.QueryValueEx(k, "DriverDesc")[0]).strip()
                        mem = None
                        for v in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
                            try:
                                raw = winreg.QueryValueEx(k, v)[0]
                                mem = int.from_bytes(raw, "little") if isinstance(raw, bytes) else int(raw)
                                break
                            except (OSError, ValueError, TypeError):
                                continue
                        ver = ""
                        if driver:
                            try:
                                ver = str(winreg.QueryValueEx(k, "DriverVersion")[0]).strip()
                            except OSError:
                                pass
                except OSError:
                    continue
                if name and not re.search(r"Basic Display|Basic Render|Remote|Virtual|Parsec|Meta Virtual", name, re.I):
                    g = {"name": name, "memory_mb": round(mem / 2**20) if mem and mem > 0 else None}
                    if driver:
                        g["driver"] = ver
                    out.append(g)
    except OSError:
        return []
    seen, uniq = set(), []
    for g in out:
        if g["name"] not in seen:
            seen.add(g["name"])
            uniq.append(g)
    return uniq


def _os_name() -> str:
    if sys.platform == "win32":
        ver = platform.version()  # 10.0.26200
        build = int(ver.split(".")[-1]) if ver.split(".")[-1].isdigit() else 0
        rel = "11" if build >= 22000 else platform.release()
        return f"Windows {rel}（{ver}）"
    if sys.platform.startswith("linux"):
        try:
            with open("/etc/os-release", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return platform.platform(terse=True)


_SPECS: dict = {}
_SPECS_LOCK = threading.Lock()


def specs() -> dict:
    """这台电脑的配置（第一次算完缓存起来）。"""
    with _SPECS_LOCK:
        if not _SPECS:
            from .version import client_version

            mem = _memory()
            gpus = [{"name": g["name"], "memory_mb": g["memory_mb"]} for g in _nvidia()]
            names = {g["name"] for g in gpus}
            gpus += [g for g in _display_adapters() if not any(g["name"] in n or n in g["name"] for n in names)]
            _SPECS.update({
                "cpu": _cpu_name(), "threads": os.cpu_count() or 0,  # 逻辑核（线程）数
                "memory_gb": round(mem[0] / 2**30, 1) if mem else None,
                "gpus": gpus, "os": _os_name(), "arch": platform.machine(),
                "python": platform.python_version(), "version": client_version(),
            })
        return dict(_SPECS)


def short(sp: dict) -> str:
    """一行字的配置：「AMD Ryzen 7 9800X3D · 16 线程 · 47.1 GB · RTX 5070 Ti 16 GB」。"""
    tm = r"\((R|TM)\)|®|™"
    cpu = re.sub(r"\s+", " ", re.sub(tm + r"|CPU|Processor|\d+-Core", "", sp.get("cpu") or "")).strip()
    parts = [cpu, f"{sp.get('threads')} 线程" if sp.get("threads") else "",
             f"{sp['memory_gb']:g} GB" if sp.get("memory_gb") else ""]
    for g in sp.get("gpus") or []:
        name = re.sub(r"\s+", " ", re.sub(r"^(NVIDIA|AMD|Intel) (GeForce )?", "", re.sub(tm, "", g["name"]))).strip()
        mb = g.get("memory_mb")
        parts.append(name + ((f" {mb / 1024:.0f} GB" if mb >= 1024 else f" {mb:.0f} MB") if mb else ""))
    return " · ".join(x for x in parts if x)


# ---------- 资源占用 ----------

def _sys_times() -> tuple[float, float] | None:
    """（空闲时间, 总时间），单调累计，两次相减算整机 CPU 占用。"""
    if sys.platform == "win32":
        import ctypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]

        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        v = lambda ft: (ft.hi << 32) | ft.lo  # noqa: E731
        return float(v(idle)), float(v(kernel) + v(user))  # kernel 里包含了 idle
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/stat", encoding="utf-8") as f:
                nums = [float(x) for x in f.readline().split()[1:]]
            return nums[3] + (nums[4] if len(nums) > 4 else 0), sum(nums)
        except (OSError, ValueError, IndexError):
            return None
    return None


def _proc_rss() -> int | None:
    """本进程占的内存（字节）。"""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32")  # 自己的一份，设 argtypes 不影响别处用的 ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(pmc)
        if k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize)
        return None
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    try:
        import resource

        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(r) * (1 if sys.platform == "darwin" else 1024)
    except (ImportError, OSError, ValueError):
        return None


class Probe:
    """采一次样：CPU 占用要和上一次比，所以留着上一次的读数。"""

    def __init__(self):
        self.last: tuple[float, float, tuple[float, float] | None] | None = None

    def sample(self, gpu: bool = True) -> dict:
        wall, proc, st = time.monotonic(), time.process_time(), _sys_times()
        out: dict = {"t": round(time.time(), 1), "proc_cpu": None, "sys_cpu": None}
        if self.last:
            w0, p0, s0 = self.last
            dw = wall - w0
            if dw > 0.2:
                out["proc_cpu"] = round(min(100.0, max(0.0, (proc - p0) / dw / (os.cpu_count() or 1) * 100)), 1)
            if st and s0 and st[1] > s0[1]:
                out["sys_cpu"] = round(min(100.0, max(0.0, 100 * (1 - (st[0] - s0[0]) / (st[1] - s0[1])))), 1)
        self.last = (wall, proc, st)
        rss = _proc_rss()
        out["proc_mem_mb"] = round(rss / 2**20) if rss else None
        mem = _memory()
        if mem and mem[1]:
            out["sys_mem_pct"] = round(100 * (1 - mem[1] / mem[0]), 1)
            out["sys_mem_used_gb"] = round((mem[0] - mem[1]) / 2**30, 1)
        else:
            out["sys_mem_pct"] = out["sys_mem_used_gb"] = None
        out["gpus"] = [{"util": g["util"], "used_mb": g["used_mb"], "memory_mb": g["memory_mb"]} for g in _nvidia()] if gpu else []
        return out


def _agg(samples: list[dict]) -> dict | None:
    """一组样本的平均和峰值（显卡取第一张卡）。"""
    if not samples:
        return None

    def col(f):
        return [x for x in (f(s) for s in samples) if x is not None]

    out = {"n": len(samples), "since": samples[0]["t"], "until": samples[-1]["t"]}
    for name, f in (("proc_cpu", lambda s: s.get("proc_cpu")), ("sys_cpu", lambda s: s.get("sys_cpu")),
                    ("proc_mem_mb", lambda s: s.get("proc_mem_mb")), ("sys_mem_pct", lambda s: s.get("sys_mem_pct")),
                    ("gpu_util", lambda s: (s.get("gpus") or [{}])[0].get("util")),
                    ("gpu_used_mb", lambda s: (s.get("gpus") or [{}])[0].get("used_mb"))):
        v = col(f)
        out[name] = {"avg": round(sum(v) / len(v), 1), "max": round(max(v), 1)} if v else None
    return out


class Sampler:
    """后台每 every 秒采一次，留最近 24 小时；busy = 采样时有没有任务在跑（watch 登记的 activity() 返回非空）。"""

    def __init__(self, every: float = 30):
        self.every = max(5.0, float(every))
        self.samples: deque[dict] = deque(maxlen=int(KEEP_SEC / self.every) + 2)
        self.activities: list = []
        self.probe = Probe()
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.stop = threading.Event()

    def busy(self) -> bool:
        for fn in list(self.activities):
            try:
                if fn():
                    return True
            except Exception:  # noqa: BLE001 — 判断不了就当没在跑
                continue
        return False

    def tick(self) -> dict:
        s = self.probe.sample()
        s["busy"] = self.busy()
        with self.lock:
            self.samples.append(s)
        return s

    def _loop(self) -> None:
        self.probe.sample(gpu=False)  # 先读一次 CPU 时间当起点
        while not self.stop.wait(min(5.0, self.every)):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — 采样出错不影响干活
                pass
            self.stop.wait(max(0.0, self.every - 5.0))

    def start(self) -> None:
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop, daemon=True, name="sysinfo-sampler")
            self.thread.start()

    def latest(self) -> dict | None:
        with self.lock:
            return dict(self.samples[-1]) if self.samples else None

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self.lock:
            recent = [s for s in self.samples if now - s["t"] <= KEEP_SEC]
        return {"busy": _agg([s for s in recent if s.get("busy")]), "idle": _agg([s for s in recent if not s.get("busy")])}


class TaskWatch:
    """一个任务（处理录播 / 出片 / 跟直播）从开始到结束的资源占用，做完记进任务性能（usage.task）。

    - CPU 平均按开始、结束两次读数算（本进程 process_time、整机 GetSystemTimes），不靠采样，短任务也准；
    - 后台每 every 秒采一次整机 CPU（这段时间的）、本进程内存、整机内存，取峰值；
    - N 卡每 gpu_every 秒查一次 nvidia-smi（只查询），第一次在开始 every 秒后：不到 every 秒的短任务不查显卡（测试里也不会去调）。
    本进程 = 跑这个任务的程序；出片的 ffmpeg 是子进程，不算在「本进程」里，看整机的。"""

    def __init__(self, every: float = 5.0, gpu_every: float = 15.0):
        self.every, self.gpu_every = max(0.05, float(every)), max(0.05, float(gpu_every))
        self.cpu: list[float] = []   # 每段采样间隔里的整机 CPU
        self.mem: list[float] = []   # 本进程内存（MB）
        self.sysmem: list[float] = []
        self.gpu: list[tuple[float | None, float | None]] = []  # （利用率, 已用显存 MB），取第一张卡
        self.stop_ev = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> "TaskWatch":
        self.w0, self.p0, self.s0 = time.monotonic(), time.process_time(), _sys_times()
        self.last = self.s0
        self.thread = threading.Thread(target=self._loop, daemon=True, name="task-watch")
        self.thread.start()
        return self

    def _sample(self, gpu: bool) -> None:
        st = _sys_times()
        if st and self.last and st[1] > self.last[1]:
            self.cpu.append(100 * (1 - (st[0] - self.last[0]) / (st[1] - self.last[1])))
        self.last = st or self.last
        rss = _proc_rss()
        if rss:
            self.mem.append(rss / 2**20)
        m = _memory()
        if m and m[1]:
            self.sysmem.append(100 * (1 - m[1] / m[0]))
        if gpu:
            g = _nvidia()
            if g:
                self.gpu.append((g[0]["util"], g[0]["used_mb"]))

    def _loop(self) -> None:
        next_gpu = time.monotonic() + self.every
        while not self.stop_ev.wait(self.every):
            try:
                gpu = time.monotonic() >= next_gpu - 0.01
                if gpu:
                    next_gpu = time.monotonic() + self.gpu_every
                self._sample(gpu)
            except Exception:  # noqa: BLE001 — 采样出错不影响干活
                pass

    def stop(self) -> dict:
        """停下来，返回这段时间的平均 / 峰值（拿不到的是 None）。"""
        self.stop_ev.set()
        if self.thread:
            self.thread.join(timeout=3)
        w, p, st = time.monotonic(), time.process_time(), _sys_times()
        if not self.mem:
            try:
                self._sample(False)
            except Exception:  # noqa: BLE001
                pass
        dw = w - self.w0
        r1 = lambda v: round(v, 1) if v is not None else None  # noqa: E731
        sys_cpu = None
        if st and self.s0 and st[1] > self.s0[1]:
            sys_cpu = min(100.0, max(0.0, 100 * (1 - (st[0] - self.s0[0]) / (st[1] - self.s0[1]))))
        utils = [u for u, _ in self.gpu if u is not None]
        used = [x for _, x in self.gpu if x is not None]
        return {
            "sec": round(dw, 1), "samples": len(self.mem),
            "proc_cpu": r1(min(100.0, max(0.0, (p - self.p0) / dw / (os.cpu_count() or 1) * 100))) if dw > 0.2 else None,
            "sys_cpu": r1(sys_cpu), "sys_cpu_max": r1(max(self.cpu + ([sys_cpu] if sys_cpu is not None else []), default=None)),
            "proc_mem_mb": round(max(self.mem)) if self.mem else None,
            "sys_mem_pct": r1(max(self.sysmem, default=None)),
            "gpu_util": r1(sum(utils) / len(utils)) if utils else None, "gpu_util_max": r1(max(utils, default=None)),
            "gpu_mem_mb": round(max(used)) if used else None, "gpu_samples": len(self.gpu),
        }


SAMPLER: Sampler | None = None
_SAMPLER_LOCK = threading.Lock()


def watch(activity, every: float | None = None, cfg: dict | None = None) -> Sampler:
    """登记一个「在做什么」的函数（审核页面、接收端各一个），后台采样没开就开起来。重复调用无害。"""
    global SAMPLER
    with _SAMPLER_LOCK:
        if SAMPLER is None:
            sec = every or ((cfg or {}).get("usage") or {}).get("sample_sec") or 30
            SAMPLER = Sampler(sec)
        if activity is not None and activity not in SAMPLER.activities:
            SAMPLER.activities.append(activity)
        SAMPLER.start()
        return SAMPLER


def snapshot() -> dict:
    """运行状态页「这台电脑」：配置、现在的占用、最近 24 小时有任务 / 没任务时的平均和峰值。"""
    sp = specs()
    s = SAMPLER
    now = s.latest() if s else None
    if now is None:  # 还没开始采样（只开了审核界面的测试之类）：现采一次（没有 CPU 占用）
        now = Probe().sample()
    st = s.stats() if s else {"busy": None, "idle": None}
    return {"system": sp, "short": short(sp), "now": now, "busy": st["busy"], "idle": st["idle"],
            "sample_sec": s.every if s else None, "keep_sec": KEEP_SEC}
