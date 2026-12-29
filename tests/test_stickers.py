"""表情库：导入转 PNG、缩小、去重、zip 批量导入、分组、改名、删了挪进 .trash、路径不出库；审核界面的接口。"""

import io
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_styles import _app_cfg

from asoul_cut import stickers


def _png(size=(64, 64), color=(255, 0, 0, 255), fmt="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA" if fmt != "JPEG" else "RGB", size, color if fmt != "JPEG" else color[:3]).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
def cfg(tmp_path):
    return {"cover": {"stickers": str(tmp_path / "lib")}}


def test_add_normalizes_and_dedupes(cfg, tmp_path):
    r = stickers.add(cfg, "乃琳", "哭哭.webp", _png((2000, 1000), fmt="WEBP"))
    assert r["status"] == "added" and r["path"] == "乃琳/哭哭.png" and (r["w"], r["h"]) == (1024, 512)
    with Image.open(tmp_path / "lib" / "乃琳" / "哭哭.png") as im:
        assert im.format == "PNG" and im.mode == "RGBA"
    assert stickers.add(cfg, "乃琳", "又一张.png", _png((2000, 1000), fmt="WEBP"))["status"] == "same"  # 内容一样不重复加
    r2 = stickers.add(cfg, "乃琳", "哭哭.png", _png(color=(0, 255, 0, 255)))
    assert r2["path"] == "乃琳/哭哭_2.png"  # 同名不同图：加个编号
    assert stickers.add(cfg, "乃琳", "x.jpg", _png(fmt="JPEG"))["status"] == "added"
    with pytest.raises(ValueError, match="不是能用的图片"):
        stickers.add(cfg, "乃琳", "坏.png", b"not an image")
    with pytest.raises(ValueError, match="组名"):
        stickers.add(cfg, "../外面", "a.png", _png())


def test_zip_import_and_groups(cfg, tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("包/嘉然/笑.png", _png(color=(1, 2, 3, 255)))
        z.writestr("包/嘉然/../../../逃出去.png", _png(color=(4, 5, 6, 255)))
        z.writestr("贝拉/酷.gif", _png(color=(7, 8, 9, 255), fmt="GIF"))
        z.writestr("说明.txt", b"hello")
        z.writestr("顶层.png", _png(color=(9, 9, 9, 255)))
    res = stickers.import_bytes(cfg, "图片", "表情包.zip", buf.getvalue(), zip_groups=True)
    paths = sorted(x["path"] for x in res["added"])
    assert paths == ["嘉然/笑.png", "图片/逃出去.png", "图片/顶层.png", "贝拉/酷.png"]  # 「..」当不了组名，进默认的组
    assert not (tmp_path / "逃出去.png").exists() and all(".." not in p for p in paths)
    d = stickers.listing(cfg)
    assert {g["name"] for g in d["groups"]} >= {"嘉然", "贝拉", "图片"}
    # 不按文件夹分组：都进 group
    res2 = stickers.import_bytes(cfg, "全进这", "b.zip", buf.getvalue())
    assert {x["path"].split("/")[0] for x in res2["added"]} == {"全进这"}


def test_resolve_never_leaves_library(cfg, tmp_path):
    stickers.add(cfg, "组", "a.png", _png())
    (tmp_path / "secret.png").write_bytes(_png())
    assert stickers.resolve(cfg, "组/a.png").name == "a.png"
    for bad in ("../secret.png", "组/../../secret.png", str(tmp_path / "secret.png"), "组/a.txt", "", ".trash/x.png", "a/b/c.png"):
        assert stickers.resolve(cfg, bad) is None, bad
    assert stickers.path_of(cfg, "lib:组/a.png") and stickers.path_of(cfg, "file:" + str(tmp_path / "secret.png"), allow_file=False) is None
    assert stickers.src_of(cfg, tmp_path / "lib" / "组" / "a.png") == "lib:组/a.png"


def test_manage_trash_move_rename(cfg, tmp_path):
    stickers.add(cfg, "组", "a.png", _png(color=(1, 1, 1, 255)))
    stickers.add(cfg, "组", "b.png", _png(color=(2, 2, 2, 255)))
    assert stickers.move(cfg, ["组/a.png"], "新组") == 1 and (tmp_path / "lib" / "新组" / "a.png").exists()
    assert stickers.rename(cfg, "新组/a.png", "改名了") == "新组/改名了.png"
    stickers.add(cfg, "新组", "x.png", _png(color=(3, 3, 3, 255)))
    with pytest.raises(ValueError, match="已经有"):
        stickers.rename(cfg, "新组/x.png", "改名了")
    assert stickers.remove(cfg, ["组/b.png", "组/没有.png"]) == 1
    assert not (tmp_path / "lib" / "组" / "b.png").exists() and list((tmp_path / "lib" / ".trash").iterdir())
    assert ".trash" not in {g["name"] for g in stickers.listing(cfg)["groups"]}
    assert stickers.rename_group(cfg, "新组", "改名的组") == "改名的组"
    assert stickers.drop_group(cfg, "改名的组") == 2 and not (tmp_path / "lib" / "改名的组").exists()
    assert stickers.make_group(cfg, "空组") == "空组"
    png = stickers.thumb(cfg, "组/没有.png", 100)
    assert png is None


# ---------- 内置表情包：只读，按成员 / 系列分组；收藏置顶 ----------

MEMBERS = ["嘉然", "贝拉", "乃琳", "A-SOUL"]


def _meme(tmp_path):
    """照 assets/meme 的样子摆一个小的：<账号>/<系列>/<文件>，带 _封面.png、__动态.gif、直播间表情。"""
    d = tmp_path / "meme"
    files = {
        "乃琳Queen/10280_2026乃琳的酒馆/_封面.png": (9, 9, 9, 255),
        "乃琳Queen/10280_2026乃琳的酒馆/01_2026乃琳的酒馆_调教警告__146778.png": (1, 0, 0, 255),
        "乃琳Queen/10280_2026乃琳的酒馆/02_2026乃琳的酒馆_私密马赛__146779.png": (2, 0, 0, 255),
        "乃琳Queen/10280_2026乃琳的酒馆/02_2026乃琳的酒馆_私密马赛__146779__动态.gif": (3, 0, 0, 255),
        "乃琳Queen/333_乃琳Queen/_封面.png": (9, 9, 9, 255),
        "乃琳Queen/333_乃琳Queen/01_乃琳Queen_MUA!__5442.png": (4, 0, 0, 255),
        "乃琳Queen/直播间_31110_UP主大表情/01_奶淇琳__46038.png": (5, 0, 0, 255),
        "嘉然今天吃什么/245_嘉然今天吃什么/01_嘉然_mua__4057.png": (6, 0, 0, 255),
        "A-SOUL_Official/3799_阿草和TA的朋友们/01_阿草和TA的朋友们_收到__52832.png": (7, 0, 0, 255),
        "乃琳Queen/10280_2026乃琳的酒馆/说明.txt": None,
    }
    for rel, color in files.items():
        f = d / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"hi" if color is None else _png((162, 162), color, "GIF" if f.suffix == ".gif" else "PNG"))
    return d


@pytest.fixture
def mcfg(tmp_path):
    return {"cover": {"stickers": str(tmp_path / "lib"), "meme": str(_meme(tmp_path)), "width": 1920, "height": 1080}}


def test_pins_order_rename_drop(mcfg, tmp_path):
    assert stickers.pins(mcfg) == []
    for g in ("甲", "乙"):
        stickers.make_group(mcfg, g)
    assert stickers.set_pin(mcfg, "lib:甲") == ["lib:甲"]
    assert stickers.set_pin(mcfg, "lib:乙") == ["lib:甲", "lib:乙"]  # 新收藏的排后面
    assert stickers.set_pin(mcfg, "lib:甲") == ["lib:乙", "lib:甲"]  # 再收藏一次挪到最后
    stickers.rename_group(mcfg, "甲", "我的图")
    assert stickers.pins(mcfg) == ["lib:乙", "lib:我的图"]
    stickers.drop_group(mcfg, "我的图")
    assert stickers.pins(mcfg) == ["lib:乙"]
    for bad in ("x", "lib:../a", "别的:甲", "lib:.trash"):
        with pytest.raises(ValueError, match="收藏的要是"):
            stickers.set_pin(mcfg, bad)
    assert (tmp_path / "lib" / ".prefs.json").is_file()
