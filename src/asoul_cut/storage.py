"""工作目录的存储管理（审核界面「存储空间」页 /storage、asoul-cut storage）：每场直播占了多少，清掉能重新生成的文件。

能清的三类，都能从录播姬的录播文件重新做出来：
  previews  预览：previews/ 下的候选预览、成片效果预览。清过的场次打开时不再整场补，点开哪条补哪条（lazy_previews）
  clips     成片：clips/<id>/ 下出片记录的 .mp4。出片记录留着、标上 cleaned
            （审核页面写「已清理」），要用时重新出片（另记一条，旧记录不动）；同一文件名开头的字幕 .ass / .srt、卡片 PNG 不删
  audio     转写用的音频 audio.wav：字幕草稿、声纹注册要用时从录播里再提取（asr.ensure_audio），字幕微调的波形直接从录播里解
别的一律不动：审核结果、标题、简介、封面和候选画面、字幕草稿、转写和人工改的字、弹幕、话题、日志……
（candidates.json、transcript*.json、clips/<id>/ 下除了成片的别的文件）。

录播姬目录是录播姬的，这里不删也不算进占用；但重新生成要靠它，所以录播文件已经不在的场次默认不清（missing_src 才清）。
正在跟直播的场次不清；审核页面有任务（出片、预览、处理录播）排着或在做的场次由调用方传 busy 挡掉。

删除整场（trash）：和上面的清理不一样，审核结果、标题、出片记录全都跟着走，
所以不直接删：这场几个录播文件的工作目录整个挪进回收站（工作目录旁边的 <工作目录名>_trash，同一个盘、只是改名），
「恢复」原样挪回来，「彻底删除」才真删。录播姬目录里的录播不动（删了的场次还能在「处理录播」里重新处理）。
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Callable

from . import stream
from .config import resolve_path
from .session import Recording, load_json, save_json

KINDS: dict[str, dict] = {
    "previews": {"label": "预览", "desc": "审核页面里看的低清预览（候选预览、成片效果预览）。清了以后打开这场，点开哪条就在后台补哪条（几秒钟）"},
    "clips": {"label": "成片", "desc": "出片记录的视频文件。出片记录、字幕、封面都留着，页面上标「已清理」；"
                                       "要用时在「② 标题与出片」里重新渲染（另记一条），设置照原来的"},
    "audio": {"label": "转写音频", "desc": "转写时提取的 audio.wav（16k 单声道）。转写结果已经存好了，只有出字幕草稿、注册声纹时才用，"
                                         "用的时候从录播里再提取一遍（十几秒）"},
}
OTHER = "other"  # 留着不动的：审核结果、转写、标题、封面、字幕……
META = "storage.json"  # 每个录播的工作目录里记清理过什么：{"cleaned": [{at, kinds, files, bytes}, …]}
KEEP_LOG = 20  # storage.json 里最多留几次清理记录


def kind_of(rel: tuple[str, ...]) -> str:
    """工作目录里一个文件（相对路径拆成的几段）属于哪一类。"""
    name = rel[-1].lower()
    if rel[0] == "previews" and name.endswith(".mp4"):
        return "previews"
    if rel == ("audio.wav",):
        return "audio"
    if rel[0] == "clips" and len(rel) == 3 and name.endswith(".mp4"):
        return "clips"
    return OTHER


def _walk(work: Path):
    """工作目录下每个文件：(相对路径的几段, 路径, os.stat)。"""
    for d, _, files in os.walk(work):
        for n in files:
            p = Path(d) / n
            try:
                st = p.stat()
            except OSError:
                continue
            yield p.relative_to(work).parts, p, st


def scan(work: Path) -> dict:
    """一个工作目录各类占了多少：{"bytes": {类: 字节}, "files": {类: 个数}, "newest": 最近改动的时间}。
    硬链接是同一份数据，只算一次。"""
    out = {"bytes": {k: 0 for k in (*KINDS, OTHER)}, "files": {k: 0 for k in (*KINDS, OTHER)}, "newest": 0.0}
    seen = set()
    for rel, _, st in _walk(work):
        k = kind_of(rel)
        if st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            if key in seen:
                continue
            seen.add(key)
        out["bytes"][k] += st.st_size
        out["files"][k] += 1
        out["newest"] = max(out["newest"], st.st_mtime)
    return out


def history(work: Path) -> list[dict]:
    try:
        return list(load_json(work / META).get("cleaned") or [])
    except (OSError, ValueError, AttributeError):
        return []


def lazy_previews(rec: Recording) -> bool:
    """这个录播清过预览：打开这场时不再整场补，只补点开的那条（不然清完一打开又是一两个 G）。"""
    return any("previews" in (h.get("kinds") or []) for h in history(rec.work))


def _record(work: Path, entry: dict) -> None:
    try:
        doc = load_json(work / META)
    except (OSError, ValueError):
        doc = {}
    doc["cleaned"] = (list(doc.get("cleaned") or []) + [entry])[-KEEP_LOG:]
    save_json(work / META, doc)


# ---------- 按场列出来 ----------


def _info(r: Recording) -> dict:
    try:
        return r.meta.get("record_info", {})
    except (OSError, ValueError):
        return {}


def _cands(r: Recording) -> list[dict]:
    try:
        return load_json(r.work / "candidates.json").get("candidates") or []
    except (OSError, ValueError):
        return []


def _start(r: Recording) -> float:
    try:
        return stream.live_start(r)
    except (OSError, ValueError, KeyError):
        return 0.0


def _groups(cfg: dict) -> tuple[list[list[Recording]], list[Path]]:
    """工作目录按场归组（stream.groups，只转写过、正在跟的也算）；没有 meta.json 的目录单列（坏了 / 刚建出来）。"""
    root = resolve_path(cfg["paths"]["work_dir"])
    groups = [[r for r, _ in g] for g in stream.groups(cfg, all_recs=True)] if root.is_dir() else []
    known = {r.work.resolve() for g in groups for r in g}
    loose = sorted(d for d in root.iterdir() if d.is_dir() and d.resolve() not in known) if root.is_dir() else []
    return groups, loose


def _entry(g: list[Recording], busy: Callable[[list[str]], str] | None) -> dict:
    first = g[0]
    info = _info(first)
    sizes = {k: 0 for k in (*KINDS, OTHER)}
    newest, files, cleaned = 0.0, 0, []
    total = approved = 0
    for r in g:
        s = scan(r.work)
        for k, v in s["bytes"].items():
            sizes[k] += v
        files += sum(s["files"].values())
        newest = max(newest, s["newest"])
        cleaned += history(r.work)
        for c in _cands(r):
            if c.get("status") == "merged" or c.get("dropped"):
                continue
            total += 1
            approved += c.get("status") == "approved"
    rids = [r.id for r in g]
    live = any(stream.following(r) for r in g)
    src = [{"rid": r.id, "name": r.src.name, "exists": r.src.exists()} for r in g]
    dur = 0.0
    for r in g:
        try:
            dur += float(r.duration or 0)  # 正在跟直播的按正在写的录播重新量（meta 里是开始跟时的几秒）
        except (OSError, ValueError, KeyError):
            pass
    return {
        "id": first.id, "rids": rids, "name": info.get("name", ""), "title": info.get("title") or first.src.stem,
        "start": round(_start(first), 3) or None, "duration": round(dur, 1), "files": len(g),
        "live": live, "busy": (busy(rids) if busy else "") or "", "src": src, "src_ok": all(x["exists"] for x in src),
        "cands": total, "approved": approved,
        "bytes": sizes, "total": sum(sizes.values()), "cleanable": sum(sizes[k] for k in KINDS), "file_count": files,
        "newest": round(newest, 3) or None, "cleaned": max(cleaned, key=lambda h: h.get("at") or 0) if cleaned else None,
    }


def streams(cfg: dict, busy: Callable[[list[str]], str] | None = None) -> dict:
    """存储空间页面：工作目录在哪、所在的盘还剩多少、各类一共多少、每场一条（新的在前）。
    busy(rids)：这场有任务排着或在做就返回原因（审核界面的队列），清理时跳过。"""
    root = resolve_path(cfg["paths"]["work_dir"])
    groups, loose = _groups(cfg)
    rows = [_entry(g, busy) for g in groups]
    for d in loose:  # 没有 meta.json：不知道录播在哪，只列占用、不让清
        s = scan(d)
        rows.append({"id": d.name, "rids": [d.name], "name": "", "title": d.name, "start": None, "duration": 0, "files": 1,
                     "live": False, "busy": "", "src": [], "src_ok": False, "broken": True,
                     "cands": 0, "approved": 0, "bytes": s["bytes"], "total": sum(s["bytes"].values()),
                     "cleanable": sum(s["bytes"][k] for k in KINDS), "file_count": sum(s["files"].values()),
                     "newest": round(s["newest"], 3) or None, "cleaned": None})
    rows.sort(key=lambda x: -(x["start"] or x["newest"] or 0))
    totals = {k: sum(x["bytes"][k] for x in rows) for k in (*KINDS, OTHER)}
    disk = None
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        u = shutil.disk_usage(probe)
        disk = {"drive": Path(probe.anchor or probe).drive or str(probe.anchor), "free": u.free, "total": u.total}
    except OSError:
        pass
    return {"root": str(root), "disk": disk, "totals": totals, "total": sum(totals.values()), "streams": rows,
            "kinds": [{"key": k, **v} for k, v in KINDS.items()],
            "trash_root": str(trash_root(cfg)), "trash": trash_list(cfg)}  # 回收站（删除整场挪进去的）


# ---------- 清理 ----------


def _unlink(p: Path, failed: list, work: Path) -> bool:
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as e:  # 正在播放 / 被别的程序占着
        failed.append({"file": p.relative_to(work).as_posix(), "why": f"删不掉（可能正在播放或被占用）：{e.strerror or e}"})
        return False


def clean_rec(r: Recording, kinds: set[str], dry_run: bool = False) -> dict:
    """清一个录播文件的工作目录里选中的几类。返回 {files, bytes, failed: [{file, why}]}。"""
    from . import render, store

    out = {"files": 0, "bytes": 0, "failed": []}
    plan: dict[str, list[tuple[Path, int]]] = {k: [] for k in KINDS}
    seen = set()
    for rel, p, st in _walk(r.work):
        k = kind_of(rel)
        if k in kinds:
            size = st.st_size
            if st.st_nlink > 1:  # 硬链接是同一份数据：只算一次
                size = 0 if (st.st_dev, st.st_ino) in seen else size
                seen.add((st.st_dev, st.st_ino))
            plan[k].append((p, size))

    def take(p: Path, size: int) -> bool:
        if dry_run or _unlink(p, out["failed"], r.work):
            out["files"] += 1
            out["bytes"] += size
            return True
        return False

    for p, size in plan["previews"]:
        take(p, size)
    for p, size in plan["audio"]:
        take(p, size)

    if plan["clips"]:
        by_cid: dict[str, list[tuple[Path, int]]] = {}
        for p, size in plan["clips"]:
            by_cid.setdefault(p.relative_to(r.work).parts[1], []).append((p, size))
        cands = {c["id"]: c for c in _cands(r)}
        for cid, items in by_cid.items():
            c = cands.get(cid)
            if c and not dry_run and not isinstance(c.get("outputs"), list):
                # 老候选的出片记录是按文件补出来的（render._legacy）：先写进候选，不然文件一删记录也没了
                def fix(x: dict):
                    if not isinstance(x.get("outputs"), list):
                        x["outputs"] = render.outputs(r, x)
                        x["out_seq"] = max([int(x.get("out_seq") or 0)] + [int(o.get("n") or 0) for o in x["outputs"]])

                store.update(r, cid, fix)
            gone = []
            for p, size in items:
                if take(p, size):
                    gone.append(p.relative_to(r.work).as_posix())
            if c and gone and not dry_run:
                now = round(time.time(), 3)

                def mark(x: dict, gone=set(gone), now=now):
                    for o in x.get("outputs") or []:
                        if o.get("file") in gone:
                            o["cleaned"] = now

                store.update(r, cid, mark)
    if not dry_run and out["files"]:
        _record(r.work, {"at": round(time.time(), 3), "kinds": [k for k in KINDS if k in kinds], "files": out["files"], "bytes": out["bytes"]})
    return out


def clean(cfg: dict, ids: list[str], kinds: list[str] | set[str], missing_src: bool = False, dry_run: bool = False,
          busy: Callable[[list[str]], str] | None = None) -> dict:
    """清选中的几场（ids 里写场次里任意一个录播文件的编号都行）。不清的场次写在 skipped 里、说清楚为什么。
    返回 {dry_run, kinds, files, bytes, streams: [{id, title, files, bytes, failed}], skipped: [{id, title, why}]}。"""
    kinds = {k for k in kinds if k in KINDS}
    if not kinds:
        raise ValueError("选一下要清哪几类：" + "、".join(v["label"] for v in KINDS.values()))
    want = set(ids)
    groups, _ = _groups(cfg)
    res = {"dry_run": dry_run, "kinds": [k for k in KINDS if k in kinds], "files": 0, "bytes": 0, "streams": [], "skipped": []}
    found = set()
    for g in groups:
        rids = [r.id for r in g]
        if not want & set(rids):
            continue
        found |= want & set(rids)
        title = _info(g[0]).get("title") or g[0].id
        why = ""
        if any(stream.following(r) for r in g):
            why = "正在跟直播：下播收尾以后再清"
        elif busy and busy(rids):
            why = busy(rids)
        elif not missing_src and not all(r.src.exists() for r in g):
            why = "录播文件不在了（录播姬目录里删了或挪走了），清了就没法重新生成；确定要清就勾上「录播已经不在的也清」"
        if why:
            res["skipped"].append({"id": g[0].id, "title": title, "why": why})
            continue
        row = {"id": g[0].id, "title": title, "files": 0, "bytes": 0, "failed": []}
        for r in g:
            got = clean_rec(r, kinds, dry_run)
            for k in ("files", "bytes"):
                row[k] += got[k]
            row["failed"] += [{**x, "rid": r.id} for x in got["failed"]]
        res["files"] += row["files"]
        res["bytes"] += row["bytes"]
        res["streams"].append(row)
    for rid in sorted(want - found):
        res["skipped"].append({"id": rid, "title": rid, "why": "没有这场（或者工作目录里没有 meta.json）"})
    return res


# ---------- 删除整场（挪进回收站）、恢复、彻底删除 ----------

TRASH_META = "trash.json"  # 回收站里每一份旁边记的：哪场、什么时候删的、多大、有几条片段


def trash_root(cfg: dict) -> Path:
    """回收站：工作目录旁边的 <工作目录名>_trash（和工作目录同一个盘，挪进去只是改名，不复制）。"""
    root = resolve_path(cfg["paths"]["work_dir"])
    return root.with_name(root.name + "_trash")


def _key_dir(cfg: dict, key: str) -> Path:
    """回收站里的一份（key 是它的目录名）；不是回收站里的直接子目录（../ 之类）报错。"""
    if not key or Path(key).name != key or key.startswith("."):
        raise ValueError(f"回收站里没有「{key}」")
    d = trash_root(cfg) / key
    if not d.is_dir():
        raise ValueError(f"回收站里没有「{key}」（可能已经恢复或彻底删除了）")
    return d


def _move_all(pairs: list[tuple[Path, Path]]) -> str:
    """把几个目录按顺序挪走（同一个盘是改名）；有一个挪不动（里面有文件正被占用）就把已经挪走的挪回去，返回原因。"""
    done: list[tuple[Path, Path]] = []
    for a, b in pairs:
        try:
            os.replace(a, b)
        except OSError as e:
            for x, y in reversed(done):
                try:
                    os.replace(y, x)
                except OSError:
                    pass
            return f"{a.name} 里有文件正被占用（审核页面正在播放这场的视频、或者别的程序开着），关掉再删：{e.strerror or e}"
        done.append((a, b))
    return ""


def trash(cfg: dict, ids: list[str], dry_run: bool = False, busy: Callable[[list[str]], str] | None = None) -> dict:
    """删除整场（ids 写场次里任意一个录播文件的编号都行；没有 meta.json 的目录写目录名）：这场所有录播文件的工作目录
    挪进回收站的一份 <删除时间>-<场次编号>/，旁边 trash.json 记是哪场。正在跟直播、有任务在做的跳过。
    返回 {dry_run, files, bytes, streams: [{id, title, files, bytes, key}], skipped: [{id, title, why}]}。"""
    want = set(ids)
    groups, loose = _groups(cfg)
    res = {"dry_run": dry_run, "files": 0, "bytes": 0, "streams": [], "skipped": []}
    targets = []  # (场次的那一行 _entry, 要挪的工作目录)
    found = set()
    for g in groups:
        rids = [r.id for r in g]
        if want & set(rids):
            found |= want & set(rids)
            targets.append((_entry(g, busy), [r.work for r in g], g))
    for d in loose:
        if d.name in want:
            found.add(d.name)
            s = scan(d)
            row = {"id": d.name, "rids": [d.name], "name": "", "title": d.name, "start": None, "files": 1, "live": False,
                   "busy": "", "cands": 0, "approved": 0, "total": sum(s["bytes"].values()),
                   "file_count": sum(s["files"].values()), "broken": True}
            targets.append((row, [d], []))
    for rid in sorted(want - found):
        res["skipped"].append({"id": rid, "title": rid, "why": "没有这场"})
    root = trash_root(cfg)
    for row, dirs, g in targets:
        why = ("正在跟直播：下播收尾以后再删" if any(stream.following(r) for r in g)
               else (busy(row["rids"]) if busy and not row.get("broken") else ""))
        if why:
            res["skipped"].append({"id": row["id"], "title": row["title"], "why": why})
            continue
        out = {"id": row["id"], "title": row["title"], "files": len(dirs), "bytes": row["total"], "key": ""}
        if not dry_run:
            key = time.strftime("%Y%m%d-%H%M%S") + "-" + row["id"]
            n = 1
            while (root / key).exists():
                n += 1
                key = time.strftime("%Y%m%d-%H%M%S") + f"-{row['id']}-{n}"
            dest = root / key
            dest.mkdir(parents=True)
            err = _move_all([(d, dest / d.name) for d in dirs])
            if err:
                shutil.rmtree(dest, ignore_errors=True)
                res["skipped"].append({"id": row["id"], "title": row["title"], "why": err})
                continue
            save_json(dest / TRASH_META, {
                "at": round(time.time(), 3), "id": row["id"], "rids": [d.name for d in dirs], "name": row.get("name", ""),
                "title": row["title"], "start": row.get("start"), "cands": row.get("cands", 0), "approved": row.get("approved", 0),
                "bytes": row["total"], "file_count": row.get("file_count", 0),
                "broken": bool(row.get("broken"))})
            out["key"] = key
        res["files"] += out["files"]
        res["bytes"] += out["bytes"]
        res["streams"].append(out)
    return res


def trash_list(cfg: dict) -> list[dict]:
    """回收站里的每一份（新删的在前）：{key, at, id, title, name, start, files, cands, approved, bytes, rids}。"""
    root = trash_root(cfg)
    out = []
    for d in sorted(root.iterdir()) if root.is_dir() else []:
        if not d.is_dir():
            continue
        try:
            m = load_json(d / TRASH_META)
        except (OSError, ValueError):  # 没有 trash.json（手动放进来的）：按目录列
            m = {"title": d.name}
        rids = [x.name for x in d.iterdir() if x.is_dir()]
        out.append({"key": d.name, "at": m.get("at") or d.stat().st_mtime, "id": m.get("id") or d.name,
                    "title": m.get("title") or d.name, "name": m.get("name", ""), "start": m.get("start"),
                    "files": len(rids), "rids": rids, "cands": m.get("cands", 0), "approved": m.get("approved", 0),
                    "bytes": m.get("bytes", 0)})
    return sorted(out, key=lambda x: -(x["at"] or 0))


def restore(cfg: dict, key: str) -> dict:
    """把回收站里的一份原样挪回工作目录。工作目录里已经有同名的（删了以后又处理过这个录播）不覆盖，留在回收站里、写进 conflicts。
    返回 {restored: [录播编号], conflicts: [录播编号], left: 回收站里这份还剩几个}。"""
    d = _key_dir(cfg, key)
    work = resolve_path(cfg["paths"]["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    restored, conflicts = [], []
    for x in sorted(p for p in d.iterdir() if p.is_dir()):
        if (work / x.name).exists():
            conflicts.append(x.name)
            continue
        err = _move_all([(x, work / x.name)])
        if err:
            raise ValueError(err)
        restored.append(x.name)
    left = sum(p.is_dir() for p in d.iterdir())
    if not left:
        shutil.rmtree(d, ignore_errors=True)
    return {"restored": restored, "conflicts": conflicts, "left": left}


def purge(cfg: dict, keys: list[str] | None = None, everything: bool = False, older_days: float | None = None) -> dict:
    """彻底删除回收站里的几份（everything：整个回收站；older_days：删了 N 天以上的）。返回 {removed, bytes, failed: [{key, why}]}。"""
    items = trash_list(cfg)
    if not everything:
        want = set(keys or [])
        cut = time.time() - older_days * 86400 if older_days is not None else None
        items = [x for x in items if x["key"] in want or (cut is not None and (x["at"] or 0) < cut)]
    res = {"removed": 0, "bytes": 0, "failed": []}
    for x in items:
        d = _key_dir(cfg, x["key"])
        errs: list[str] = []
        shutil.rmtree(d, onexc=lambda fn, p, e: errs.append(f"{Path(p).name}：{getattr(e, 'strerror', '') or e}"))
        if errs or d.exists():
            res["failed"].append({"key": x["key"], "why": "有文件删不掉（正被占用）：" + "；".join(errs[:3])})
            continue
        res["removed"] += 1
        res["bytes"] += x["bytes"] or 0
    return res


def gb(n: int | float) -> str:
    """字节数写成给人看的：1.23 GB / 456 MB / 12 KB。"""
    if n >= 1e9:
        return f"{n / 1e9:.2f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e3:.0f} KB"


def cli(cfg: dict, a) -> None:
    """asoul-cut storage：列每场占了多少；clean 清选中的（默认只看会清多少，加 --yes 才真删）；
    delete 删除整场（挪进回收站）、trash 看回收站、restore 恢复、purge 彻底删除。"""
    from datetime import datetime

    if a.action in ("delete", "trash", "restore", "purge"):
        _cli_trash(cfg, a)
        return
    if a.action == "list":
        d = streams(cfg)
        disk = d["disk"]
        print(f"工作目录 {d['root']}：一共 {gb(d['total'])}"
              + (f"（{disk['drive']} 还剩 {gb(disk['free'])}）" if disk else ""))
        print("  " + "  ".join(f"{v['label']} {gb(d['totals'][k])}" for k, v in KINDS.items())
              + f"  其他（不清）{gb(d['totals'][OTHER])}")
        for x in d["streams"]:
            when = datetime.fromtimestamp(x["start"]).strftime("%m-%d %H:%M") if x["start"] else "     ?     "
            tags = [t for t, on in (("正在跟直播", x["live"]), ("录播不在了", not x["src_ok"] and not x.get("broken")),
                                    ("没有 meta.json", x.get("broken"))) if on]
            sizes = " ".join(f"{KINDS[k]['label']}{gb(x['bytes'][k]):>9}" for k in KINDS)
            print(f"  {x['id']:<26} {when}  {gb(x['total']):>9}  {sizes}  {x['name']} {x['title'][:24]}"
                  + (f"  〔{'、'.join(tags)}〕" if tags else ""))
        print("清理：asoul-cut storage clean <场次编号…> [--kinds previews,clips,audio]（默认只看会清多少，加 --yes 才删）")
        return
    ids = list(a.ids)
    if a.older_days is not None:
        cut = time.time() - a.older_days * 86400
        ids += [x["id"] for x in streams(cfg)["streams"] if (x["start"] or x["newest"] or 0) < cut]
    if not ids:
        raise SystemExit("写上要清的场次编号（asoul-cut storage 能看），或者 --older-days N 清 N 天前的")
    kinds = [k.strip() for k in (a.kinds or "previews,clips").split(",") if k.strip()]
    bad = [k for k in kinds if k not in KINDS]
    if bad:
        raise SystemExit(f"不认识的类别 {'、'.join(bad)}：可选 " + "、".join(f"{k}（{v['label']}）" for k, v in KINDS.items()))
    res = clean(cfg, ids, kinds, missing_src=a.missing_src, dry_run=not a.yes)
    for x in res["streams"]:
        print(f"  {x['id']} {x['title'][:30]}：{'会清' if res['dry_run'] else '清了'} {x['files']} 个文件 {gb(x['bytes'])}")
        for f in x["failed"]:
            print(f"    没删掉 {f['file']}：{f['why']}")
    for x in res["skipped"]:
        print(f"  跳过 {x['id']} {x['title'][:30]}：{x['why']}")
    print(("一共会清" if res["dry_run"] else "一共清了") + f" {res['files']} 个文件 {gb(res['bytes'])}"
          + ("（只是看看，加 --yes 才真删）" if res["dry_run"] else ""))


def _cli_trash(cfg: dict, a) -> None:
    """asoul-cut storage delete / trash / restore / purge。"""
    from datetime import datetime

    when = lambda t: datetime.fromtimestamp(t).strftime("%m-%d %H:%M") if t else "?"  # noqa: E731
    if a.action == "trash":
        items = trash_list(cfg)
        print(f"回收站 {trash_root(cfg)}：{len(items)} 场，{gb(sum(x['bytes'] or 0 for x in items))}")
        for x in items:
            print(f"  {x['key']:<44} {when(x['at'])} 删的  {gb(x['bytes'] or 0):>9}  {x['name']} {x['title'][:24]}"
                  f"（{x['files']} 个录播文件，片段 {x['cands']} 条、通过 {x['approved']}）")
        print("恢复：asoul-cut storage restore <key>；彻底删除：asoul-cut storage purge <key…> / --all / --older-days N --yes")
        return
    if a.action == "restore":
        if not a.ids:
            raise SystemExit("写上要恢复的那一份（asoul-cut storage trash 第一列）")
        for key in a.ids:
            try:
                got = restore(cfg, key)
            except ValueError as e:
                print(f"  {key}：{e}")
                continue
            print(f"  {key}：恢复了 {len(got['restored'])} 个录播文件的工作目录"
                  + (f"；{'、'.join(got['conflicts'])} 工作目录里已经有了（删了以后又处理过），留在回收站里" if got["conflicts"] else ""))
        return
    if a.action == "purge":
        items = trash_list(cfg)
        if not items:
            print(f"回收站是空的（{trash_root(cfg)}）")
            return
        if a.all:
            pick = items
        else:
            cut = time.time() - a.older_days * 86400 if a.older_days is not None else None
            pick = [x for x in items if x["key"] in set(a.ids) or (cut is not None and (x["at"] or 0) < cut)]
        if not pick:
            raise SystemExit("写上要彻底删除的那几份（asoul-cut storage trash 第一列），或者 --all / --older-days N")
        if not a.yes:
            for x in pick:
                print(f"  会彻底删除 {x['key']}  {gb(x['bytes'] or 0)}  {x['title'][:30]}")
            print(f"一共 {len(pick)} 份 {gb(sum(x['bytes'] or 0 for x in pick))}，删了找不回来（只是看看，加 --yes 才删）")
            return
        res = purge(cfg, [x["key"] for x in pick])
        for f in res["failed"]:
            print(f"  {f['key']}：{f['why']}")
        print(f"彻底删除了 {res['removed']} 份，腾出 {gb(res['bytes'])}")
        return
    # delete
    ids = list(a.ids)
    if not ids:
        raise SystemExit("写上要删除的场次编号（asoul-cut storage 第一列，写这场任意一个录播文件的编号都行）")
    res = trash(cfg, ids, dry_run=not a.yes)
    for x in res["streams"]:
        print(f"  {x['id']} {x['title'][:30]}：{'会删除' if res['dry_run'] else '挪进了回收站'}（{x['files']} 个录播文件，{gb(x['bytes'])}）")
    for x in res["skipped"]:
        print(f"  跳过 {x['id']} {x['title'][:30]}：{x['why']}")
    if res["dry_run"]:
        print("审核结果、标题、出片记录会一起挪进回收站（录播姬目录里的录播不动）；只是看看，加 --yes 才删")
    else:
        print(f"挪进了回收站 {trash_root(cfg)}，能恢复：asoul-cut storage trash 看、restore <key> 恢复")
