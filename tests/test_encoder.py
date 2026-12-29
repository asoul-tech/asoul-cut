"""出片编码（encoder.py）：auto 按这台电脑的独显挑（N 卡 → A 卡 → Intel，试过能用的第一个；只有核显用 CPU）、
记下检测结果，手动选的直接用；各家的编码参数（显卡的画质数值加偏移，文件和 CPU 差不多大）；出片时显卡失败换 CPU 重出、
连着失败记成不能用；出片记录、设置页保存和检测。不真试显卡、不真跑 ffmpeg（假的显卡列表、假的试编码、假的 media.run）。"""

import copy
import json

import pytest
from fastapi.testclient import TestClient

from asoul_cut import config, encoder, media, modules, render, store
from asoul_cut import setup as setupmod
from asoul_cut.config import DEFAULTS, load_config
from asoul_cut.review.server import create_app

RTX = "NVIDIA GeForce RTX 5070 Ti"
APU = "AMD Radeon(TM) Graphics"  # 锐龙 7000 / 9000 台式机处理器自带的核显
RX = "AMD Radeon RX 7800 XT"


def _cfg(tmp_path, codec="auto"):
    cfg = copy.deepcopy(DEFAULTS)
    exe = tmp_path / "ffmpeg.exe"  # 假 ffmpeg：只用来算「还是不是那个文件」
    exe.write_bytes(b"x")
    cfg["paths"]["ffmpeg"] = str(exe)
    cfg["render"]["video_codec"] = codec
    return cfg


@pytest.fixture
def gpus(monkeypatch):
    """假装这台电脑的显卡：N 卡独显 + A 卡核显；改 state["list"] 换显卡 / 驱动。"""
    state = {"list": [{"name": RTX, "driver": "32.0.16.1714"}, {"name": APU, "driver": "32.0.21042.62"}]}
    monkeypatch.setattr(encoder, "adapters", lambda: [{**g, "vendor": encoder.vendor_of(g["name"]), "igpu": encoder.integrated(g["name"])}
                                                      for g in state["list"]])
    return state


@pytest.fixture
def probes(monkeypatch):
    """假的试编码：ok 里的编码器算能用，别的报 ffmpeg 那样的错；calls 记下试了哪些。"""
    st = {"ok": set(), "calls": []}

    def run(cmd):
        codec = cmd[cmd.index("-c:v") + 1]
        st["calls"].append(codec)
        return (True, "") if codec in st["ok"] else (False, encoder.short_error(f"[{codec} @ 0000020a5c] No capable devices found\nConversion failed!"))

    monkeypatch.setattr(encoder, "_run_probe", run)
    return st


def test_vendor_and_labels():
    assert encoder.vendor_of(RTX) == "nvidia" and encoder.vendor_of("NVIDIA GeForce GTX 1060 6GB") == "nvidia"
    assert encoder.vendor_of(APU) == "amd" and encoder.vendor_of("AMD Radeon RX 7800 XT") == "amd"
    assert encoder.vendor_of("Intel(R) UHD Graphics 770") == "intel" and encoder.vendor_of("Intel(R) Arc(TM) A770 Graphics") == "intel"
    assert encoder.vendor_of("Microsoft Basic Display Adapter") == "" and encoder.vendor_of("Parsec Virtual Display Adapter") == ""
    # 核显 / 独显
    for name in (APU, "AMD Radeon 780M Graphics", "AMD Radeon(TM) Vega 8 Graphics", "AMD Radeon(TM) RX Vega 11 Graphics",
                 "Intel(R) UHD Graphics 770", "Intel(R) Iris(R) Xe Graphics", "Intel(R) Arc(TM) Graphics", "Intel(R) Arc(TM) 140V GPU (16GB)"):
        assert encoder.integrated(name), name
    for name in (RTX, RX, "AMD Radeon RX 6600M", "AMD Radeon Pro W7600", "AMD Radeon HD 7970", "AMD Radeon VII",
                 "Intel(R) Arc(TM) A770 Graphics", "Intel(R) Arc(TM) B580 Graphics", "Intel(R) Arc(TM) Pro A60"):
        assert not encoder.integrated(name), name
    assert [encoder.enc_text(c) for c in ("h264_nvenc", "h264_amf", "h264_qsv", "libx264", "hevc_nvenc", "libx265")] == \
        ["N 卡编码", "A 卡编码", "Intel 显卡编码", "CPU 编码", "N 卡编码", "libx265 编码"]
    assert encoder.is_hw("h264_amf") and encoder.is_hw("hevc_qsv") and not encoder.is_hw("libx264") and not encoder.is_hw("auto")
    assert encoder.short_error("命令失败 (1): ffmpeg -y ...\n[h264_nvenc @ 000001ab] OpenEncodeSessionEx failed: out of memory (10)\n"
                               "[vost#0:0/h264_nvenc @ 0x1] Error while opening encoder\nConversion failed!") == \
        "OpenEncodeSessionEx failed: out of memory (10)"


def test_video_args(tmp_path):
    cfg = _cfg(tmp_path)
    # CPU 照 [render] cq；N 卡 cq 加了 9（同样 21 时文件是 CPU 的 3 倍大）
    assert encoder.video_args(cfg, "h264_nvenc") == ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "30",
                                                     "-b:v", "0", "-maxrate", "25M", "-bufsize", "50M", "-pix_fmt", "yuv420p"]
    assert encoder.video_args(cfg, "h264_nvenc", preview=True) == ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "32",
                                                                   "-b:v", "0", "-pix_fmt", "yuv420p"]
    assert encoder.video_args(cfg, "libx264") == ["-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p"]
    assert encoder.video_args(cfg, "libx264", preview=True) == ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p"]
    amf = encoder.video_args(cfg, "h264_amf")
    assert amf[:2] == ["-c:v", "h264_amf"] and amf[amf.index("-rc") + 1] == "cqp" and amf[amf.index("-qp_i") + 1] == "27"
    assert amf[amf.index("-qp_p") + 1] == "29" and amf[amf.index("-qp_b") + 1] == "31"
    assert amf[amf.index("-quality") + 1] == "quality" and amf[-2:] == ["-pix_fmt", "yuv420p"]
    assert encoder.video_args(cfg, "h264_amf", preview=True)[encoder.video_args(cfg, "h264_amf", preview=True).index("-quality") + 1] == "speed"
    qsv = encoder.video_args(cfg, "h264_qsv")
    assert qsv[:2] == ["-c:v", "h264_qsv"] and qsv[qsv.index("-global_quality") + 1] == "21" and qsv[-2:] == ["-pix_fmt", "nv12"]
    assert encoder.video_args(cfg, "h264_qsv", preview=True)[3] == "veryfast"
    assert encoder.video_args(cfg, "libx265")[:2] == ["-c:v", "libx265"]  # 别的编码器原样交给 ffmpeg
    cfg["render"]["cq"] = 60  # A 卡 / Intel 的 qp 只到 51
    assert encoder.video_args(cfg, "h264_amf")[encoder.video_args(cfg, "h264_amf").index("-qp_b") + 1] == "51"


def test_auto_picks_and_remembers(tmp_path, gpus, probes):
    cfg = _cfg(tmp_path)
    gpus["list"][1] = {"name": RX, "driver": "32.0.21042.62"}  # N 卡 + A 卡两块独显
    probes["ok"] = {"h264_amf"}
    assert encoder.peek(cfg) is None  # 还没试过
    logs = []
    assert encoder.resolve(cfg, logs.append) == "h264_amf"
    assert probes["calls"] == ["h264_nvenc", "h264_amf"]  # N 卡先试、不行再试 A 卡；没有 Intel 显卡就不试
    assert any("A 卡编码能用" in x for x in logs) and any("N 卡编码用不了：" in x and "No capable devices found" in x for x in logs)
    assert encoder.resolve(cfg) == "h264_amf" and len(probes["calls"]) == 2  # 记下了，不再试
    assert encoder.peek(cfg) == "h264_amf"
    d = json.loads((tmp_path / "_encoder.json").read_text(encoding="utf-8"))
    assert d["results"]["h264_nvenc"]["ok"] is False and d["results"]["h264_amf"]["ok"] is True
    assert [RTX, "32.0.16.1714"] in d["key"]["gpus"]
    # 换了驱动：记下的不算数，重新试
    gpus["list"][0]["driver"] = "33.0.1"
    probes["ok"] = {"h264_nvenc", "h264_amf"}
    assert encoder.peek(cfg) is None
    assert encoder.resolve(cfg) == "h264_nvenc" and probes["calls"][-1] == "h264_nvenc"
    # 改了画质参数也重新试（试的参数要和出片一样）
    cfg["render"]["cq"] = 23
    assert encoder.peek(cfg) is None
    # 换了 ffmpeg（更新包里的新版本）也重新试
    cfg["render"]["cq"] = 21
    assert encoder.peek(cfg) == "h264_nvenc"
    (tmp_path / "ffmpeg.exe").write_bytes(b"new ffmpeg")
    assert encoder.peek(cfg) is None


def test_auto_skips_integrated(tmp_path, gpus, probes):
    """核显默认用 CPU（核显一般比 CPU 慢）。N 卡 + 锐龙核显：N 卡不行就是 CPU，不去试核显；
    只有核显：不试、直接 CPU；「检测」照样试核显（好让人决定要不要手动选），手动选了照样用。"""
    cfg = _cfg(tmp_path)
    probes["ok"] = {"h264_amf"}
    assert encoder.candidates(cfg) == ["h264_nvenc"] and encoder.present(cfg) == ["h264_nvenc", "h264_amf"]
    assert encoder.resolve(cfg) == "libx264" and probes["calls"] == ["h264_nvenc"]
    gpus["list"] = [{"name": APU, "driver": "1"}]
    assert encoder.resolve(cfg) == "libx264" and probes["calls"] == ["h264_nvenc"]
    st = encoder.retest(cfg)
    assert probes["calls"][-1] == "h264_amf" and st["auto"] == "libx264"
    amf = next(x for x in st["items"] if x["value"] == "h264_amf")
    assert amf["igpu"] is True and amf["test"]["ok"] is True and st["adapters"][0]["igpu"] is True
    cfg["render"]["video_codec"] = "h264_amf"
    assert encoder.resolve(cfg) == "h264_amf"
    gpus["list"] = [{"name": "Intel(R) UHD Graphics 770", "driver": "1"}]
    cfg["render"]["video_codec"] = "auto"
    assert encoder.candidates(cfg) == [] and encoder.resolve(cfg) == "libx264"
    gpus["list"] = [{"name": "Intel(R) Arc(TM) B580 Graphics", "driver": "1"}, {"name": "Intel(R) UHD Graphics 770", "driver": "1"}]
    assert encoder.candidates(cfg) == ["h264_qsv"]  # Arc 独显


def test_manual_choice_and_no_gpu(tmp_path, gpus, probes):
    cfg = _cfg(tmp_path, "h264_qsv")
    assert encoder.resolve(cfg) == "h264_qsv" and encoder.peek(cfg) == "h264_qsv" and probes["calls"] == []  # 手动选的直接用，不试
    cfg["render"]["video_codec"] = "libx264"
    assert encoder.resolve(cfg) == "libx264"
    gpus["list"] = []
    cfg["render"]["video_codec"] = "auto"
    assert encoder.resolve(cfg) == "libx264" and encoder.peek(cfg) == "libx264" and probes["calls"] == []  # 没显卡：不试，直接 CPU
    cfg["paths"]["ffmpeg"] = str(tmp_path / "没有这个.exe")
    assert encoder.resolve(cfg) == "libx264"  # 找不到 ffmpeg：出片那一步自己报错，这里不抛


def test_encode_falls_back_to_cpu(tmp_path, gpus, probes, monkeypatch):
    cfg = _cfg(tmp_path)
    probes["ok"] = {"h264_nvenc", "h264_amf"}
    calls = []

    def bad_nvenc(cmd, cwd=None, quiet=False, low=False):
        calls.append(cmd)
        if "h264_nvenc" in cmd:
            raise RuntimeError("命令失败 (1): ffmpeg -hide_banner ...\n[h264_nvenc @ 000001ab] OpenEncodeSessionEx failed: out of memory (10)\n"
                               "Conversion failed!")

    monkeypatch.setattr(media, "run", bad_nvenc)
    logs = []
    used = render._encode(cfg, lambda v: ["ffmpeg", "-i", "in.flv", *v, "out.mp4"], log=logs.append)
    assert used == {"codec": "libx264", "fallback": "N 卡编码失败：OpenEncodeSessionEx failed: out of memory (10)"}
    assert [c[c.index("-c:v") + 1] for c in calls] == ["h264_nvenc", "libx264"] and calls[1][:3] == ["ffmpeg", "-i", "in.flv"]
    assert any("N 卡编码失败" in x and "改用 CPU" in x for x in logs)
    assert encoder.peek(cfg) == "h264_nvenc"  # 失败一次还不算不能用（可能是一时的：打游戏录屏占着编码芯片）
    render._encode(cfg, lambda v: [*v, "out.mp4"], log=logs.append)  # 连着第二次
    nv = next(x for x in encoder.status(cfg)["items"] if x["value"] == "h264_nvenc")
    assert nv["test"]["ok"] is False and "连着 2 次失败" in nv["test"]["error"]
    assert encoder.resolve(cfg) == "libx264"  # auto 不再用 N 卡；剩下的 A 卡是核显，auto 不用 → CPU
    # 手动选的照样先试它；成了就恢复
    cfg["render"]["video_codec"] = "h264_nvenc"
    monkeypatch.setattr(media, "run", lambda cmd, cwd=None, quiet=False, low=False: calls.append(cmd))
    assert render._encode(cfg, lambda v: [*v, "x.mp4"]) == {"codec": "h264_nvenc"}
    nv = next(x for x in encoder.status(cfg)["items"] if x["value"] == "h264_nvenc")
    assert nv["test"]["ok"] is True and nv["test"]["fails"] == 0
    # CPU 失败照常往外抛（没得换了）
    cfg["render"]["video_codec"] = "libx264"
    monkeypatch.setattr(media, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("命令失败 (1): 坏了")))
    with pytest.raises(RuntimeError, match="坏了"):
        render._encode(cfg, lambda v: v)


def test_output_record_shows_encoder(tmp_path, gpus, probes, monkeypatch):
    """出片记录记下实际用的编码器（不算设置：换了编码器不会让「设置一样就沿用」失效），审核页面 / 命令行的说明里写出来。"""
    from test_cut import _cfg as cut_cfg
    from test_cut import _rec as cut_rec
    from test_versions import SEGS, _fake_ffmpeg

    cfg = cut_cfg(tmp_path)
    cfg["render"]["video_codec"] = "h264_amf"
    rec = cut_rec(tmp_path, cfg, segs=SEGS, cands=[{"id": "c01", "start": 0.5, "end": 3.5, "status": "approved"}])
    calls = _fake_ffmpeg(monkeypatch)
    o = render.render_output(rec, store.get(rec, "c01"), log=lambda s: None, version="nosub")
    assert o["encoder"] == {"codec": "h264_amf"} and "h264_amf" in calls[-1]
    assert render.params_text(o) == "A 卡编码"
    assert "params" in o and "encoder" not in o["params"]

    def amf_broken(cmd, cwd=None, quiet=False, low=False):
        if "h264_amf" in cmd:
            raise RuntimeError("命令失败 (1): ffmpeg\n[h264_amf @ 0x1] DLL amfrt64.dll failed to open")
        (cwd / cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(media, "run", amf_broken)
    o = render.render_output(rec, store.get(rec, "c01"), force=True, log=lambda s: None, version="nosub")
    assert o["encoder"]["codec"] == "libx264" and "amfrt64.dll" in o["encoder"]["fallback"]
    assert render.params_text(o) == "CPU 编码（显卡编码失败，改用了 CPU）"
    saved = store.get(rec, "c01")["outputs"][-1]
    assert saved["encoder"]["codec"] == "libx264"


def test_module_row(tmp_path, gpus, probes):
    cfg = _cfg(tmp_path)
    row = modules._encoder_row(cfg)
    assert row["state"] == modules.OFF and "第一次出片时" in row["note"] and RTX in row["note"]
    probes["ok"] = {"h264_nvenc"}
    encoder.resolve(cfg)
    row = modules._encoder_row(cfg)
    assert row["state"] == modules.ON and "自动 → N 卡编码" in row["note"]
    cfg["render"]["video_codec"] = "libx264"
    assert "选「自动」改用显卡编码" in modules._encoder_row(cfg)["note"]
    cfg["render"]["video_codec"] = "h264_qsv"  # 拷来的配置写着 Intel，这台电脑没有
    row = modules._encoder_row(cfg)
    assert row["state"] == modules.MISSING and "没检测到 Intel 显卡" in row["note"]
    cfg["render"]["video_codec"] = "h264_amf"  # 手动选了核显：有这块卡，不算缺
    assert modules._encoder_row(cfg)["state"] == modules.ON
    cfg["render"]["video_codec"] = "auto"
    gpus["list"] = [{"name": APU, "driver": "1"}]
    row = modules._encoder_row(cfg)
    assert row["state"] == modules.OFF and "只有核显" in row["note"] and f"{APU}（核显）" in row["note"]
    gpus["list"] = []
    assert "没有能用的显卡编码" in modules._encoder_row(cfg)["note"]


def test_setup_save_and_test(tmp_path, gpus, probes, monkeypatch):
    """设置页第 6 步：存进这台电脑的 config.toml（保留注释）、「检测」重新试、接口只许本机页面改。"""
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(setupmod, "ROOT", tmp_path)
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"x")
    (tmp_path / "config.toml").write_text(f"# 这台电脑的配置\n[paths]\nffmpeg = '{exe}'\n\n[render]\nvideo_codec = \"libx264\"\n",
                                          encoding="utf-8")
    cfg = load_config()
    st = setupmod.encoder_status(cfg)
    assert st["value"] == "libx264" and st["candidates"] == ["h264_nvenc"] and st["present"] == ["h264_nvenc", "h264_amf"]
    assert st["auto"] is None
    items = {x["value"]: x for x in st["items"]}
    assert items["h264_nvenc"]["gpus"] == [RTX] and items["h264_qsv"]["gpus"] == [] and items["h264_qsv"]["vendor"] == "Intel"
    assert items["h264_amf"]["igpu"] is True and items["h264_nvenc"]["igpu"] is False
    assert [x["value"] for x in st["items"]] == ["auto", "h264_nvenc", "h264_amf", "h264_qsv", "libx264"]

    probes["ok"] = {"h264_nvenc", "h264_amf"}
    st = setupmod.test_encoder(cfg)
    assert probes["calls"] == ["h264_nvenc", "h264_amf"] and st["auto"] == "h264_nvenc"  # 核显也试，但 auto 只用独显
    items = {x["value"]: x for x in st["items"]}
    assert items["h264_nvenc"]["test"]["ok"] is True and items["h264_amf"]["test"]["ok"] is True

    msg = setupmod.save_encoder(cfg, "auto")
    assert "现在会用 N 卡编码" in msg and cfg["render"]["video_codec"] == "auto"  # reload 原地换了正在用的 cfg
    text = (tmp_path / "config.toml").read_text(encoding="utf-8")
    assert "# 这台电脑的配置" in text and 'video_codec = "auto"' in text
    assert "没检测到 Intel 显卡" in setupmod.save_encoder(cfg, "h264_qsv")
    assert "这是核显" in setupmod.save_encoder(cfg, "h264_amf")
    probes["ok"] = set()
    setupmod.test_encoder(cfg, "h264_nvenc")
    assert "上次试的时候用不了" in setupmod.save_encoder(cfg, "h264_nvenc")
    with pytest.raises(RuntimeError, match="只能选"):
        setupmod.save_encoder(cfg, "h264_vaapi")
    with pytest.raises(RuntimeError, match="只能试显卡编码"):
        setupmod.test_encoder(cfg, "libx264")

    c = TestClient(create_app(cfg))
    assert c.get("/api/setup").json()["encoder"]["value"] == "h264_nvenc"
    r = c.put("/api/setup/encoder", json={"codec": "libx264"})
    assert r.status_code == 200 and cfg["render"]["video_codec"] == "libx264" and "CPU 编码" in r.json()["message"]
    assert c.put("/api/setup/encoder", json={"codec": "abc"}).status_code == 400
    r = c.post("/api/setup/encoder/test", json={"codec": "h264_qsv"})
    assert r.status_code == 200 and probes["calls"][-1] == "h264_qsv" and r.json()["value"] == "libx264"
    assert c.post("/api/setup/encoder/test", json={"codec": "libx264"}).status_code == 400
    assert c.put("/api/setup/encoder", json={"codec": "auto"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert cfg["render"]["video_codec"] == "libx264"


DRIVER_OLD = ("Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0；"
              "The minimum required Nvidia driver for nvenc is 610.00 or newer")


def test_advice_old_nvidia_driver(tmp_path, gpus, monkeypatch):
    """显卡驱动太旧：ffmpeg 要 610 以上的驱动，试编码报英文原话；设置页、模块状态说清楚是驱动太旧、怎么办。"""
    assert encoder.nvidia_version("32.0.15.8180") == "581.80" and encoder.nvidia_version("31.0.15.3623") == "536.23"
    assert encoder.nvidia_version("32.0.16.1714") == "617.14" and encoder.nvidia_version("abc") == ""
    gpus["list"] = [{"name": "NVIDIA GeForce RTX 5050", "driver": "32.0.15.8180"}]
    tip = encoder.advice("h264_nvenc", DRIVER_OLD, encoder.adapters())
    assert "驱动太旧" in tip and "610 以上" in tip and "581.80" in tip and "CPU" in tip
    assert encoder.advice("h264_nvenc", "something else") == "" and encoder.advice("libx264", DRIVER_OLD) == ""
    assert "AMD" in encoder.advice("h264_amf", "DLL amfrt64.dll failed to open")

    monkeypatch.setattr(encoder, "_run_probe", lambda cmd: (False, DRIVER_OLD))
    cfg = _cfg(tmp_path)
    assert encoder.resolve(cfg) == encoder.CPU  # 自动：N 卡用不了就用 CPU
    st = encoder.status(cfg)
    t = next(x for x in st["items"] if x["value"] == "h264_nvenc")["test"]
    assert not t["ok"] and t["error"] == DRIVER_OLD and "610 以上" in t["tip"]
    row = modules._encoder_row(cfg)
    assert "CPU" in row["note"] and "驱动太旧" in row["note"]
