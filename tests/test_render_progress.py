"""出片的进度：runtime.progress / now_text 记「现在在哪一步」，
ffmpeg 边跑边报（media.run_watch），压片好久没往前走在任务那一行标「可能卡住了」、日志里记一句，运行状态和 /api/jobs 显示它。"""

import shutil
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

from asoul_cut import media, render, runtime
from asoul_cut.review.server import create_app

FFMPEG = shutil.which("ffmpeg")


def test_progress_and_now_text():
    """报了哪一步、进度、补充；有进度的那一步不动了写「可能卡住了」，没进度的做久了写做了多久；不在任务里什么都不做。"""
    runtime.progress("起标题")  # 不在任务里：不报错、什么都不做
    job = {"state": "running"}
    tok = runtime.bind_job(job)
    try:
        runtime.progress("起标题")
        t0 = job["now"]["since"]
        assert runtime.now_text(job, t0 + 5) == "起标题"
        assert runtime.now_text(job, t0 + 25) == "起标题 · 已 25 秒"
        assert runtime.stalled(job, t0 + 600) == 0  # 没进度的步骤不算卡住（调模型就是要等）

        runtime.progress("压片", 0.45, "1:44 / 3:52，N 卡编码")
        t1 = job["now"]["since"]
        assert job["now"]["since"] >= t0  # 换了一步重新计时
        assert runtime.now_text(job, t1 + 30) == "压片 45%（1:44 / 3:52，N 卡编码）"
        runtime.progress("压片", 0.46, "1:47 / 3:52", moved=False)  # 同一步：开始时间不变、最后一次往前走的时间不变
        assert job["now"]["since"] == t1 and job["now"]["moved"] == t1 and job["now"]["frac"] == 0.46
        assert runtime.stalled(job, t1 + 59) == 0
        assert runtime.now_text(job, t1 + 130) == "压片 46%（1:47 / 3:52） · 2 分钟没动了，可能卡住了"
        assert runtime.stalled(job, t1 + 130) == pytest.approx(130, abs=1)

        job["state"] = "done"
        assert runtime.now_text(job) == "" and runtime.stalled(job) == 0
    finally:
        runtime.unbind_job(tok)
    runtime.progress("又一步")
    assert job["now"]["text"] == "压片"  # 解绑以后不再写进这个任务


def test_encode_reports_and_logs_stall(monkeypatch):
    """压片边跑边报「压片 x%」；STALL_LOG_SEC 没往前走日志里记一句（只记一次）；开始、用了多久也记进日志。"""
    clock = {"t": 1000.0}
    monkeypatch.setattr(render.time, "time", lambda: clock["t"])
    job = {"state": "running"}
    seen = []

    def fake_run(cmd, cwd=None, quiet=False, low=False):
        total, tick = media._watch.get()
        assert total == 232.0 and "-progress" not in cmd  # 命令本身不变（加 -progress 是真的 run 里做的）
        tick(None, None)
        seen.append(runtime.now_text(job, clock["t"]))
        tick(104.0, 2.1)
        seen.append(runtime.now_text(job, clock["t"]))
        clock["t"] += 130  # 卡住：之后一直停在 1:44
        tick(104.0, 0.0)
        tick(104.0, 0.0)
        seen.append(runtime.now_text(job, clock["t"]))
        clock["t"] += 10
        tick(232.0, 1.9)
        seen.append(runtime.now_text(job, clock["t"]))

    monkeypatch.setattr(media, "run", fake_run)
    cfg = {"render": {"video_codec": "libx264"}, "paths": {}}
    logs = []
    tok = runtime.bind_job(job)
    try:
        used = render._encode(cfg, lambda v: ["ffmpeg", "-i", "in.flv", *v, "out.mp4"], log=logs.append, total=232.0)
    finally:
        runtime.unbind_job(tok)
    assert used == {"codec": "libx264"}
    assert seen[0] == "压片 0%（0:00 / 3:52，CPU 编码）"
    assert seen[1] == "压片 45%（1:44 / 3:52，CPU 编码，2.1 倍速）"
    assert seen[2].startswith("压片 45%（1:44 / 3:52，CPU 编码） · 2 分钟没动了，可能卡住了")
    assert seen[3] == "压片 100%（3:52 / 3:52，CPU 编码，1.9 倍速）"
    stall = [x for x in logs if "没有进展" in x]
    assert stall == ["  注意：压片 2 分钟没有进展（停在 1:44 / 3:52），可能卡住了"]  # 只记一次，级别按「注意」算警告
    assert runtime.guess_level(stall[0]) == "warn"
    assert logs[0] == "  压片（CPU 编码，成片 3:52）" and logs[-1] == "  压片用了 2 分钟（1.7 倍速）"


def test_encode_preview_logs_nothing(monkeypatch):
    """低清预览（后台截的）不往日志里写压片开始 / 用时，也不提示卡住。"""
    monkeypatch.setattr(media, "run", lambda cmd, cwd=None, quiet=False, low=False: media._watch.get()[1](None, None))
    logs = []
    render._encode({"render": {"video_codec": "libx264"}, "paths": {}}, lambda v: [*v, "p.mp4"], preview=True,
                   log=logs.append, total=60.0)
    assert logs == []


@pytest.mark.skipif(not FFMPEG, reason="没有 ffmpeg")
def test_run_watch_real_ffmpeg(tmp_path):
    """真跑 ffmpeg：-re 按实时速度出 3 秒，每秒报一次、越报越多；-stats 去掉、输出到 -f null - 也行；超时结束它。"""
    ticks = []
    code, err = media.run_watch([FFMPEG, "-hide_banner", "-stats", "-re", "-f", "lavfi", "-i", "sine=frequency=440:d=3",
                                 "-af", "volumedetect", "-f", "null", "-"], lambda d, s: ticks.append(d))
    assert code == 0 and "mean_volume" in err  # stderr 照样收得到（量响度要从里面读 JSON）
    got = [d for d in ticks if d is not None]
    assert len(ticks) >= 2 and got and got == sorted(got) and got[-1] > 0.5

    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        media.run_watch([FFMPEG, "-hide_banner", "-re", "-f", "lavfi", "-i", "sine=d=30", "-f", "null", "-"], timeout=1.5)
    assert time.monotonic() - t0 < 10


@pytest.mark.skipif(not FFMPEG, reason="没有 ffmpeg")
def test_run_in_watching_raises_on_failure():
    """watching 里 run 失败照样抛 RuntimeError（带 stderr 尾巴），显卡失败换 CPU 靠它。"""
    with media.watching(5.0, lambda d, s: None):
        with pytest.raises(RuntimeError, match="命令失败"):
            media.run([FFMPEG, "-hide_banner", "-i", "没有这个文件.flv", "-f", "null", "-"])


def test_runtime_and_jobs_api_show_step(tmp_path, monkeypatch):
    """运行状态的任务那一行、/api/jobs 的 now_text 显示「现在在哪一步」，不是日志最后一行；卡住了带 stalled。"""
    from test_runtime import _cfg

    monkeypatch.setattr(runtime, "probe_hook", lambda cfg: None)
    app = create_app(_cfg(tmp_path))
    c = TestClient(app)
    go, ready = threading.Event(), threading.Event()

    def work(log):
        log("  统一音量：-22.4 → -16.0 LUFS（+6.4 dB，尖峰限幅）")
        runtime.progress("压片", 0.5, "1:56 / 3:52，N 卡编码")
        ready.set()
        go.wait(5)

    jobs = app.state.queues["出片"]
    jobs.submit("r1/c40", work)
    assert ready.wait(5)
    t = c.get("/api/runtime").json()["tasks"][0]
    assert (t["detail"], t["progress"], t["stalled"]) == ("压片 50%（1:56 / 3:52，N 卡编码）", 0.5, 0)
    j = next(x for x in c.get("/api/jobs").json() if x["key"] == "r1/c40")
    assert j["now_text"] == "压片 50%（1:56 / 3:52，N 卡编码）" and j["log"][-1].startswith("  统一音量")
    jobs.jobs["r1/c40"]["now"]["moved"] -= 90  # 90 秒没往前走
    t = c.get("/api/runtime").json()["tasks"][0]
    assert "可能卡住了" in t["detail"] and t["stalled"] >= 90
    go.set()
    for _ in range(100):
        if jobs.jobs["r1/c40"]["state"] == "done":
            break
        time.sleep(0.02)
    t = c.get("/api/runtime").json()["tasks"][0]
    assert t["state"] == "done" and t["detail"].startswith("  统一音量")  # 做完了显示日志最后一行
    assert next(x for x in c.get("/api/jobs").json() if x["key"] == "r1/c40")["now_text"] == ""
