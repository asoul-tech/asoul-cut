"""直播中途没断流改了标题 / 分区（roomlog）：记录、按时间取当时的标题、接收端问 B 站、提示词 / 简介 / 标题存档用对的标题、命令行补记。
B 站一律用假的（conftest 默认把 roomlog._get 换成报网络错误）。"""

import copy

import pytest

from asoul_cut import cli, feedback, highlight, roomlog, store, title
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, save_json

RID = "22625027-20261106-155417"
NAME = f"录制-{RID}-981-【突击day7】影之刃零开荒一周目最高难度"
INFO = {"roomid": "22625027", "name": "乃琳Queen", "title": "【突击day7】影之刃零开荒一周目最高难度",
        "areanameparent": "虚拟主播", "areanamechild": "虚拟日常", "start_time": "2026-11-06T15:54:17.98+08:00"}
NEW = "【突击】一起看鸣潮3.8前瞻！"


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["subtitle"]["lyrics"] = False
    cfg["title"].update(count=1, forms=[], banned_file=str(tmp_path / "banned.txt"), samples_file=str(tmp_path / "samples.txt"))
    return cfg


def _rec(tmp_path, cfg) -> Recording:
    src = tmp_path / "rec" / f"{NAME}.flv"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"\0")
    w = tmp_path / "work" / RID
    w.mkdir(parents=True, exist_ok=True)
    save_json(w / "meta.json", {"duration": 12000.0, "width": 1920, "height": 1080, "fps": 60.0, "acodec": "aac",
                                "source": str(src), "record_info": dict(INFO)})
    segs = [{"s": 9700.0, "e": 9703.0, "t": "影之刃零先打到这里", "member": "乃琳"},
            {"s": 9822.0, "e": 9825.0, "t": "标题已经改过啦", "member": "乃琳"},
            {"s": 9900.0, "e": 9904.0, "t": "我们一起看三点八前瞻", "member": "乃琳"}]
    save_json(w / "transcript.json", {"segments": segs})
    rec = Recording(src=src, work=w, cfg=cfg)
    store.save(rec, {"candidates": [
        {"id": "c01", "start": 9690.0, "end": 9710.0, "title": "打影之刃零", "summary": "", "status": "approved", "signals": {"top": []}},
        {"id": "c02", "start": 9890.0, "end": 9910.0, "title": "看前瞻", "summary": "", "status": "approved", "signals": {"top": []}}]})
    return rec


def test_no_changes_text_unchanged(tmp_path):
    """没改过标题：读出来的、给模型看的和原来一字不差。"""
    rec = _rec(tmp_path, _cfg(tmp_path))
    assert roomlog.changes(rec) == [] and roomlog.titles(rec) == [INFO["title"]]
    assert roomlog.info_at(rec, 9999) == INFO
    assert roomlog.header_text(rec) == f"直播标题：{INFO['title']}　分区：虚拟日常"
    assert roomlog.header_text(rec, (9000, 9500)) == roomlog.header_text(rec)
    assert roomlog.title_text(rec, 0, 100) == INFO["title"]
    assert highlight.header_for(rec).startswith(f"主播：乃琳Queen　直播标题：{INFO['title']}　分区：虚拟日常\n")


def test_record_and_read_by_time(tmp_path):
    rec = _rec(tmp_path, _cfg(tmp_path))
    ch = roomlog.record(rec.work, 9780, NEW, "手游", "鸣潮", src="manual")
    assert ch["t"] == 9780 and ch["src"] == "manual"
    assert roomlog.record(rec.work, 9900, NEW, "手游", "鸣潮") is None  # 那时已经是这个标题了：不重复记
    assert roomlog.record(rec.work, 100, INFO["title"]) is None          # 开录时就是这个
    with pytest.raises(ValueError):
        roomlog.record(rec.work, 9800, "  ")

    assert roomlog.title_at(rec, 9779) == INFO["title"] and roomlog.title_at(rec, 9780) == NEW
    assert roomlog.info_at(rec, 9900)["areanamechild"] == "鸣潮" and roomlog.info_at(rec, 9900)["name"] == "乃琳Queen"
    assert roomlog.titles(rec) == [INFO["title"], NEW]
    # 窗口：开始时的标题 + 窗口里改的；改之后的窗口只写新的
    h = roomlog.header_text(rec, (9600, 10080))
    assert h.startswith(f"直播标题：{INFO['title']}　分区：虚拟日常（[02:43:00] 起改成「{NEW}」，分区 鸣潮")
    assert roomlog.header_text(rec, (9800, 10200)) == f"直播标题：{NEW}　分区：鸣潮"
    assert "[02:43:00] 起改成" in roomlog.header_text(rec)  # 整场（重排、话题）：改过的都列上
    assert roomlog.title_text(rec, 9700, 9800) == f"{INFO['title']}（片段中途改成「{NEW}」）"
    assert roomlog.title_text(rec, 9890, 9910) == NEW
    # 去掉
    assert roomlog.remove(rec.work, 1)["title"] == NEW and roomlog.changes(rec) == []
    with pytest.raises(IndexError):
        roomlog.remove(rec.work, 1)


class FakeLLM:
    def __init__(self, out):
        self.out, self.prompts, self.label, self.concurrency, self.usage = out, [], "假模型", 1, {"calls": 0}

    def chat_json(self, system, prompt, schema, **kw):
        self.prompts.append(prompt)
        return copy.deepcopy(self.out)


def test_window_header(tmp_path, monkeypatch):
    """选片窗口：按窗口的起止写当时的标题；窗口中间改的接着写。"""
    rec = _rec(tmp_path, _cfg(tmp_path))
    roomlog.record(rec.work, 9780, NEW, "手游", "鸣潮")
    seen = []

    class LLM:
        label, concurrency, usage = "假模型", 1, {"calls": 0}

        def chat_json(self, system, prompt, schema, **kw):
            seen.append(prompt)
            return {"highlights": []}

    save_json(rec.p("danmaku.json"), [])
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: LLM())
    f = highlight.Finder(rec)
    f.ask(9600, 10080, 4)
    f.ask(9850, 10100, 4)
    assert f"直播标题：{INFO['title']}　分区：虚拟日常（[02:43:00] 起改成「{NEW}」" in seen[0]
    assert f"直播标题：{NEW}　分区：鸣潮\n" in seen[1]


def test_cli_retitle(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    conf = tmp_path / "config.toml"
    conf.write_text(f'[paths]\nwork_dir = "{(tmp_path / "work").as_posix()}"\n', encoding="utf-8")
    cli.main(["--config", str(conf), "retitle", str(rec.src), "--at", "2:43:00", "--title", NEW, "--area", "鸣潮"])
    out = capsys.readouterr().out
    assert "记下了：02:43:00 起" in out and "1. 02:43:00 起「" in out and "手动补的" in out
    assert roomlog.changes(rec)[0]["t"] == 9780 and roomlog.changes(rec)[0]["child"] == "鸣潮"
    cli.main(["--config", str(conf), "retitle", str(rec.src), "--remove", "1"])
    assert "去掉了" in capsys.readouterr().out and roomlog.changes(rec) == []
