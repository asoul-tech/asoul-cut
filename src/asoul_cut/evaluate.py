"""选片评测：AI 挑的片段和人定的比，漏了多少、挑错多少、边界差多少。

标准答案来自审核结果，不另外标：
- 「这场标完了」的场次（审核页面顶栏，store.set_labeled：候选都审过、AI 漏掉的好片段也用「＋ 新建片段」补上了）：
  好片段 = 通过的候选（人最后定的起止）+ 人工新建、没驳回的；AI 的候选 = 不是人工新建的（用 AI 给的起止 ai_range）。
  AI 的候选按 IoU 和好片段一对一配对（从最像的配起，IoU ≥ --iou 才算配上）：
  · 召回 = 配上的好片段 / 好片段（「每小时前 k 条」= 只看 AI 分最高的那几条时的召回）
  · 精确 = 配上的 AI 候选 / AI 候选；驳回原因是看不懂、开头晚、结尾早、重复、不能发的不算（feedback.label 是 None）
  · 边界误差 = 配上的那些 AI 起止和人定的差多少秒
  · 漏掉的 = 没配上的好片段（多半是人工新建的：AI 根本没挑到）
- 没标完的场次：没审的不能当成不好（没看过），只数审过的里通过了多少（按来源分）。

改提示词、换模型、调 per_window 之前先跑一次记下来，改完在副本上重跑选片（别在 data/work 上试）、用 --pred 拿新的候选对同一份答案再跑一次。
调的时候留一两场一直不看（--holdout），最后拿它们核对，免得只是调得刚好适合那几场。
"""

from __future__ import annotations

import json
from pathlib import Path

from . import feedback, media, store, stream
from .session import Recording, load_json

KS = (3, 5, 8)  # 每小时前 k 条


def _span(c: dict, off: float, ai: bool) -> tuple[float, float]:
    r = c.get("ai_range") if ai else None
    s, e = (r if r else (c["start"], c["end"]))
    return off + float(s), off + float(e)


def iou(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = min(a[1], b[1]) - max(a[0], b[0])
    if inter <= 0:
        return 0.0
    return inter / (max(a[1], b[1]) - min(a[0], b[0]))


def match(preds: list[tuple[float, float]], truths: list[tuple[float, float]], thr: float) -> list[tuple[int, int, float]]:
    """一对一配对：所有 (AI, 好片段) 按 IoU 从大到小，两边都还没配过、IoU ≥ thr 就配上。返回 [(AI 下标, 好片段下标, IoU)]。"""
    pairs = sorted(((iou(p, t), i, j) for i, p in enumerate(preds) for j, t in enumerate(truths)), reverse=True)
    used_p, used_t, out = set(), set(), []
    for v, i, j in pairs:
        if v < thr:
            break
        if i in used_p or j in used_t:
            continue
        used_p.add(i)
        used_t.add(j)
        out.append((i, j, v))
    return out


def _rank_key(c: dict) -> tuple:
    return (-(c.get("score") or 0), -(c.get("llm_score") or 0), c["start"])


def session(group: list[tuple[Recording, float]], thr: float = 0.3, pred: list[dict] | None = None) -> dict:
    """一场直播的评测。pred：拿别的一份候选（另一次选片的 candidates.json，只能是单文件的场次）当 AI 的答案。"""
    t0 = group[0][1]
    docs = [(r, round(t - t0, 3), store.load(r)) for r, t in group]
    first = group[0][0]
    info = first.meta.get("record_info", {})
    hours = max((max(off + r.duration for r, off, _ in docs)) / 3600, 1e-6)
    every = [(c, off) for r, off, d in docs for c in d["candidates"] if c.get("status") != "merged"]
    labeled = all(d.get("labeled") for _, _, d in docs)
    out = {"id": first.id, "name": info.get("name", ""), "title": info.get("title", ""),
           "date": info.get("start_time", "")[:10], "hours": round(hours, 2), "labeled": labeled}
    every = [(c, off) for c, off in every if c.get("source") != "collection"]  # 合集是拿别的候选拼的，不是一个时刻
    ai_all = [(c, off) for c, off in every if c.get("source") != "manual"]
    # 审过的里通过了多少（标没标完都能算）
    by_src: dict[str, dict] = {}
    for c, _ in ai_all:
        x = by_src.setdefault(c.get("source") or "llm", {"n": 0, "approved": 0, "rejected": 0, "negative": 0, "pending": 0})
        x["n"] += 1
        st = c.get("status")
        x["approved" if st == "approved" else "rejected" if st == "rejected" else "pending"] += 1
        x["negative"] += feedback.label(c) == 0
    out["by_source"] = by_src
    out["reasons"] = {}
    for c, _ in ai_all:
        if c.get("status") == "rejected":
            k = c.get("reject_reason") or ""
            out["reasons"][k] = out["reasons"].get(k, 0) + 1
    if not labeled:
        return out
    truths = [(c, off) for c, off in every
              if c.get("status") == "approved" or (c.get("source") == "manual" and c.get("status") != "rejected")]
    if pred is not None:
        if len(docs) > 1:
            raise ValueError("--pred 只能用在只有一个录播文件的场次")
        preds = [(c, 0.0) for c in pred if c.get("source") != "manual" and c.get("status") != "merged"]
        ai_bounds = False  # 另一次选片的结果：没人改过，就用它的起止
    else:
        preds, ai_bounds = ai_all, True
    # 精确率不算这些：驳回了但不是因为不好（边界、重复、不能发）
    scored = [(c, off) for c, off in preds if not (c.get("status") == "rejected" and feedback.label(c) is None)]
    shown = [(c, off) for c, off in scored if not c.get("dropped")]
    T = [_span(c, off, False) for c, off in truths]

    def run(cands: list[tuple[dict, float]]) -> tuple[list, list]:
        P = [_span(c, off, ai_bounds) for c, off in cands]
        return P, match(P, T, thr)

    P, m = run(shown)
    hit_t = {j for _, j, _ in m}
    errs_s = sorted(abs(P[i][0] - T[j][0]) for i, j, _ in m)
    errs_e = sorted(abs(P[i][1] - T[j][1]) for i, j, _ in m)
    med = (lambda xs: round(xs[len(xs) // 2], 1) if xs else None)
    out.update({
        "truths": len(T), "preds": len(shown), "preds_all": len(scored), "matched": len(m),
        "recall": round(len(m) / len(T), 3) if T else None,
        "precision": round(len(m) / len(shown), 3) if shown else None,
        "recall_all": round(len(run(scored)[1]) / len(T), 3) if T else None,  # 连落选的也算上
        "start_err": med(errs_s), "end_err": med(errs_e),
        "start_mean": round(sum(errs_s) / len(errs_s), 1) if errs_s else None,
        "end_mean": round(sum(errs_e) / len(errs_e), 1) if errs_e else None,
        "missed": [{"at": round(T[j][0], 1), "end": round(T[j][1], 1), "title": truths[j][0].get("chosen_title") or truths[j][0].get("title", ""),
                    "manual": truths[j][0].get("source") == "manual"} for j in range(len(T)) if j not in hit_t],
    })
    ranked = sorted(shown, key=lambda x: _rank_key(x[0]))
    for k in KS:
        top = ranked[:max(1, round(k * hours))]
        out[f"recall@{k}"] = round(len(run(top)[1]) / len(T), 3) if T else None
    return out


def _sum(rows: list[dict]) -> dict:
    """几场合起来（按条数加总，不是各场的平均）。"""
    lab = [r for r in rows if r["labeled"]]
    t = sum(r["truths"] for r in lab)
    p = sum(r["preds"] for r in lab)
    m = sum(r["matched"] for r in lab)
    out = {"sessions": len(rows), "labeled": len(lab), "truths": t, "preds": p, "matched": m,
           "recall": round(m / t, 3) if t else None, "precision": round(m / p, 3) if p else None}
    for k in KS:
        hits = sum(round(r[f"recall@{k}"] * r["truths"]) for r in lab if r.get(f"recall@{k}") is not None)
        out[f"recall@{k}"] = round(hits / t, 3) if t else None
    src: dict[str, dict] = {}
    for r in rows:
        for k, x in r["by_source"].items():
            y = src.setdefault(k, {"n": 0, "approved": 0, "rejected": 0, "negative": 0, "pending": 0})
            for f in y:
                y[f] += x[f]
    out["by_source"] = src
    return out


def pick(cfg: dict, srcs: list[str]) -> list[list[tuple[Recording, float]]]:
    """要评的场次：给了录播（FLV 路径或工作目录名）就是那几场，不给 = 有候选的全部场次。"""
    gs = stream.groups(cfg)
    if not srcs:
        return gs
    out = []
    for s in srcs:
        name = Path(s).stem if s.lower().endswith(".flv") else Path(s).name
        g = next((g for g in gs if any(r.id == name or r.src.stem == name for r, _ in g)), None)
        if not g:
            raise SystemExit(f"找不到这场（要有候选）：{s}")
        if g not in out:
            out.append(g)
    return out


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def report(rows: list[dict], holdout: set[str] | None = None) -> str:
    """给人看的结果。"""
    lines = []
    src_name = {"llm": "AI 选片", "merged": "合并的", "sc": "回应SC", "dmread": "读弹幕", "topic": "唱歌兜底", "collection": "合集"}
    for r in rows:
        head = f"{r['name']}｜{r['title']}｜{r['date']}（{r['hours']:.1f} 小时）{'' if r['labeled'] else '：没标完，只看审过的'}"
        lines.append(head)
        if r["labeled"]:
            lines.append(f"  好片段 {r['truths']} 条，AI 候选 {r['preds']} 条（连落选 {r['preds_all']} 条），配上 {r['matched']} 对")
            lines.append(f"  召回 {_pct(r['recall'])}（连落选的 {_pct(r['recall_all'])}；每小时前 3 / 5 / 8 条："
                         f"{' / '.join(_pct(r.get(f'recall@{k}')) for k in KS)}），精确 {_pct(r['precision'])}")
            if r["matched"]:
                lines.append(f"  边界：开头差 {r['start_err']} 秒、结尾差 {r['end_err']} 秒（中位数；平均 {r['start_mean']} / {r['end_mean']}）")
            for x in r["missed"]:
                lines.append(f"  漏了 {media.fmt_ts(x['at'])}–{media.fmt_ts(x['end'])}  {x['title']}{'（人工新建）' if x['manual'] else ''}")
        for k, x in r["by_source"].items():
            done = x["approved"] + x["rejected"]
            rate = f"（{x['approved'] / done:.0%}）" if done else ""
            lines.append(f"  {src_name.get(k, k)}：{x['n']} 条，审过 {done} 条，通过 {x['approved']}{rate}"
                         f"，算挑错的 {x['negative']}，没审 {x['pending']}")
        if r["reasons"]:
            lines.append("  驳回原因：" + "　".join(f"{feedback.REASONS.get(k, '没写原因')} {n}" for k, n in r["reasons"].items()))
    groups = [("全部", rows)]
    if holdout:
        groups = [("调的（不含留出的）", [r for r in rows if r["id"] not in holdout]),
                  ("留出的", [r for r in rows if r["id"] in holdout])]
    for name, rs in groups:
        if not rs:
            continue
        s = _sum(rs)
        lines.append(f"\n{name}：{s['sessions']} 场，标完的 {s['labeled']} 场")
        if s["labeled"]:
            lines.append(f"  好片段 {s['truths']} 条，召回 {_pct(s['recall'])}（每小时前 3 / 5 / 8 条："
                         f"{' / '.join(_pct(s.get(f'recall@{k}')) for k in KS)}），精确 {_pct(s['precision'])}")
        else:
            lines.append("  还没有标完的场次：审核页面顶栏「这场标完了？」（候选都审过、漏掉的好片段也用「＋ 新建片段」补上）")
    return "\n".join(lines)


def cli(cfg: dict, a) -> None:
    gs = pick(cfg, a.srcs)
    pred = None
    if a.pred:
        if len(gs) != 1:
            raise SystemExit("--pred 要和一场录播一起用")
        pred = load_json(Path(a.pred))["candidates"]
    rows = [session(g, a.iou, pred) for g in gs]
    holdout = {x.strip() for x in (a.holdout or "").split(",") if x.strip()}
    if a.json:
        print(json.dumps({"sessions": rows, "total": _sum(rows)}, ensure_ascii=False, indent=1))
    else:
        print(report(rows, holdout or None))
