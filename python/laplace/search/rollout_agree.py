"""判别实验：同一批决策点、同样的选项集合，在不同续跑策略下的标签是否一致（设计出处 docs/plan/route-followup-3.md 第 2 节）。

在 python/ 目录下运行：

python3 -m laplace.search.rollout_agree ../target/rollouts/v0-a ../target/rollouts/v1-greedyelite [更多目录...] \\
    [--out ../target/rollouts/agree.json]

对每对目录（每个目录一种续跑策略），只看「两边都是 ok 的决策点」、两边都有分（非中止 / 失败）的共同选项：
- Top-1 一致：两边的最优选项集合（并列最高的都算）有交集；另报「两边都唯一最优且相同」的严格计数。
- 成对方向一致：共同选项两两成对，分差 dA、dB；
  · 并集口径：max(|dA|, |dB|) ≥ 阈值的对里，dA、dB 同号（都非零）的比例——一边分化、另一边持平或反向都算不一致；
  · 双边口径：|dA| ≥ 阈值且 |dB| ≥ 阈值的对里同号的比例。
  并集口径另报反向（异号）与一边持平的对数，以及不计持平的一致率。
  阈值：v0 打分 75；v1 打分 6 与 12。
- 束搜索原选是最优：各策略下束搜索实际选的选项在共同选项里是不是（并列）最高。
等价选项照抄结果（两两分差为 0），不另去重。全部是纯函数，只读 decisions.raw.jsonl 与 catalog.json。
"""
import argparse
import itertools
import json
import os
import sys

from . import rollout as R

THRESHOLDS = {"v0": (75.0,), "v1": (6.0, 12.0), "v1.1": (6.0, 12.0)}


def load(dir_):
    from .scoring import Cat
    raw = R.read_raw(os.path.join(dir_, "decisions.raw.jsonl"))
    cat = R._load_catalog(dir_)
    cat = Cat(cat) if cat else None
    pts = {}
    pol = None
    for (run, policy, pid), r in raw.items():
        if r["status"] != "ok":
            continue
        pol = policy
        pts[(run, pid)] = r
    return {"dir": dir_, "name": os.path.basename(os.path.normpath(dir_)), "policy": pol, "points": pts, "catalog": cat}


def option_scores(rec, score, catalog):
    """{选项键: 分}（中止 / 失败的选项不在内）与束搜索原选键。"""
    out = {}
    beam = None
    for o in rec.get("options") or []:
        s = R.score_option(o.get("result") or {}, rec, score, None, catalog)
        if o.get("beam_choice"):
            beam = o["key"]
        if s is not None:
            out[o["key"]] = s
    return out, beam


def _top(sc, keys):
    m = max(sc[k] for k in keys)
    return {k for k in keys if sc[k] == m}


def _sign(x):
    return (x > 0) - (x < 0)


def compare_pair(A, B, score):
    common = sorted(set(A["points"]) & set(B["points"]))
    res = {"a": A["name"], "b": B["name"], "policy_a": A["policy"], "policy_b": B["policy"], "score": score,
           "points_a": len(A["points"]), "points_b": len(B["points"]), "points_common": len(common)}
    top_n = top_agree = top_strict_n = top_strict_agree = 0
    beam_best = {"a": 0, "b": 0, "both": 0, "n": 0, "a_nontrivial": 0, "a_nontrivial_n": 0, "b_nontrivial": 0, "b_nontrivial_n": 0}
    thr = {t: {"union_n": 0, "union_agree": 0, "union_reverse": 0, "union_tie": 0, "both_n": 0, "both_agree": 0, "points_with_pair": 0} for t in THRESHOLDS[score]}
    per_point = []
    for key in common:
        ra, rb = A["points"][key], B["points"][key]
        sa, beam_a = option_scores(ra, score, A["catalog"])
        sb, beam_b = option_scores(rb, score, B["catalog"])
        keys = sorted(set(sa) & set(sb))
        if len(keys) < 2:
            continue
        ta, tb = _top(sa, keys), _top(sb, keys)
        top_n += 1
        top_agree += bool(ta & tb)
        if len(ta) == 1 and len(tb) == 1:
            top_strict_n += 1
            top_strict_agree += ta == tb
        beam = beam_a or beam_b
        if beam in keys:
            beam_best["n"] += 1
            beam_best["a"] += beam in ta
            beam_best["b"] += beam in tb
            beam_best["both"] += beam in ta and beam in tb
            # 非平凡：这一边的最优集合不是全部选项（排除全平 / 全死）
            for side, tt in (("a", ta), ("b", tb)):
                if len(tt) < len(keys):
                    beam_best[side + "_nontrivial_n"] += 1
                    beam_best[side + "_nontrivial"] += beam in tt
        pp = {"run": key[0], "point_id": key[1], "kind": ra["kind"], "act": ra["act"], "options": len(keys),
              "top_a": sorted(ta), "top_b": sorted(tb), "scores_a": [sa[k] for k in keys], "scores_b": [sb[k] for k in keys],
              "keys": keys}
        for t, c in thr.items():
            had = False
            for i, j in itertools.combinations(keys, 2):
                da, db = sa[i] - sa[j], sb[i] - sb[j]
                same = _sign(da) == _sign(db) and _sign(da) != 0
                if max(abs(da), abs(db)) >= t:
                    c["union_n"] += 1
                    c["union_agree"] += same
                    c["union_reverse"] += _sign(da) * _sign(db) < 0
                    c["union_tie"] += _sign(da) * _sign(db) == 0
                    had = True
                if abs(da) >= t and abs(db) >= t:
                    c["both_n"] += 1
                    c["both_agree"] += same
            c["points_with_pair"] += had
        per_point.append(pp)
    for c in thr.values():
        c["union_rate"] = R._rate(c["union_agree"], c["union_n"])
        c["both_rate"] = R._rate(c["both_agree"], c["both_n"])
        # 并集口径里不计「一边持平」的对：一致 / (一致 + 反向)
        c["union_rate_excl_tie"] = R._rate(c["union_agree"], c["union_agree"] + c["union_reverse"])
    res.update({"points_compared": top_n, "top1_agree": top_agree, "top1_rate": R._rate(top_agree, top_n),
                "top1_strict_n": top_strict_n, "top1_strict_agree": top_strict_agree,
                "top1_strict_rate": R._rate(top_strict_agree, top_strict_n),
                "beam_choice_best": beam_best, "direction": {str(t): c for t, c in thr.items()}, "per_point": per_point})
    return res


def verdict(rate):
    """设计方判定线：≥ 75% 稳健；< 60% 噪声太大；之间照实报告。"""
    if rate is None:
        return "无样本"
    if rate >= 0.75:
        return "稳健(≥75%)"
    if rate < 0.60:
        return "噪声太大(<60%)"
    return "居中(60%~75%)"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m laplace.search.rollout_agree")
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", default=None)
    ap.add_argument("--v1-values", choices=("absolute", "delta"), default="absolute", help="v1 的药水 / 遗物 / 金币项口径")
    a = ap.parse_args(argv)
    R.V1_VALUES = a.v1_values
    runs = [load(d) for d in a.dirs]
    out = []
    for A, B in itertools.combinations(runs, 2):
        for score in ("v0", "v1", "v1.1"):
            r = compare_pair(A, B, score)
            out.append(r)
            brief = {k: v for k, v in r.items() if k != "per_point"}
            for t, c in brief["direction"].items():
                c["verdict_union"] = verdict(c["union_rate"])
                c["verdict_both"] = verdict(c["both_rate"])
            print(json.dumps(brief, ensure_ascii=False))
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, ensure_ascii=False, indent=1, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
