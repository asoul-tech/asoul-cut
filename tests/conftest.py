"""所有测试共用：会写文件的都换到每个用例自己的临时目录（用量账本、出片编码检测结果、服务出错记录、转写任务号、表情库、
封面字体、访问密码），不碰真的 data/；测试一律不联网、不调模型、不试显卡。成员常识（assets/lore.txt）换成不存在的文件，
要测它的用例自己指到临时文件。"""

from pathlib import Path

import pytest

from asoul_cut import config

REAL_DATA = (config.ROOT / "data").resolve()


@pytest.fixture(autouse=True)
def _usage_db(tmp_path, monkeypatch):
    monkeypatch.setenv("ASOUL_USAGE_DB", str(tmp_path / "usage.db"))


@pytest.fixture(autouse=True)
def _no_auto_preview(monkeypatch):
    """审核界面打开一场时后台补预览（server.ensure_previews）：测试里不跑，要测的用例自己打开。"""
    from asoul_cut.review import server

    monkeypatch.setattr(server, "AUTO_PREVIEW", False)


@pytest.fixture(autouse=True)
def _no_gpu_probe(tmp_path, monkeypatch):
    """出片编码 auto 会去试显卡（真压 1 秒测试画面）：测试里一律当作试了不能用，出片走 CPU；要测的用例自己换 _run_probe。"""
    from asoul_cut import encoder

    monkeypatch.setattr(encoder, "_run_probe", lambda cmd: (False, "测试里不试显卡编码"))
    monkeypatch.setattr(encoder, "cache_path", lambda cfg: tmp_path / "_encoder.json")


@pytest.fixture(autouse=True)
def _outages(tmp_path, monkeypatch):
    from asoul_cut import outage

    monkeypatch.setattr(outage, "path", lambda cfg: tmp_path / "_api_outages.json")


@pytest.fixture(autouse=True)
def _volc_tasks(tmp_path, monkeypatch):
    from asoul_cut.asr import volcengine

    monkeypatch.setattr(volcengine, "task_dir", lambda cfg: tmp_path / "_volc_tasks")


@pytest.fixture(autouse=True)
def _own_folders(tmp_path, monkeypatch):
    """自己放的表情、字体：测试里换成临时目录。"""
    # 表情库（[cover] stickers）：默认配置指向仓库真的 data/stickers，测试里换成临时目录
    from asoul_cut import stickers

    real_st = stickers.root

    def safe_st(cfg):
        p = real_st(cfg)
        try:
            inside = p is not None and p.resolve().is_relative_to(REAL_DATA)
        except (OSError, ValueError):
            inside = False
        return tmp_path / "_real_data_blocked" / "stickers" if inside else p

    monkeypatch.setattr(stickers, "root", safe_st)
    # 要测的用例把 cfg["cover"]["fonts"] 指到临时目录
    from asoul_cut import fonts

    real_fo = fonts.root

    def safe_fo(cfg):
        p = real_fo(cfg)
        try:
            inside = p is not None and p.resolve().is_relative_to(REAL_DATA)
        except (OSError, ValueError):
            inside = False
        return tmp_path / "_real_data_blocked" / "fonts" if inside else p

    monkeypatch.setattr(fonts, "root", safe_fo)
    # 要测的用例把 cfg["render"]["outro_dir"] 指到临时目录
    from asoul_cut import outro

    real_ot = outro.folder

    def safe_ot(cfg):
        p = real_ot(cfg)
        try:
            inside = p.resolve().is_relative_to(REAL_DATA)
        except (OSError, ValueError):
            inside = False
        return tmp_path / "_real_data_blocked" / "outros" if inside else p

    monkeypatch.setattr(outro, "folder", safe_ot)


@pytest.fixture(autouse=True)
def _no_repo_lore(tmp_path, monkeypatch):
    from asoul_cut import lore

    real = lore.local_file
    repo_file = (config.ROOT / lore.DEFAULT_FILE).resolve()

    def safe(cfg):
        p = real(cfg)
        try:
            same = p.resolve() == repo_file
        except OSError:
            same = False
        return tmp_path / "_repo_lore_blocked" / "lore.txt" if same else p

    monkeypatch.setattr(lore, "local_file", safe)


@pytest.fixture(autouse=True)
def _no_real_voiceprint_model(tmp_path, monkeypatch):
    """要测的用例自己换 voiceprint.MODEL。"""
    from asoul_cut import voiceprint

    monkeypatch.setattr(voiceprint, "MODEL", str(tmp_path / "_no_voiceprint_model.onnx"))


@pytest.fixture(autouse=True)
def _no_real_vad(monkeypatch):
    """要测的用例自己把 vad.backend 换回来（或换成返回 "onnx" 的）。"""
    from asoul_cut.asr import vad

    monkeypatch.setattr(vad, "backend", lambda: "")


@pytest.fixture(autouse=True)
def _web_auth(tmp_path, monkeypatch):
    """网络访问的访问密码（webauth.py，[web] auth_file 默认 data/web_auth.json）：落在仓库真的 data/ 下时换成临时目录里的，
输错几次的记录每个用例清空。"""
    from asoul_cut import webauth

    real = webauth.auth_file

    def safe(cfg):
        p = real(cfg)
        try:
            inside = p.resolve().is_relative_to(REAL_DATA)
        except (OSError, ValueError):
            inside = False
        return tmp_path / "_real_data_blocked" / "web_auth.json" if inside else p

    monkeypatch.setattr(webauth, "auth_file", safe)
    webauth._fails.clear()
    webauth._cache.clear()


@pytest.fixture(autouse=True)
def _llm_keys(monkeypatch):
    """当作大模型的 key 都填了（测试里没有 secrets.toml；模型本来就是假的）：没填 key 的走法在 test_clip_import 里单独测。"""
    from asoul_cut import modules

    monkeypatch.setattr(modules, "llm_ready", lambda cfg, task: True)
