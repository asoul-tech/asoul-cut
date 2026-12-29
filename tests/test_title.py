"""标题出处与违禁词重试、歪曲检查、AI 修正、话题时间线、提示词选择。LLM 一律用假的，不联网。"""

import copy
import json

import pytest

from asoul_cut import correct, pipeline, prompts, store, title, topics
from asoul_cut.config import DEFAULTS
from asoul_cut.session import Recording, load_json, save_json

RID = "22637261-20261004-203326"
SEGS = [
    {"s": 100.0, "e": 103.0, "t": "今天我们来聊聊西瓜典礼", "member": "嘉然"},
    {"s": 104.0, "e": 106.0, "t": "我真的会谢", "member": "嘉然"},
    {"s": 107.0, "e": 110.0, "t": "哈哈哈哈太好笑了"},
]


class FakeLLM:
    """按顺序吐出预先写好的回答，记下每次的提示词。"""

    def __init__(self, *outs, label="假模型"):
        self.outs, self.prompts, self.label = list(outs), [], label
        self.concurrency, self.usage = 1, {"calls": 0}

    def check(self):
        pass

    def chat_json(self, system, prompt, schema, **kw):
        self.prompts.append(prompt)
        out = self.outs.pop(0) if len(self.outs) > 1 else self.outs[0]
        return out(prompt) if callable(out) else copy.deepcopy(out)


def _cfg(tmp_path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["work_dir"] = str(tmp_path / "work")
    cfg["subtitle"]["lyrics"] = False
    # forms = []：这些老测试查的是不分写法、按 count 起标题（分写法的见 test_title_forms.py）
    cfg["title"].update(count=2, forms=[], banned_file=str(tmp_path / "my_banned.txt"),
                        samples_file=str(tmp_path / "samples.txt"))
    return cfg


def _rec(tmp_path, cfg, segs=SEGS) -> Recording:
    w = tmp_path / "work" / RID
    w.mkdir(parents=True, exist_ok=True)
    save_json(w / "meta.json", {"duration": 600.0, "width": 1920, "height": 1080, "fps": 60.0, "acodec": "aac",
                                "source": str(tmp_path / f"{RID}.flv"),
                                "record_info": {"roomid": "22637261", "name": "嘉然今天吃什么", "title": "测试直播",
                                                "start_time": "2026-10-04T20:33:26+08:00"}})
    save_json(w / "transcript.json", {"segments": segs})
    rec = Recording(src=tmp_path / f"{RID}.flv", work=w, cfg=cfg)
    store.save(rec, {"candidates": [{"id": "c01", "start": 99.0, "end": 111.0, "title": "内部描述", "summary": "聊西瓜典礼",
                                     "status": "approved", "signals": {"top": []}}]})
    return rec


def _out(titles, cover="真的会谢", desc="嘉然聊起典礼。"):
    return {"titles": titles, "cover_text": cover, "description": desc, "tags": ["嘉然", "A-SOUL", "虚拟偶像"]}


def _llms(monkeypatch, **fakes):
    monkeypatch.setattr(title, "make_llm", lambda cfg, task, name=None: fakes[task])


def test_title_basis_banned_retry_and_check(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["title"]["desc_source"] = True  # 这条查的是简介里写标题出处（设置页勾上时；默认不写）
    cfg["title"]["desc_parts"] = ["intro", "live"]  # 简介里放 AI 的介绍
    (tmp_path / "my_banned.txt").write_text("西瓜\n", encoding="utf-8")
    rec = _rec(tmp_path, cfg)
    c = store.get(rec, "c01")
    gen = FakeLLM(
        _out([{"title": "【嘉然】然然要西瓜了？", "basis": "概括", "lines": [1]},
              {"title": "[嘉然]我真的会谢", "basis": "原话", "lines": [2, 99]}], cover="西瓜/快乐"),
        _out([{"title": "【嘉然】我真的会谢", "basis": "原话", "lines": [2]},  # 和已有的重复，不要
              {"title": "【嘉然】聊典礼笑到停不下来", "basis": "概括", "lines": [1, 3]}], cover="笑到/停不下来"))
    chk = FakeLLM({"results": [{"id": "t1", "ok": True, "issue": ""}, {"id": "【t2】", "ok": False, "issue": "转写里没有笑到停不下来"},
                               {"id": "cover", "ok": True, "issue": ""}]})
    _llms(monkeypatch, title=gen, check=chk)
    res = title.generate(rec, c, log=lambda s: None)

    # 第二轮告诉模型哪些含违禁词、哪些已经定了，只要再补一条
    assert len(gen.prompts) == 2 and res["rounds"] == 2
    # 自己添加的违禁词直接告诉模型是哪个词
    assert "含违禁词" in gen.prompts[1] and "标题：【嘉然】然然要西瓜了？（含「西瓜」）" in gen.prompts[1]
    assert "封面字：西瓜/快乐（含「西瓜」）" in gen.prompts[1] and "- 【嘉然】我真的会谢" in gen.prompts[1]
    assert "含违禁词" not in gen.prompts[0] and "#2 [01:44]" not in gen.prompts[0]  # 片段内时间，不是直播时间
    assert res["titles"] == ["【嘉然】我真的会谢", "【嘉然】聊典礼笑到停不下来"]
    assert res["banned"] == [{"title": "【嘉然】然然要西瓜了？", "words": ["西瓜"], "round": 1}]
    assert res["cover_text"] == "笑到/停不下来"

    # 出处：行号换成原话（不合法的行号丢掉），简介由代码拼
    a, b = res["items"]
    assert a["basis"] == "原话" and [q["text"] for q in a["quotes"]] == ["我真的会谢"]
    assert "标题出处：引用了嘉然的原话「我真的会谢」（直播 00:01:44）" in a["desc"]
    assert a["desc"].startswith("嘉然聊起典礼。") and "https://live.bilibili.com/22637261" in a["desc"]
    # 依据里有一句没认出说话人：不写成某个人说的；含违禁词的原话不引用
    assert "标题出处：对这段内容的概括，依据：（原话含违禁词，这里不引用）（直播 00:01:40）「哈哈哈哈太好笑了」" in b["desc"]
    assert "【待确认】" in res["desc_manual"]

    # 歪曲检查只提示：编号写成【t2】也认
    assert a["check"]["ok"] and not b["check"]["ok"] and "笑到停不下来" in b["check"]["issue"]
    assert "标题可以适度发挥" in chk.prompts[0] and "出处：原话，#2" in chk.prompts[0]

    # 人改过标题对不上任何一条时出处待确认，投不了
    store.update(rec, "c01", lambda x: x.update(titles=res, chosen_title="【嘉然】聊典礼笑到停不下来"))
    assert pipeline.clip_desc(rec, store.get(rec, "c01"), "【嘉然】聊典礼笑到停不下来") == b["desc"]
    assert "【待确认】" in pipeline.clip_desc(rec, store.get(rec, "c01"), "【嘉然】人改的标题")
    store.update(rec, "c01", lambda x: x.update(desc="人定稿的简介"))
    assert pipeline.clip_desc(rec, store.get(rec, "c01"), "随便") == "人定稿的简介"


def test_title_uses_ai_and_human_text(tmp_path, monkeypatch):
    """引用原话：人工改字 > AI 修正 > 原文；AI 修正附在转写后面给模型看。"""
    cfg = _cfg(tmp_path)
    cfg["title"]["desc_source"] = True  # 这条查的是简介里写标题出处（设置页勾上时；默认不写）
    cfg["title"]["desc_parts"] = ["intro", "live"]  # 简介里放 AI 的介绍
    cfg["correct"]["enabled"] = True
    cfg["title"]["check"] = False
    rec = _rec(tmp_path, cfg)
    save_json(rec.p(correct.FILE), {"covered": 3, "fixes": [
        {"s": 104.0, "raw": "我真的会谢", "t": "我真的会谢谢"}, {"s": 100.0, "raw": "今天我们来聊聊西瓜典礼", "t": "AI 改的"}]})
    store.set_edit(rec, 100.0, "今天我们来聊聊西瓜典礼", text="今天聊聊结业典礼")
    gen = FakeLLM(_out([{"title": "【嘉然】谢谢", "basis": "原话", "lines": [1, 2]},
                        {"title": "【嘉然】结业", "basis": "概括", "lines": []}]))
    _llms(monkeypatch, title=gen)
    res = title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert [q["text"] for q in res["items"][0]["quotes"]] == ["今天聊聊结业典礼", "我真的会谢谢"]
    assert "我真的会谢（AI 校对：我真的会谢谢）" in gen.prompts[0] and "AI 改的" not in gen.prompts[0]
    assert res["items"][1]["desc"].splitlines()[1] == "标题出处：对这段内容的概括"


def test_correct_incremental_and_filters(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["correct"].update(batch_lines=2, context_lines=1)
    segs = [{"s": float(i * 3), "e": float(i * 3 + 2), "t": t} for i, t in
            enumerate(["我们去饭了", "对对对对", "嘉然然然", "今天天气不错", "好"])]
    rec = _rec(tmp_path, cfg, segs=segs)

    def answer(p):
        return {"fixes": [{"line": 0, "text": "我们去吃饭了"},          # 补漏字：要
                          {"line": 1, "text": "对对对对。"},            # 只改标点：不算
                          {"line": 2, "text": "嘉然"},                 # 删字（口语里的重复）：不要
                          {"line": 3, "text": "完全重写成另一句很长很长的话了"},  # 重写：不要
                          {"line": 9, "text": "越界"}]}

    fake = FakeLLM(answer)
    monkeypatch.setattr(correct, "make_llm", lambda cfg, task, name=None: fake)
    data = correct.run_correct(rec, log=lambda s: None)
    assert len(fake.prompts) == 3 and data["covered"] == 5
    assert "上文（只用来理解，不要输出）：\n#1 [00:00:03] 对对对对" in fake.prompts[1]
    fixes = correct.load(rec)
    assert fixes == {(0.0, "我们去饭了"): "我们去吃饭了"}
    # 再跑：都修过了不再问；新增的句子只修新增的
    correct.run_correct(rec, log=lambda s: None)
    assert len(fake.prompts) == 3
    segs2 = segs + [{"s": 20.0, "e": 21.0, "t": "新的一句"}]
    correct.run_correct(rec, segs2, log=lambda s: None)
    assert len(fake.prompts) == 4 and "#5 [00:00:20] 新的一句" in fake.prompts[-1] and "#0" not in fake.prompts[-1].split("要校对的句子")[1]
    # 转写重跑过（前面的原文变了）：从头修
    segs3 = [dict(segs2[0], t="改过的第一句")] + segs2[1:]
    correct.run_correct(rec, segs3, log=lambda s: None)
    assert len(fake.prompts) == 7


def test_correct_known_errors(tmp_path, monkeypatch):
    """常见识别错误写进提示词，模型照着改的过得了读音检查；清空就不写。"""
    cfg = _cfg(tmp_path)
    segs = [{"s": 0.0, "e": 2.0, "t": "我们小人直接有点累了"}, {"s": 3.0, "e": 5.0, "t": "奶宝奶宝唱这么好"},
            {"s": 6.0, "e": 8.0, "t": "我说球球了坨坨"}]
    rec = _rec(tmp_path, cfg, segs=segs)
    fake = FakeLLM({"fixes": [{"line": 0, "text": "我们小然直接有点累了"}, {"line": 1, "text": "乃宝乃宝唱这么好"},
                              {"line": 2, "text": "我说球球了驼驼"}]})
    monkeypatch.setattr(correct, "make_llm", lambda cfg, task, name=None: fake)
    correct.run_correct(rec, log=lambda s: None)
    assert "常见的识别错误（读音像、上下文也说得通才改" in fake.prompts[0] and "奶宝 → 乃宝（叫乃琳）" in fake.prompts[0]
    assert sorted(correct.load(rec).values()) == ["乃宝乃宝唱这么好", "我们小然直接有点累了", "我说球球了驼驼"]
    cfg["correct"]["known_errors"] = []
    correct.run_correct(rec, force=True, log=lambda s: None)
    assert "常见的识别错误" not in fake.prompts[-1]


def test_topics_confirm_and_refs(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["topics"].update(block_sec=300, confirm_sec=60)
    segs = [{"s": float(t), "e": float(t + 5), "t": f"第{t}秒"} for t in range(0, 900, 20)]  # 45 行
    rec = _rec(tmp_path, cfg, segs=segs)
    line = {int(s["s"]): i for i, s in enumerate(segs)}
    fake = FakeLLM(
        # 0~300 秒：A、B（B 从 200 秒开始，到 300 秒已经 100 秒）→ A 结束
        {"topics": [{"start_line": 0, "title": "A", "summary": "聊A", "kind": "杂谈", "refs": []},
                    {"start_line": line[200], "title": "B", "summary": "聊B", "kind": "游戏", "refs": []}]},
        # 200~600 秒：B、C（C 才开始 20 秒）→ B 先不算结束
        {"topics": [{"start_line": line[200], "title": "B", "summary": "聊B", "kind": "游戏", "refs": []},
                    {"start_line": line[580], "title": "C", "summary": "聊C", "kind": "杂谈", "refs": []}]},
        # 读完：B、C 都结束，C 回扣了 A（编号写错一位，按抄的标题对回来）；紧挨着的 B、不存在的话题、写错的行号丢掉
        {"topics": [{"start_line": line[200], "title": "B", "summary": "聊B", "kind": "游戏", "refs": []},
                    {"start_line": line[100], "title": "乱序", "summary": "", "kind": "其他", "refs": []},
                    {"start_line": line[600], "title": "C", "summary": "聊C", "kind": "怪类型",
                     "refs": [{"topic": 2, "title": "A", "line": line[700], "note": "又提到A"},
                              {"topic": 2, "title": "B", "line": line[620], "note": "接着B"},
                              {"topic": 9, "title": "", "line": 1, "note": "x"}]}]})
    monkeypatch.setattr(topics, "make_llm", lambda cfg, task, name=None: fake)
    st = topics.run_topics(rec, log=lambda s: None)
    assert [t["title"] for t in st["closed"]] == ["A", "B", "C"] and st["open"] == [] and st["calls"] == 3
    a, b, c = st["closed"]
    assert (a["start"], a["end"], b["start"], c["start"]) == (0.0, 185.0, 200.0, 600.0)
    assert c["kind"] == "其他" and c["refs"] == [{"topic": 1, "line": line[700], "t": 700.0, "note": "又提到A"}]
    assert "T1 [00:00:00–00:03:05] 杂谈｜A：聊A" in fake.prompts[1] and f"从第 {line[200]} 行开始" in fake.prompts[2]
    assert "直播到这里结束了" in fake.prompts[2] and "直播还在继续" in fake.prompts[0]
    txt = rec.p("topics.txt").read_text(encoding="utf-8")
    assert "00:10:00 其他｜C" in txt and "↳ 00:11:40 回扣「A」：又提到A" in txt
    assert topics.run_topics(rec, log=lambda s: None) == load_json(rec.p("topics.json"))  # 跑过就不再问


def test_prompts_select(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert prompts.get(cfg, "title") == prompts.DEFAULTS["title"]
    from asoul_cut import config
    monkeypatch.setattr(config, "ROOT", tmp_path)
    d = tmp_path / "data" / "prompts" / "title"
    d.mkdir(parents=True)
    (d / "小a的标题.txt").write_text("要短\n", encoding="utf-8")
    (tmp_path / "mine.txt").write_text("本机的", encoding="utf-8")
    cfg["prompts"]["title"] = "小a的标题"
    assert prompts.get(cfg, "title") == "要短" and prompts.label(cfg, "title") == "小a的标题"
    assert prompts.get(cfg, "title", "") == prompts.DEFAULTS["title"]  # 审核界面选"内置"
    assert prompts.get(cfg, "title", str(tmp_path / "mine.txt")) == "本机的"
    logs = []
    assert prompts.get(cfg, "title", "没有这个", log=logs.append) == prompts.DEFAULTS["title"] and "没找到" in logs[0]
    assert prompts.boundary(cfg) == prompts.BOUNDARY
    assert prompts.listing(cfg)["title"]["current"] == "小a的标题" and prompts.listing(cfg)["highlight"]["current"] == ""


def test_review_api(tmp_path, monkeypatch):
    """审核界面：转写带 AI 修正；检查按钮查违禁词、待确认、歪曲；定稿简介能保存，重新起标题时人写的不动（只换 AI 的候选）。"""
    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg = _cfg(tmp_path)
    cfg["title"]["desc_source"] = True  # 这条查的是简介里写标题出处（设置页勾上时；默认不写）
    cfg["title"]["desc_parts"] = ["intro", "live"]  # 简介里放 AI 的介绍
    (tmp_path / "my_banned.txt").write_text("西瓜\n", encoding="utf-8")
    rec = _rec(tmp_path, cfg)
    save_json(rec.p(correct.FILE), {"covered": 3, "fixes": [{"s": 104.0, "raw": "我真的会谢", "t": "我真的会谢谢"}]})
    client = TestClient(create_app(cfg))
    segs = client.get(f"/api/recs/{RID}/transcript", params={"t0": 99, "t1": 111}).json()
    assert [s.get("ai") for s in segs] == [None, "我真的会谢谢", None]
    assert client.get(f"/api/recs/{RID}/topics").json()["exists"] is False

    chk = FakeLLM({"results": [{"id": "title", "ok": False, "issue": "没说过"}, {"id": "desc", "ok": True, "issue": ""}]})
    gen = FakeLLM(_out([{"title": "【嘉然】谢谢", "basis": "原话", "lines": [2]}, {"title": "【嘉然】典礼", "basis": "概括", "lines": []}]))
    _llms(monkeypatch, title=gen, check=chk)
    r = client.post(f"/api/recs/{RID}/cands/c01/check", json={"title": "【嘉然】要西瓜了", "desc": "标题出处：【待确认】"}).json()
    assert r["title_banned"] == ["西瓜"] and r["desc_banned"] == [] and r["pending"]
    assert r["title"]["ok"] is False and r["desc"]["ok"] is True

    assert client.patch(f"/api/recs/{RID}/cands/c01", json={"desc": "人定稿的简介", "chosen_title": "【嘉然】人写的",
                                                           "cover_text": "人写的封面字"}).json()["desc"] == "人定稿的简介"
    c = client.post(f"/api/recs/{RID}/cands/c01/titles", params={"prompt": ""}).json()
    assert c["titles"]["prompt"] == "内置" and c["titles"]["titles"] == ["【嘉然】谢谢", "【嘉然】典礼"]
    assert (c["desc"], c["chosen_title"], c["cover_text"]) == ("人定稿的简介", "【嘉然】人写的", "人写的封面字")
    # 页面点「应用」自动写的简介 = 存成空的（跟着选的标题走）；
    c = client.patch(f"/api/recs/{RID}/cands/c01", json={"desc": ""}).json()
    assert not c["desc"] and pipeline.clip_text(rec, {**c, "chosen_title": "【嘉然】谢谢"})["desc"] == c["titles"]["items"][0]["desc"]
    assert client.post(f"/api/recs/{RID}/cands/c01/titles", params={"prompt": "没有这个"}).status_code == 400


def test_correct_sound_alike():
    """AI 修正只收"换成读音相近的字、补个别漏字"，删字和读音差得远的替换都不要（10-04 实测的例子）。"""
    ok = [("杰几个都告诉大家了", "姐几个都告诉大家了"), ("我是奶琳", "我是乃琳"), ("小地江的屏风", "小枝江的屏风"),
          ("我们接学", "我们直接学"), ("宝宝键盘要紧", "保护键盘要紧")]
    bad = [("欢迎继续联系", "欢迎继续上舰"), ("说闪身步", "说扇巴掌"), ("大家说按照", "拉拉说按照"),
           ("比看起来比较柔美", "看起来比较柔美"), ("策划坨找到了", "策划驼驼找到了"), ("对对对", "对对对。")]
    assert all(correct.plausible(a, b) for a, b in ok)
    assert not any(correct.plausible(a, b) for a, b in bad)
    assert correct._strip_who("哎等一下", "乃琳：哎等一下") == "哎等一下"
    assert correct._strip_who("注意：别动", "注意：别动了") == "注意：别动了"


def test_correct_no_hotword_insertion():
    """靠插字凑出原文里没有的热词不收；读音相近替换成热词照收。"""
    terms = ["一个魂", "嘉然", "乃琳"]
    assert not correct.plausible("就说有没有博得魂们一笑", "就说有没有博得一个魂们一笑", terms)
    assert correct.plausible("我是奶琳", "我是乃琳", terms)
    assert correct.plausible("我们接学", "我们直接学", terms)


def test_timeline_api(tmp_path, monkeypatch):
    """话题时间轴：页面、录播原文件（带 Range）、生成任务、话题标记和"这里该分开"的标记。"""
    import time as _time

    from fastapi.testclient import TestClient

    from asoul_cut.review.server import create_app

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg)
    rec.src.write_bytes(b"FLV" + bytes(997))
    client = TestClient(create_app(cfg))
    assert "话题时间轴" in client.get("/timeline").text
    r = client.get(f"/api/recs/{RID}/media", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content[:3] == b"FLV" and len(r.content) == 10

    t = client.get(f"/api/recs/{RID}/topics").json()
    assert not t["exists"] and t["feedback"] == {"topics": {}, "splits": []} and t["verdicts"]["ok"] == "分得对"
    monkeypatch.setattr(topics, "run_topics", lambda r, force=False, log=print:
                        save_json(r.p("topics.json"), {"closed": [{"id": 1, "start": 100.0, "end": 110.0}], "open": []}))
    job = client.post(f"/api/recs/{RID}/topics/run").json()
    for _ in range(50):
        if next(j for j in client.get("/api/jobs").json() if j["key"] == job["key"])["state"] == "done":
            break
        _time.sleep(0.05)
    assert client.get(f"/api/recs/{RID}/topics").json()["exists"]

    fb = client.put(f"/api/recs/{RID}/topics/feedback", json={"start": 100, "verdict": "boundary", "note": "晚了两秒", "title": "A"}).json()
    assert fb["topics"]["100.00"]["verdict"] == "boundary" and fb["topics"]["100.00"]["note"] == "晚了两秒"
    assert client.put(f"/api/recs/{RID}/topics/feedback", json={"start": 100, "verdict": "乱写"}).status_code == 400
    # "分界应该在这里"：记下正确位置；再标"边界不对"时沿用，标"分得对"就去掉
    fb = client.put(f"/api/recs/{RID}/topics/feedback", json={"start": 100, "verdict": "boundary", "fix_start": 112.346}).json()
    assert fb["topics"]["100.00"]["fix_start"] == 112.35
    fb = client.put(f"/api/recs/{RID}/topics/feedback", json={"start": 100, "verdict": "boundary", "note": "早了"}).json()
    assert fb["topics"]["100.00"]["fix_start"] == 112.35
    assert "fix_start" not in client.put(f"/api/recs/{RID}/topics/feedback", json={"start": 100, "verdict": "ok"}).json()["topics"]["100.00"]
    assert client.put(f"/api/recs/{RID}/topics/feedback", json={"start": 100, "verdict": None, "note": ""}).json()["topics"] == {}
    client.post(f"/api/recs/{RID}/topics/splits", json={"t": 105.0})
    fb = client.post(f"/api/recs/{RID}/topics/splits", json={"t": 106.5}).json()  # 3 秒内算同一个
    assert [x["t"] for x in fb["splits"]] == [106.5]
    assert client.delete(f"/api/recs/{RID}/topics/splits", params={"t": 106}).json()["splits"] == []


# 每 5 秒一句，第 i 句从 5i 秒开始；三个话题 A 0~99、B 100~249、C 250~
GRID = [{"s": float(t), "e": float(t + 4), "t": f"第{t}秒"} for t in range(0, 400, 5)]


def _topic(i, s, e, title, refs=()):
    return {"id": i, "start": float(s), "end": float(e), "start_line": s // 5, "end_line": e // 5, "title": title,
            "summary": f"聊{title}", "kind": "杂谈", "refs": list(refs)}


TL = {"closed": [_topic(1, 0, 99, "A"), _topic(2, 100, 249, "B", [{"topic": 1, "line": 30, "t": 150.0, "note": "又提到A"}]),
                 _topic(3, 250, 399, "C")], "open": []}


def test_topics_snap():
    idx, L = topics.Index(TL), (lambda t: t // 5)
    # 起点在 B 开头之后 15 秒：往前补到 B 的开头（补上开场）
    assert idx.snap(GRID, L(115), L(200), 20, 300) == (L(100), {"from": 115.0, "to": 100.0, "topic": "B"})
    # 起点在 B 开头之前（带着 A 的尾巴，多半是故意留的铺垫）、终点伸进 C：都不动
    assert idx.snap(GRID, L(90), L(260), 20, 300) == (L(90), {})
    # 离话题开头 30 秒、差不到 1.5 秒：不动；补完超过最长：不补
    assert idx.snap(GRID, L(130), L(200), 20, 300) == (L(130), {})
    assert idx.snap(GRID, L(100), L(200), 20, 300) == (L(100), {})
    assert idx.snap(GRID, L(115), L(200), 20, 90) == (L(115), {})
    # 实时模式：最后一个没定的话题还在聊
    live = topics.Index({"closed": TL["closed"][:2], "open": [_topic(None, 250, 399, "C")]})
    assert live.unfinished(300.0) and not live.unfinished(240.0) and not idx.unfinished(300.0)
    ctx = live.context(100, 300)
    assert "T2 [00:01:40–00:04:09] 杂谈｜B：聊B" in ctx and "↳ [00:02:30] 回扣了前面的 T1「A」（00:00:00：聊A）：又提到A" in ctx
    assert "进行中 [00:04:10–00:06:39] 杂谈｜C：聊C（还在聊，后面可能还有）" in ctx
    assert "↪ 后面 [00:02:30] T2「B」又回扣了这个话题：又提到A" in idx.context(0, 50)


def test_highlight_uses_topics(tmp_path, monkeypatch):
    """定位：提示词里有话题时间线，候选起止对齐话题边界；话题时间线没有或对不上转写就现生成。"""
    from asoul_cut import highlight

    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=GRID)
    save_json(rec.p("danmaku.json"), [])
    fake = FakeLLM({"highlights": [{"start_line": 23, "end_line": 40, "title": "B 的梗", "summary": "s", "reason": "r",
                                    "category": "搞笑", "score": 8}]})
    monkeypatch.setattr(highlight, "make_llm", lambda cfg, task, name=None: fake)
    f = highlight.Finder(rec)
    f.topics = topics.Index(TL)
    c = f.ask(0, 400, 3)[0]
    assert "这段直播的话题时间线" in fake.prompts[0] and "回扣了前面的 T1「A」" in fake.prompts[0]
    assert (c["start_line"], c["start"]) == (20, 99.2) and c["snap"]["topic"] == "B" and "unfinished" not in c
    f.topics = topics.Index({"closed": TL["closed"][:1], "open": [_topic(None, 100, 399, "B")]})
    assert f.flag(dict(c))["unfinished"] and "unfinished" not in f.flag(dict(c, end=50.0))
    f.raw_log.close()

    # run_highlight：topics.json 是另一份转写分的 → 重新分话题（这里用假的 run_topics 代替）
    save_json(rec.p("topics.json"), {**TL, "done_line": 5, "fp": "6:1.00"})
    assert not topics.matches(load_json(rec.p("topics.json")), GRID)
    calls = []
    monkeypatch.setattr(topics, "run_topics", lambda r, force=False, log=print: calls.append(1) or TL)
    seen = []
    monkeypatch.setattr(highlight.Finder, "run", lambda self: seen.append(self.topics) or [])
    highlight.run_highlight(rec, force=True)
    assert seen[0].closed == TL["closed"] and calls == [1]
    cfg["topics"]["enabled"] = False
    highlight.run_highlight(rec, force=True)
    assert seen[1] is None and calls == [1]


def test_topics_resume_partial(tmp_path, monkeypatch):
    """实时模式中断留下的没读完的话题时间线：离线接着读，不从头问。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=GRID)
    st = {"closed": [{**_topic(1, 0, 99, "A"), "refs": []}], "open": [_topic(None, 100, 199, "B")],
          "open_start": 20, "done_line": 39, "fp": topics.fingerprint(GRID[:40]), "calls": 2}
    save_json(rec.p("topics.json"), st)
    fake = FakeLLM({"topics": [{"start_line": 20, "title": "B", "summary": "聊B", "kind": "杂谈", "refs": []},
                               {"start_line": 50, "title": "C", "summary": "聊C", "kind": "杂谈",
                                "refs": [{"topic": 1, "title": "A", "line": 60, "note": "又提到A"}]}]})
    monkeypatch.setattr(topics, "make_llm", lambda cfg, task, name=None: fake)
    out = topics.run_topics(rec, log=lambda s: None)
    assert len(fake.prompts) == 2 and all("从第 20 行开始" in x for x in fake.prompts)
    assert "直播还在继续" in fake.prompts[0] and "直播到这里结束了" in fake.prompts[1]
    assert [t["title"] for t in out["closed"]] == ["A", "B", "C"] and out["calls"] == 4 and out["open"] == []
    assert out["closed"][2]["refs"][0]["topic"] == 1
    assert topics.Index.load(rec) is not None and topics.Index.load(rec, GRID[:-1]) is None


def test_title_gets_topic_background(tmp_path, monkeypatch):
    """起标题和歪曲检查都看到片段在哪个话题、回扣了前面什么。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, segs=GRID)
    save_json(rec.p("topics.json"), {**TL, "done_line": len(GRID) - 1, "fp": topics.fingerprint(GRID)})
    store.update(rec, "c01", lambda c: c.update(start=140.0, end=170.0))
    gen = FakeLLM(_out([{"title": "【嘉然】又是A", "basis": "概括", "lines": [1]}, {"title": "【嘉然】B", "basis": "概括", "lines": []}]))
    chk = FakeLLM({"results": []})
    _llms(monkeypatch, title=gen, check=chk)
    title.generate(rec, store.get(rec, "c01"), log=lambda s: None)
    assert "片段在话题「B」里：聊B" in gen.prompts[0] and "回扣了前面的话题「A」（直播 00:00:00：聊A）：又提到A" in gen.prompts[0]
    assert "接前面哪段的梗" in gen.prompts[0] and "回扣了前面的话题「A」" in chk.prompts[0]
    cfg["topics"]["enabled"] = False
    assert topics.clip_background(rec, store.get(rec, "c01")) == ""
