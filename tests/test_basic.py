from pathlib import Path

import pytest

from asoul_cut.asr import local_ready
from asoul_cut.danmaku import normalize_text
from asoul_cut.session import rec_id_for
from asoul_cut.transcript import split_for_display, write_ass, write_srt


def test_rec_id():
    p = Path("录制-22625027-20260109-221428-976-【突击】歪？一起庆祝首播五周年～.flv")
    assert rec_id_for(p) == "22625027-20260109-221428"


def test_normalize():
    assert normalize_text("哈哈哈哈哈哈") == "哈哈哈"
    assert normalize_text("？？？？？") == "？？？"
    assert normalize_text(" AWSL ") == "awsl"


def test_split_keeps_time_and_text():
    seg = {"s": 10.0, "e": 20.0, "t": "今天我们来玩一个游戏，这个游戏非常好玩，大家一起来看看吧。"}
    parts = split_for_display(seg, 12)
    assert all(len(p["t"]) <= 12 for p in parts)
    assert "".join(p["t"] for p in parts) == seg["t"]
    assert abs(parts[0]["s"] - 10.0) < 1e-6 and abs(parts[-1]["e"] - 20.0) < 1e-6


def test_subtitle_files(tmp_path):
    segs = [{"s": 5.0, "e": 7.5, "t": "你好，"}, {"s": 8.0, "e": 9.0, "t": "{特效}测试"}]
    write_ass(segs, tmp_path / "a.ass", 1920, 1080, "Microsoft YaHei", t0=6.0, t1=8.5)
    ass = (tmp_path / "a.ass").read_text(encoding="utf-8-sig")
    assert "Dialogue: 0,0:00:00.00,0:00:01.50,Default,,0,0,0,,你好" in ass
    assert "｛特效｝测试" in ass and "{特效}" not in ass
    write_srt(segs, tmp_path / "a.srt", offset=5.0)
    assert "00:00:00,000 --> 00:00:02,500" in (tmp_path / "a.srt").read_text(encoding="utf-8")


def test_subtitle_style(tmp_path):
    from asoul_cut.transcript import ass_color, display_text

    assert display_text("那如果说我绷住了呢，那就再给你们跳一遍。") == "那如果说我绷住了呢 那就再给你们跳一遍"
    assert display_text("真的吗？！好的，2.5 倍") == "真的吗 好的 2.5 倍"
    assert ass_color("#E799B0") == "&H00B099E7"

    segs = [{"s": 0.0, "e": 2.0, "t": "你累积了许多飞行，", "song": "旅行的意义"}]
    write_ass(segs, tmp_path / "a.ass", 1920, 1080, "Microsoft YaHei", color="#E799B0")
    ass = (tmp_path / "a.ass").read_text(encoding="utf-8-sig")
    assert "Style: Default,Microsoft YaHei,90,&H00FFFFFF,&H000000FF,&H00B099E7,&H00000000,-1," in ass
    assert ",1,6,3,2,15,15,20,1" in ass
    assert ",,♪你累积了许多飞行\n" in ass


def test_default_sub_style(tmp_path):
    import copy

    from asoul_cut.config import DEFAULTS
    from asoul_cut.render import default_sub_style, sub_style
    from asoul_cut.session import Recording, save_json

    rec = Recording(src=tmp_path / "a.flv", work=tmp_path / "w", cfg=copy.deepcopy(DEFAULTS))

    def meta(name, title):
        save_json(rec.p("meta.json"), {"duration": 1, "record_info": {"name": name, "title": title}})

    meta("嘉然今天吃什么", "【3D】假期中的想见你")
    assert default_sub_style(rec) == "嘉然"
    assert sub_style(rec, {"sub_style": "乃琳"}) == "乃琳" and sub_style(rec, {"sub_style": "不存在"}) == "嘉然"
    meta("乃琳Queen", "A-SOUL 团播")
    assert default_sub_style(rec) == "通用"
    meta("某个主播", "杂谈")
    assert default_sub_style(rec) == "通用"


def test_cover_split_lines():
    from asoul_cut.cover import split_lines

    assert split_lines("这能对吗？两箱牛奶办大事", 2) == ["这能对吗？", "两箱牛奶办大事"]
    assert split_lines("两箱牛奶/办成大事", 1) == ["两箱牛奶", "办成大事"]
    assert "".join(split_lines("我们是注牛奶数据！", 3)) == "我们是注牛奶数据！"


def test_echo_filter():
    """实测 Qwen3-ASR 在唱歌 / 安静段落复读 asr.context 的样子。"""
    from asoul_cut.config import DEFAULTS
    from asoul_cut.transcript import is_echo, is_noise

    ctx = DEFAULTS["asr"]["context"]
    for t in ["常见词：一个魂 枝江 嘉心糖 贝极星 奶淇琳 顶碗人 舰长 SC 上舰", "ASOULA-SOUL 虚拟偶像直播。", "枝江 嘉心糖 贝", "极星 奶淇琳 顶碗人 舰长 SC 上舰。",
              "一个魂，枝江嘉心糖贝极星奶淇琳顶碗人舰长 SC", "大家好常见词一个魂枝江"]:
        assert is_echo(t, ctx), t
    for t in ["嘉然、贝拉、乃琳", "我们是嘉然贝拉乃琳", "一个魂", "我们一个魂都在", "今天的舰长和SC都好多"]:
        assert not is_echo(t, ctx), t
    assert is_noise({"s": 0, "e": 9.7, "t": "我"}, ctx) and is_noise({"s": 0, "e": 7.9, "t": "虚"}, ctx)
    assert not is_noise({"s": 0, "e": 3.2, "t": "道。"}, ctx) and not is_noise({"s": 0, "e": 9, "t": "我要甜甜的味道"}, ctx)


# 本地转写是可选模块（pip install -e ".[asr]"），没装就跳过它的测试
needs_local_asr = pytest.mark.skipif(not local_ready("qwen3"), reason="没装本地转写模块")


@needs_local_asr
def test_asr_loop_detection():
    """模型在笑声处陷入重复循环时（一直生成到上限），对半切开重转。"""
    import numpy as np

    from asoul_cut.asr.qwen3 import SR, looped, quiet_mid

    assert looped(["要。" + "哈" * 1500])
    normal = ("这叫三个傻子！我感觉我不精神，耳朵不太好。不应该不应该这个国庆假期休息回来之后，大家都精神百倍。"
              "哈哈哈哈哈哈，要不要跟大家说一下？刚刚那个镜头上面拍一遍，然后用上海话念了一下。哦，是我没看到。")
    assert not looped([normal * 3])  # 正常说话（含笑声）三百多字
    audio = np.random.default_rng(0).uniform(-0.5, 0.5, 60 * SR).astype(np.float32)
    audio[33 * SR : 33 * SR + SR // 5] = 0  # 中点后 3 秒有一段静音
    assert abs(quiet_mid(audio) / SR - 33.1) < 0.15


def test_split_lyric_at_spaces():
    seg = {"s": 0.0, "e": 8.0, "t": "昨天晚上做了个梦 我走进撒哈拉沙漠 空无一人站在太阳下", "song": "找自己"}
    parts = split_for_display(seg, 18)
    assert [p["t"].strip() for p in parts] == ["昨天晚上做了个梦 我走进撒哈拉沙漠", "空无一人站在太阳下"]
    assert all(p["song"] == "找自己" for p in parts)


@needs_local_asr
def test_asr_retries_only_looped_piece():
    """一块音频切成 ≤180 秒的小段整批转写，只有陷入循环的那一段对半重转（不连模型，用假的）。"""
    from types import SimpleNamespace

    import numpy as np

    from asoul_cut.asr.qwen3 import SR, Transcriber, budget

    class FakeModel:
        max_new_tokens = 2048

        def __init__(self):
            self.calls = []

        def _infer_asr(self, wavs):
            # 含标记（值 0.9）且长于 30 秒的段陷入「哈哈哈…」循环
            return ["要。" + "哈" * 1500 if w.max() > 0.8 and len(w) > 30 * SR else "你好。" for w in wavs]

        def transcribe(self, audio, language, context, return_time_stamps):
            wavs = [w for w, _ in audio]
            self.calls.append([round(len(w) / SR) for w in wavs])
            out = []
            for r in self._infer_asr(wavs):
                ts = [SimpleNamespace(text="你", start_time=0.0, end_time=0.3), SimpleNamespace(text="好", start_time=0.3, end_time=0.6)]
                out.append(SimpleNamespace(text="要。哈" if len(r) > 100 else "你好。", time_stamps=[] if len(r) > 100 else ts))
            return out

    tr = Transcriber.__new__(Transcriber)
    tr.log, tr.context, tr.model = (lambda m: None), "", FakeModel()
    audio = np.random.default_rng(0).uniform(-0.5, 0.5, 400 * SR).astype(np.float32)
    audio[200 * SR : 205 * SR] = 0.9
    segs = tr(audio, offset=1000.0)

    first, *retries = tr.model.calls
    assert len(first) == 3 and max(first) <= 180  # 400 秒切成 3 段整批送
    assert all(len(c) == 2 for c in retries) and len(retries) >= 2  # 之后每次只重转出问题那段的两半
    assert sum(len(c) for c in retries) < 3 * len(retries)
    assert all(s["t"] == "你好。" for s in segs) and all(1000 <= s["s"] < 1400 for s in segs)
    assert abs(tr.model.max_new_tokens - budget(max(retries[-1]))) <= 10  # 上限按最后一批的长度设（约 28 秒 → 约 280）
    assert budget(5) == 256 and budget(120) == 1200 and budget(600) == 2048


def test_meme_reactions():
    """名场面 / 警告 / 锐评 / 急了 / 红温 算「笑」的反应；反应词不当转写热词。"""
    from asoul_cut import hotwords
    from asoul_cut.danmaku import REACTIONS

    for t in ("名场面来了", "警告一次", "锐评", "急了急了", "红温了"):
        assert REACTIONS["laugh"].search(t), t
        assert hotwords._is_reaction(t), t
    assert not REACTIONS["laugh"].search("晚上好")


def test_representative_danmaku():
    """代表弹幕：同一句的不同写法合成一条，纯反应（？、哈哈、表情）最多 3 条，其余给有内容的（短的梗也算）。"""
    from collections import Counter

    from asoul_cut.danmaku import representative
    from asoul_cut.title import danmaku_line

    texts = Counter({"？": 30, "？？？": 10, "哈哈哈": 20, "哈哈哈哈哈": 5, "绷": 15, "666": 12, "[嘉然的画册_被看扁了]": 8,
                     "丸辣": 9, "你这个负心汉": 6, "第二部": 3, "只有一条的": 1})
    rep = representative(texts)
    assert rep[:3] == [["丸辣", 9, "内容"], ["你这个负心汉", 6, "内容"], ["第二部", 3, "内容"]]
    assert [x[:2] for x in rep[3:]] == [["？", 40], ["哈哈哈", 25], ["绷", 15]] and len(rep) == 6
    line = danmaku_line({"rep": rep})
    assert line.startswith("反应：？(40)、哈哈哈(25)、绷(15)；说的内容：丸辣(9)")
    assert danmaku_line({"top": [["？", 3], ["好", 2]]}) == "？、好"  # 老候选没有代表弹幕


def test_title_number_check():
    """标题里的数字在原话里找不到就提示（中文数字也认；一、年份、直播日期不查）。"""
    from asoul_cut.title import _cn_int, number_issues

    assert [_cn_int(x) for x in ("二十", "十五", "一百二十", "两千", "三万", "两三", "二〇二六")] == [20, 15, 120, 2000, 30000, None, None]
    src = "我今天唱了三首歌 喝了两箱牛奶 一共 20 块钱 两三个人"
    assert number_issues("【嘉然】唱了3首歌", src) == []                 # 阿拉伯数字对上中文数字
    assert number_issues("【嘉然】两箱牛奶办大事", src) == []
    assert number_issues("【嘉然】一起看电影、第一次唱歌", src) == []     # 一起 / 第一 不查
    assert number_issues("【嘉然】三个人", src) == []                    # 「两三个」里的三也算
    got = number_issues("【嘉然】连唱5首、熬夜3小时", src)
    assert len(got) == 1 and "「5」" in got[0] and "「3小时」" not in got[0]   # 3 原话里有（三首歌）
    assert number_issues("【嘉然】2026 生日会 11.05", src, date="2026-11-05") == []   # 年份、直播日期
    assert number_issues("【嘉然】11.06 生日会", src, date="2026-11-05") == ["「11.06」在这段说的话里没找到，核对一下是不是编的"]
    assert number_issues("标题出处：直播 1:02:03 的原话", src) == []      # 简介里的直播时间不算
