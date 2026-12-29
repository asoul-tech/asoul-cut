"""没有常识时提示词和原来一样。模型一律用假的，不联网。"""

from asoul_cut import correct, highlight, hotwords, lore, rules, store, title, topics

from asoul_cut.session import save_json

from test_title import FakeLLM, _cfg, _llms, _out, _rec

CAT = "乃琳养了两只猫：醒醒和目目"


def _with_lore(tmp_path, text=f"# 注释不算\n\n{CAT}\n- 贝拉的粉丝叫贝极星\n"):
    cfg = _cfg(tmp_path)
    f = tmp_path / "lore.txt"
    f.write_text(text, encoding="utf-8")
    cfg["lore"]["file"] = str(f)
    return cfg


def test_warn_when_long(tmp_path, capsys):
    """常识太多（超过 warn_chars）提示一次：每次全部带上会挤占上下文。"""
    cfg = _with_lore(tmp_path, "\n".join(f"第{i}条常识写得很长很长很长" for i in range(20)))
    cfg["lore"]["warn_chars"] = 50
    lore.block(cfg)
    lore.block(cfg)
    out = capsys.readouterr().out
    assert out.count("成员常识有 20 条") == 1 and "warn_chars" in out


def test_highlight_and_topics_prompts(tmp_path, monkeypatch):
    """选片每个窗口、分话题都带上常识；没有常识时不出现这一段。"""
    cfg = _with_lore(tmp_path)
    rec = _rec(tmp_path, cfg)
    save_json(rec.p("danmaku.json"), [])
    fake = FakeLLM({"highlights": []}, {"highlights": []})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: fake)
    f = highlight.Finder(rec)
    f.ask(0, 600, 2)
    assert lore.HEAD in fake.prompts[0] and f"- {CAT}" in fake.prompts[0]
    assert fake.prompts[0].index(lore.HEAD) < fake.prompts[0].index("下面是直播")
    cfg["lore"]["enabled"] = False
    f.ask(0, 600, 2)
    f.raw_log.close()
    assert "圈内常识" not in fake.prompts[1] and "\n\n下面是直播" in fake.prompts[1]

    cfg["lore"]["enabled"] = True
    tf = FakeLLM({"topics": [{"start_line": 0, "title": "聊猫", "summary": "聊醒醒", "kind": "杂谈", "refs": []}]})
    monkeypatch.setattr(topics, "make_llm", lambda cfg, task, name=None: tf)
    topics.run_topics(rec, log=lambda s: None)
    assert tf.prompts and f"- {CAT}" in tf.prompts[0]
    assert tf.prompts[0].index(lore.HEAD) < tf.prompts[0].index("已经结束的话题")


def test_title_and_check_prompts(tmp_path, monkeypatch):
    """起标题、歪曲检查都带上常识（在转写前面）。"""
    cfg = _with_lore(tmp_path)
    rec = _rec(tmp_path, cfg)
    gen = FakeLLM(_out([{"title": "【嘉然】真的会谢", "basis": "原话", "lines": [1]},
                        {"title": "【嘉然】西瓜典礼", "basis": "概括", "lines": [0]}]))
    chk = FakeLLM({"results": []})
    _llms(monkeypatch, title=gen, check=chk)
    title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    for p in (gen.prompts[0], chk.prompts[0]):
        assert f"- {CAT}" in p and p.index(lore.HEAD) < p.index("片段转写")


def test_not_in_correct_or_hotwords(tmp_path, monkeypatch):
    """AI 修正的提示词、转写热词都不带常识（词表进上下文会被硬插）。"""
    cfg = _with_lore(tmp_path)
    rec = _rec(tmp_path, cfg)
    fake = FakeLLM({"fixes": []})
    monkeypatch.setattr(correct, "make_llm", lambda cfg, task, name=None: fake)
    correct.run_correct(rec, log=lambda s: None)
    assert fake.prompts and not any("醒醒" in p or "圈内常识" in p for p in fake.prompts)
    assert not any("醒醒" in w for w in hotwords.fixed(cfg))

