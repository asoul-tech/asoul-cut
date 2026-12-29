"""选片、起标题、歪曲检查、热词按风格拼。LLM 一律用假的，不联网。"""

import copy
import json
import time

import pytest
from fastapi.testclient import TestClient

from asoul_cut import correct, highlight, hotwords, prompts, store, styles, title
from asoul_cut.session import Recording, load_json, rec_id_for, save_json

from test_title import RID, FakeLLM, _cfg, _llms, _out, _rec


def test_meme_style(tmp_path, monkeypatch):
    """「梗点叙事」：可选、不是默认；选片带各成员的梗，标题带情绪前缀 + 叙事、封面主字 / 副字，
    发挥尺度交给歪曲检查。"""
    cfg = _cfg(tmp_path)
    assert styles.resolve(cfg)["name"] == "纯良温和"  # 默认没变
    st = styles.find(cfg, "梗点叙事")
    assert st["source"] == "builtin" and st["hotwords"] == []  # 不加热词（词表会被硬插进转写）
    hl = styles.highlight_rules(cfg, st)
    assert hl.startswith(prompts.DEFAULTS["highlight"]) and "这一场的选片风格「梗点叙事」" in hl
    for m in ("嘉然", "贝拉", "乃琳"):
        assert f"  {m}：" in hl
    assert "15～90 秒" in hl and "不要硬套" in hl
    assert "主字/副字" in styles.title_req(cfg, st) and "情绪 / 状态前缀" in styles.title_req(cfg, st)
    assert styles.boundary(cfg, st).startswith(prompts.BOUNDARY) and "不把没提到的梗安到这段上" in styles.boundary(cfg, st)

    rec = _rec(tmp_path, cfg)
    styles.set_rec(rec, "梗点叙事")
    gen = FakeLLM(_out([{"title": "【嘉然】绷不住了！然然承认自己老了", "basis": "概括", "lines": [1]},
                        {"title": "【嘉然】我真的会谢", "basis": "原话", "lines": [2]}]))
    chk = FakeLLM({"results": []})
    _llms(monkeypatch, title=gen, check=chk)
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert res["style"] == "梗点叙事" and "这一批标题的风格「梗点叙事」" in gen.prompts[0]
    assert "这个风格「梗点叙事」另外要注意" in chk.prompts[0]
    # 标题长度照风格来、最多 80 字
    assert "风格里另说了封面字怎么写的，用在和它对得上的那种写法上" in gen.prompts[0]
    assert "另说了标题多长的照那个来，最多 80 字" in gen.prompts[0]


def test_glance_style(tmp_path, monkeypatch):
    """「一眼看懂」：只管标题和封面字（选片和默认一样），标题长、封面字两三行。"""
    cfg = _cfg(tmp_path)
    st = styles.resolve(cfg, "一眼看懂")
    assert st["source"] == "builtin" and st["highlight"] == ""
    assert styles.highlight_rules(cfg, st) == prompts.DEFAULTS["highlight"]
    req = styles.title_req(cfg, st)
    assert "前 20 个字" in req and "30～60 个字" in req and '"/" 分行' in req
    assert "这个风格「一眼看懂」另外要注意" in styles.boundary(cfg, st)


def test_highlight_follows_rec_style(tmp_path, monkeypatch):
    """处理录播时选的风格记在 meta.json：选片提示词带上风格偏好，候选和 candidates.json 记下风格。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    save_json(rec.p("danmaku.json"), [])
    assert styles.of_rec(rec) == "纯良温和"
    styles.set_rec(rec, "凸显感情")
    assert rec.meta["style"] == "凸显感情" and rec.meta["duration"] == 600.0
    fake = FakeLLM({"highlights": [{"start_line": 0, "end_line": 1, "title": "感谢", "summary": "s", "reason": "r",
                                    "category": "情感", "score": 8}]})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: fake)
    cfg["topics"]["enabled"] = False
    cands = highlight.run_highlight(rec, force=True)
    assert "这一场的选片风格「凸显感情」" in fake.prompts[0] and "真情流露" in fake.prompts[0]
    assert cands[0]["style"] == "凸显感情" and load_json(rec.p("candidates.json"))["style"] == "凸显感情"
    styles.set_rec(rec, "")
    assert "style" not in rec.meta and styles.of_rec(rec) == "纯良温和"
    # 绑定了的 cfg 优先（处理录播 / 实时跟随开头 bind_rec）
    assert styles.of_rec(Recording(rec.src, rec.work, styles.bind(cfg, "搞笑幽默"))) == "搞笑幽默"


def test_title_style_and_check(tmp_path, monkeypatch):
    """起标题：默认用这一场的风格，可以给这一条临时换；发挥尺度也交给歪曲检查；违禁词照样换；存档带风格名。"""
    cfg = _cfg(tmp_path)
    (tmp_path / "my_banned.txt").write_text("西瓜\n", encoding="utf-8")
    rec = _rec(tmp_path, cfg)
    styles.set_rec(rec, "搞笑幽默")
    c = store.get(rec, "c01")
    gen = FakeLLM(_out([{"title": "【嘉然】然然要西瓜了？", "basis": "概括", "lines": [1]},
                        {"title": "【嘉然】我真的会谢", "basis": "原话", "lines": [2]}]),
                  _out([{"title": "【嘉然】笑到停不下来", "basis": "概括", "lines": [3]}]))
    chk = FakeLLM({"results": []})
    _llms(monkeypatch, title=gen, check=chk)
    res = title.generate(rec, c, log=lambda s: None)
    assert res["style"] == "搞笑幽默" and "这一批标题的风格「搞笑幽默」" in gen.prompts[0]
    assert "这个风格「搞笑幽默」另外要注意" in gen.prompts[0] and "这个风格「搞笑幽默」另外要注意" in chk.prompts[0]
    assert res["titles"] == ["【嘉然】我真的会谢", "【嘉然】笑到停不下来"] and res["banned"][0]["words"] == ["西瓜"]

    # 这一条临时换成吸睛引流：只影响标题，这一场的风格不变
    gen.prompts.clear()
    gen.outs = [_out([{"title": "【嘉然】一句话让全场破防", "basis": "概括", "lines": [2]},
                      {"title": "【嘉然】我真的会谢", "basis": "原话", "lines": [2]}])]
    res = title.generate(rec, c, force=True, style="吸睛引流", log=lambda s: None)
    assert res["style"] == "吸睛引流" and "吸睛不等于造谣" in gen.prompts[0] and "搞笑幽默" not in gen.prompts[0]
    assert styles.of_rec(rec) == "搞笑幽默"
    # 人改过的标题点「检查」：按起标题时那个风格查
    c["titles"] = res
    chk.prompts.clear()
    title.review_check(rec, c, "【嘉然】我真的会谢", "简介", log=lambda s: None)
    assert "这个风格「吸睛引流」另外要注意" in chk.prompts[0]


def test_style_hotwords_only_go_to_asr_hotwords(tmp_path, monkeypatch):
    from asoul_cut.asr import volcengine as volc

    cfg = _cfg(tmp_path)
    cfg["style"]["dir"] = str(tmp_path / "styles")
    cfg["asr"]["hotwords"] = ["嘉然"]
    cfg["asr"]["context"] = "A-SOUL 直播"
    styles.save_local(cfg, {"name": "带热词", "hotwords": ["运镜驼", "嘉然"]})
    assert hotwords.fixed(cfg) == ["嘉然"]  # 默认风格没热词
    bound = styles.bind(cfg, "带热词")
    assert hotwords.fixed(bound) == ["嘉然", "运镜驼"] and hotwords.fixed(bound, style=False) == ["嘉然"]
    assert hotwords.for_window(bound, [], 0, 60) == ["嘉然", "运镜驼"]

    client = object.__new__(volc.Client)
    client.context, client.v, client.key, client.sent_sec, client.log = "A-SOUL 直播", {"retries": 0, "resource_id": "x"}, "k", 0.0, print
    sent = {}

    class Resp:
        status_code, headers = 200, {"X-Api-Status-Code": volc.OK}

        def json(self):
            return {}

    monkeypatch.setattr(volc.Client, "_post", lambda self, req, headers: sent.update(req=req) or Resp())
    client.recognize(b"ogg", 1.0, hotwords.fixed(bound), prev_text="上一句")
    ctx = json.loads(sent["req"]["request"]["corpus"]["context"])
    assert [w["word"] for w in ctx["hotwords"]] == ["嘉然", "运镜驼"]
    assert "运镜驼" not in json.dumps(ctx["context_data"], ensure_ascii=False)

    rec = _rec(tmp_path, bound)
    fake = FakeLLM({"fixes": []})
    monkeypatch.setattr(correct, "make_llm", lambda cfg, task, name=None: fake)
    correct.run_correct(rec, log=lambda s: None)
    assert "嘉然" in fake.prompts[0] and "运镜驼" not in fake.prompts[0]


def _app_cfg(tmp_path) -> dict:
    """审核界面的测试配置：设默认风格会改配置文件，用临时的 config.toml（别碰仓库根目录那份）。"""
    f = tmp_path / "config.toml"
    f.write_text(f"""[paths]
work_dir = '{tmp_path / "work"}'
[style]
dir = '{tmp_path / "styles"}'
[title]
banned_file = '{tmp_path / "my_banned.txt"}'
samples_file = '{tmp_path / "samples.txt"}'
count = 2
[subtitle]
lyrics = false
""", encoding="utf-8")
    from asoul_cut.config import load_config
    return load_config(f)

