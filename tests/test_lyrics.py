"""唱歌段的歌词纠错（歌词库用假的）。"""

from asoul_cut import lyrics

LRC = """[00:00.00] 作词 : 某某
[00:01.00] 作曲 : 某某
[00:10.00]我要甜甜的味道
[00:12.00]我要香香的泡泡
[00:14.00]不要咸咸的眼泪
[00:16.00]我要星星都闪耀
[00:18.00]我有奇幻的梦想
[00:20.00]穿越时空到处跑
[00:22.00]衣服鞋子多的数不清
[00:24.00]古装时装要配套
[00:26.00]笑一笑跳一跳
[00:28.00]快乐女孩没烦恼
[00:30.00]下雨了洗个澡
[00:32.00]没有什么大不了
[00:34.00]笑一笑跳一跳
[00:36.00]快乐女孩乐逍遥
[00:38.00]天晴了空气中
[00:40.00]都是成长的味道
"""


class FakeAPI:
    def __init__(self, songs: dict[int, tuple[str, str]], fail: bool = False):
        self.songs, self.fail, self.calls = songs, fail, 0

    def search_lyric(self, text, limit=6):
        self.calls += 1
        if self.fail:
            raise OSError("读不了")
        return [{"id": i, "name": n, "artist": "歌手", "lines": []} for i, (n, _) in self.songs.items()]

    def lyric(self, song_id):
        return lyrics.parse_lrc(self.songs[song_id][1])


def seg(s, t):
    return {"s": float(s), "e": float(s) + 2, "t": t}


SUNG = [
    seg(0, "谢谢大家，我们要为大家带来的是什么呢？"),
    seg(10, "我要香香的泡泡，不要咸咸的盐味。"),
    seg(14, "我要奇幻的梦想，穿越时空到处跑，一副鞋子多的数不清，"),
    seg(18, "笑一笑，"),
    seg(20, "跳一跳，快乐女孩没烦恼。"),
    seg(24, "笑一笑，洗个澡，没有什么大不了。"),
    seg(28, "天气冷，空气中都是成长的味"),
    seg(31, "道。"),
    seg(33, "哈哈哈哈哈"),
    seg(40, "谢谢大家今天的收看，那我们今天就暂时说晚安喽。"),
]


def test_parse_lrc_drops_credits():
    lines = lyrics.parse_lrc(LRC)
    assert lines[0] == "我要甜甜的味道" and len(lines) == 16


def test_find_snaps_to_phrase():
    ly = lyrics.Lyric(lyrics.parse_lrc(LRC))
    assert ly.find("我要香香的泡泡，不要咸咸的盐味。")[1] == "我要香香的泡泡 不要咸咸的眼泪"  # 句尾补齐
    assert ly.find("笑一笑，洗个澡，没有什么大不了。")[1] == "下雨了洗个澡 没有什么大不了"  # 句首补齐
    assert ly.find("跳，快乐女孩")[1] == "快乐女孩"  # 上一句的尾巴去掉
    r, _ = ly.find("那我们今天就暂时说晚安喽")
    assert r < lyrics.MIN_RATIO


def test_correct_song_segments():
    api = FakeAPI({1: ("快乐女孩", LRC), 2: ("别的歌", "[00:01.00]完全不相关的一句歌词\n[00:02.00]另外一句")})
    out, songs = lyrics.correct(SUNG, api, log=lambda m: None)
    assert [s["name"] for s in songs] == ["快乐女孩"]
    by_s = {s["s"]: s for s in out}
    assert by_s[14]["t"] == "我有奇幻的梦想 穿越时空到处跑 衣服鞋子多的数不清" and by_s[14]["song"] == "快乐女孩"
    assert by_s[18]["t"] == "笑一笑" and by_s[18]["song"]  # 歌里的短句也补上 ♪
    assert by_s[28]["t"] == "天晴了空气中 都是成长的味道"
    assert 31 not in by_s  # 「…味道」补齐后，单独断出来的「道」去掉
    assert "song" not in by_s[0] and "song" not in by_s[40]  # 说话不动
    assert "song" not in by_s[33]  # 笑声不算歌词


def test_speech_not_taken_as_song():
    """反复说同一句、碰巧和儿歌里的一句对上，不算认出。"""
    kid = "[00:01.00]这是我的好朋友\n[00:02.00]唔啦啦 我的好朋友\n[00:03.00]这是我的好朋友\n"
    speech = [seg(i * 3, t) for i, t in enumerate(["这是我的好朋友子，", "我不是你的好朋友，", "这是我的好友，",
                                                   "这是我的好好友哦。", "然后我们来看下一个"])]
    out, songs = lyrics.correct(speech, FakeAPI({1: ("我的动物朋友", kid)}), log=lambda m: None)
    assert songs == [] and not any(s.get("song") for s in out)


def test_network_error_keeps_original():
    out, songs = lyrics.correct(SUNG, FakeAPI({}, fail=True), log=lambda m: None)
    assert songs == [] and [s["t"] for s in out] == [s["t"] for s in SUNG]


def test_clip_segments_cache(tmp_path, monkeypatch):
    """标题和渲染共用认歌结果：按起止缓存，改了起止重认；网络出错不缓存，下次再试。"""
    import copy

    from asoul_cut import render
    from asoul_cut.config import DEFAULTS
    from asoul_cut.session import Recording, save_json

    rec = Recording(src=tmp_path / "a.flv", work=tmp_path / "w", cfg=copy.deepcopy(DEFAULTS))
    save_json(rec.p("transcript.json"), {"segments": SUNG})
    calls = []

    def fake(segs, lib, log=print, raise_errors=False):
        calls.append(len(segs))
        if fail:
            raise OSError("读不了")
        return [dict(s, song="快乐女孩") for s in segs], [{"name": "快乐女孩", "artist": "歌手", "fixed": []}]

    monkeypatch.setattr(lyrics, "correct", fake)
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "歌手 - 快乐女孩.lrc").write_text(LRC, encoding="utf-8")
    rec.cfg["subtitle"]["lyrics_dir"] = str(tmp_path / "lib")
    c = {"id": "c01", "start": 9.0, "end": 30.0}
    fail = True
    segs, songs = render.clip_segments(rec, c, log=lambda m: None)
    assert songs == [] and not any(s.get("song") for s in segs) and not rec.has("clips/c01/lyrics.json")
    fail = False
    segs, songs = render.clip_segments(rec, c, log=lambda m: None)
    assert songs[0]["name"] == "快乐女孩" and all(s["song"] for s in segs)
    render.clip_segments(rec, c, log=lambda m: None)
    assert len(calls) == 2  # 第三次用缓存
    render.clip_segments(rec, dict(c, end=40.0), log=lambda m: None)
    assert len(calls) == 3  # 改了起止重认


def test_library_from_lrc_files(tmp_path):
    """歌词库：文件夹里的 .lrc（歌手 - 歌名），听出来的词有错字也认得出是哪首；空的文件夹什么都不做。"""
    (tmp_path / "儿歌").mkdir()
    (tmp_path / "儿歌" / "歌手 - 快乐女孩.lrc").write_text(LRC, encoding="utf-8")
    (tmp_path / "别的歌.lrc").write_text("[00:01.00]完全不相干的一句歌词\n[00:02.00]另外一句也不相干", encoding="utf-8")
    lib = lyrics.Library(tmp_path)
    assert [(s["name"], s["artist"]) for s in lib.songs] == [("快乐女孩", "歌手"), ("别的歌", "")]
    out, songs = lyrics.correct(SUNG, lib, log=lambda m: None)
    assert [s["name"] for s in songs] == ["快乐女孩"] and "不要咸咸的眼泪" in out[1]["t"] and out[1]["song"] == "快乐女孩"
    assert lyrics.Library(tmp_path / "没有").songs == []
