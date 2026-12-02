"""双策略融合导出（设计出处：设计方对判别实验的回答第 1 节「双策略合并与权重公式」）。纯离线，只读两个已有批次的原始记录。

在 python/ 目录下运行：

python3 -m laplace.search.rollout_fuse ../target/rollouts/v0-a ../target/rollouts/v1-greedyelite \\
    --out ../target/rollouts/fuse-balanced-greedyelite [--score v1.1]

两个批次必须是同一批决策点、同样的选项集合（第二批用 run --points-from 第一批跑出）。只融合两边都 ok 的点。

每个点：共同选项（两边都有分）上各自的终点分 R1、R2（缺省 v1.1 打分），合并分 R̄ = (R1 + R2) / 2。
成对样本（每对选项，方向按 R̄ 高者在前；Δ1、Δ2、Δ̄ 为两策略各自与合并后的分差）：
  1. 冲突剔除：Δ1·Δ2 < 0 且 min(|Δ1|, |Δ2|) ≥ 6 → 剔除（记数，不导出）；
  2. 分化阈值：|Δ̄| ≥ 6 才保留；
  3. 一致性系数 c：两边同号且都 ≥ 6 → 1.0；一边 ≥ 6、另一边 < 6 且同号或为 0 → 0.35；
     其余（一边 ≥ 6、另一边 < 6 但反号）→ 0（导出、权重为 0，另记数）。见文档里的读法说明；
  4. w = c · min(1, |Δ̄|/25) · (0.6 + 0.4·I[两策略都是同方向的稳健翻转 或 |Δ̄| ≥ 20])。
列表：软目标 q = softmax(R̄/12)；W_s = min(1, (max R̄ − median R̄)/25) · (0.35 + 0.65·max(0, ρ))，
  ρ = 两策略在该点各选项上 R1、R2 的皮尔逊相关；任一方方差为 0 → ρ = 0；只有 2 个选项 → 两边分差同号 1、反号 −1（任一边为 0 → 0）。
"""
import argparse
import collections
import itertools
import json
import math
import os
import statistics
import sys

from . import rollout as R

MARGIN = 6.0
C_BOTH = 1.0
C_ONE = 0.35
LIST_GATE_BASE = 0.35
LIST_GATE_RHO = 0.65


def _sign(x):
    return (x > 0) - (x < 0)


def pearson(x, y):
    """皮尔逊相关；任一方方差为 0 → 0；只有 2 个元素 → 分差同号 1、反号 −1、任一为 0 → 0。"""
    if len(x) < 2:
        return 0.0
    if len(x) == 2:
        return float(_sign(x[0] - x[1]) * _sign(y[0] - y[1]))
    mx, my = statistics.mean(x), statistics.mean(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    if sxx <= 0 or syy <= 0:
        return 0.0
    return sxy / math.sqrt(sxx * syy)


def consistency(d1, d2, margin=MARGIN):
    """c_ab 与类别：'both'（1.0）/ 'one'（0.35）/ 'weak_opposite'（0）/ 'conflict'（剔除）/ 'none'（两边都 < 阈值）。"""
    a1, a2 = abs(d1), abs(d2)
    if d1 * d2 < 0 and min(a1, a2) >= margin:
        return None, "conflict"
    if d1 * d2 > 0 and min(a1, a2) >= margin:
        return C_BOTH, "both"
    if max(a1, a2) >= margin:
        weak = d2 if a1 >= margin else d1
        strong = d1 if a1 >= margin else d2
        if weak == 0 or _sign(weak) == _sign(strong):
            return C_ONE, "one"
        return 0.0, "weak_opposite"
    return 0.0, "none"


def _robust(res_hi, res_lo):
    return (res_hi.get("status") in R.ALIVE and res_lo.get("status") == "dead"
            and R._hp_frac(res_hi) >= R.ROBUST_HP_FRAC)


def option_table(rec, score, catalog):
    """{选项键: (分, 结果)}（中止 / 失败的不在内）；同一点内 equivalent_to 指向的副本去掉（只留代表）。"""
    out = {}
    for o in rec.get("options") or []:
        s = R.score_option(o.get("result") or {}, rec, score, None, catalog)
        if s is not None:
            out[o["key"]] = (s, o["result"], o.get("equivalent_to"), o.get("beam_choice"))
    return out


def fuse_point(r1, r2, score, cat1, cat2, margin=MARGIN):
    t1, t2 = option_table(r1, score, cat1), option_table(r2, score, cat2)
    keys = [k for k in (o["key"] for o in r1.get("options") or []) if k in t1 and k in t2]
    # 两边都等价于另一个已保留选项的副本才去掉（只在一边等价的保留：另一边它是不同的结局）
    keep = []
    for k in keys:
        e1, e2 = t1[k][2], t2[k][2]
        if e1 and e2 and e1 == e2 and e1 in keep:
            continue
        keep.append(k)
    keys = keep
    rec = {"run": r1["run"], "point_id": r1["point_id"], "kind": r1["kind"], "act": r1["act"], "floor": r1["floor"],
           "policies": [r1["policy"], r2["policy"]], "keys": keys, "beam_choice": r1.get("beam_choice")}
    pairs = []
    cnt = collections.Counter()
    if len(keys) < 2:
        rec.update(skip="fewer_than_2_common_options")
        return rec, pairs, cnt
    R1 = [t1[k][0] for k in keys]
    R2 = [t2[k][0] for k in keys]
    Rb = [round(0.5 * (a + b), 4) for a, b in zip(R1, R2)]
    rho = pearson(R1, R2)
    base = min(1.0, max(0.0, (max(Rb) - statistics.median(Rb)) / R.V1_WEIGHT_SCALE))
    ws = base * (LIST_GATE_BASE + LIST_GATE_RHO * max(0.0, rho))
    rec.update(R1=R1, R2=R2, R_mean=Rb, soft=R.soft_target(Rb), temperature=R.V1_TEMPERATURE, rho=round(rho, 4),
               list_weight_base=round(base, 4), list_weight=round(ws, 4))
    for i, j in itertools.combinations(range(len(keys)), 2):
        hi, lo = (i, j) if (Rb[i], -i) >= (Rb[j], -j) else (j, i)
        d1, d2, db = R1[hi] - R1[lo], R2[hi] - R2[lo], Rb[hi] - Rb[lo]
        c, cls = consistency(d1, d2, margin)
        if cls == "conflict":
            cnt["conflict_dropped"] += 1
            continue
        if abs(db) < margin:
            cnt["below_margin"] += 1
            continue
        kh, kl = keys[hi], keys[lo]
        robust = _robust(t1[kh][1], t1[kl][1]) and _robust(t2[kh][1], t2[kl][1])
        w = c * min(1.0, abs(db) / R.V1_WEIGHT_SCALE) * (0.6 + 0.4 * (robust or abs(db) >= R.V1_ROBUST_DELTA))
        cnt["kept_" + cls] += 1
        pairs.append({"run": rec["run"], "point_id": rec["point_id"], "kind": rec["kind"], "act": rec["act"], "floor": rec["floor"],
                      "better": kh, "worse": kl, "delta_mean": round(db, 4), "delta_1": round(d1, 4), "delta_2": round(d2, 4),
                      "c": c, "consistency": cls, "robust_flip_both": robust, "weight": round(w, 4),
                      "status_1": [t1[kh][1]["status"], t1[kl][1]["status"]], "status_2": [t2[kh][1]["status"], t2[kl][1]["status"]],
                      "better_is_beam": kh == rec["beam_choice"], "worse_is_beam": kl == rec["beam_choice"]})
    return rec, pairs, cnt


def _ok_points(dir_):
    out = {}
    for (run, _pol, pid), r in R.read_raw(os.path.join(dir_, "decisions.raw.jsonl")).items():
        if r["status"] == "ok":
            out[(run, pid)] = r
    return out


def _cat(dir_):
    from .scoring import Cat
    c = R._load_catalog(dir_)
    return Cat(c) if c else None


def _dist(v):
    if not v:
        return {"n": 0}
    return {"n": len(v), "min": min(v), "median": round(statistics.median(v), 4), "mean": round(statistics.mean(v), 4), "max": max(v)}


def fuse(dir1, dir2, out, score="v1.1", margin=MARGIN):
    p1, p2 = _ok_points(dir1), _ok_points(dir2)
    c1, c2 = _cat(dir1), _cat(dir2)
    recs, pairs = [], []
    cnt = collections.Counter()
    for key in sorted(set(p1) & set(p2), key=lambda k: (k[0], p1[k]["order"])):
        rec, pp, c = fuse_point(p1[key], p2[key], score, c1, c2, margin)
        recs.append(rec)
        pairs += pp
        cnt.update(c)
    os.makedirs(out, exist_ok=True)
    for name, data in (("decisions.jsonl", recs), ("pairs.jsonl", pairs)):
        with open(os.path.join(out, name), "w") as f:
            for x in data:
                f.write(json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    lw = [r["list_weight"] for r in recs if "list_weight" in r]
    summ = {"inputs": [os.path.basename(os.path.normpath(dir1)), os.path.basename(os.path.normpath(dir2))], "score": score,
            "margin": margin, "points_1": len(p1), "points_2": len(p2), "points_fused": len(lw),
            "points_skipped": sum(1 for r in recs if r.get("skip")),
            "list_weight_nonzero": sum(1 for x in lw if x > 0), "list_weight_zero": sum(1 for x in lw if x == 0),
            "list_weight": _dist(lw), "rho": _dist([r["rho"] for r in recs if "rho" in r]),
            "rho_le_0": sum(1 for r in recs if "rho" in r and r["rho"] <= 0),
            "pairs_exported": len(pairs), "pair_counts": dict(sorted(cnt.items())),
            "pairs_weight_positive": sum(1 for p in pairs if p["weight"] > 0),
            "pair_weight_by_consistency": {k: _dist([p["weight"] for p in pairs if p["consistency"] == k])
                                           for k in ("both", "one", "weak_opposite")},
            "pair_weight_positive": _dist([p["weight"] for p in pairs if p["weight"] > 0]),
            "points_with_positive_pair": len({(p["run"], p["point_id"]) for p in pairs if p["weight"] > 0}),
            "robust_flip_both": sum(1 for p in pairs if p["robust_flip_both"])}
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1, sort_keys=True)
    return summ


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m laplace.search.rollout_fuse")
    ap.add_argument("dir1")
    ap.add_argument("dir2")
    ap.add_argument("--out", required=True)
    ap.add_argument("--score", choices=R.SCORE_VERSIONS[1:], default="v1.1")
    ap.add_argument("--margin", type=float, default=MARGIN)
    a = ap.parse_args(argv)
    print(json.dumps(fuse(a.dir1, a.dir2, a.out, a.score, a.margin), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
