"""建数据集（读日志 → 过滤 → 切分 / 去重 / 每簇上限 / 降权）并打印统计，不训练。在 python/ 目录下：

    python3 -m laplace.data.dataset_stats --logs DIR_OR_FILE [...] [--holdout-seeds FILE] [--json OUT.json]

DIR 可以是贪心启发式的日志目录、采数据驱动器的结果根目录、束搜索的 --out 目录（直接调用 laplace.search.cli run
的那种：<out>/<模式>/<角色>/<种子>/），可以混着给。与训练入口（train_combat_oracle.build_data）走同一套函数。
"""
import argparse
import json
import sys
from collections import Counter, defaultdict

from .combat_dataset import load_records, prepare
from .splits import SPLIT_NAMES, assert_no_leak, source_table, split_and_weight


def build(logs, holdout=None, macro_join=True):
    stats = Counter()
    recs = load_records(logs, macro_join=macro_join, stats=stats)
    samples = prepare(recs, stats)
    splits = split_and_weight(samples, holdout or set(), stats=stats)
    leak = assert_no_leak(splits)
    return splits, stats, leak


def report(splits, stats):
    allk = [s for k in SPLIT_NAMES for s in splits[k]]
    beam = [s for s in allk if s.get("source") != "greedy"]
    per_seed = defaultdict(lambda: {"kept": 0, "w": 0.0})
    for s in beam:
        k = f"{s['game_mode']}/{s['character']}/{s['seed']}"
        per_seed[k]["kept"] += 1
        per_seed[k]["w"] += s["w"]
        per_seed[k]["split"] = s["split"]
    w_by_src = Counter()
    for s in allk:
        w_by_src[s.get("source") or "greedy"] += s["w"]
    return {
        "totals": {k: stats.get(k, 0) for k in ("files", "files_dup_dropped", "records", "kept_after_filter", "dedup_exact",
                                                 "cap_dropped", "clusters", "n_train", "n_val", "n_test")},
        "drops": {k: v for k, v in sorted(stats.items()) if k.startswith("drop:")},
        "beam": {k: v for k, v in sorted(stats.items()) if k.startswith("beam:")},
        "by_source": source_table(stats),
        "weight_sum_by_source": {k: round(v, 3) for k, v in sorted(w_by_src.items())},
        "beam_seeds": {k: {"kept": v["kept"], "w_sum": round(v["w"], 3), "split": v["split"]} for k, v in sorted(per_seed.items())},
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--logs", nargs="+", required=True)
    ap.add_argument("--holdout-seeds", default=None)
    ap.add_argument("--no-macro-join", action="store_true")
    ap.add_argument("--json", default=None, help="把统计写成 JSON")
    a = ap.parse_args(argv)
    holdout = set()
    if a.holdout_seeds:
        with open(a.holdout_seeds) as f:
            holdout = {l.strip() for l in f if l.strip() and not l.startswith("#")}
    splits, stats, leak = build(a.logs, holdout, not a.no_macro_join)
    rep = report(splits, stats)
    rep["seed_overlap"] = leak
    for sec in ("totals", "drops", "beam", "weight_sum_by_source"):
        print(sec, json.dumps(rep[sec], ensure_ascii=False))
    cols = ["source", "records", "kept_after_filter", "dedup_exact", "cap_dropped", "kept", "n_train", "n_val", "n_test"]
    print("| " + " | ".join(cols) + " |")
    print("|" + "---|" * len(cols))
    for r in rep["by_source"]:
        print("| " + " | ".join(str(r[c]) for c in cols) + " |")
    for k, v in rep["beam_seeds"].items():
        print("beam_seed", k, json.dumps(v, ensure_ascii=False))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
