#!/usr/bin/env python3
"""参照表的候选配置成绩表（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

读 tools/reference.py merge --fresh 写的参照表（每根的 candidates 摘要 + 顶层 candidateConfigs 与 split），
按全部 / 调试集 / 保留集分别列出每个候选配置的胜 / 负 / 出错、v2 合计、相对参照的遗憾（只计正部分）
与有遗憾根数、节点合计、求解耗时；再列参照里各来源占的根数、有区分度的根（参照比基准配置好的根）、
C# 老师路线与 Rust 最好配置的逐根对比（有 csharp-teacher 候选时）。

用法：
  python3 -I tools/reference_report.py corpus/community/reference.json [--baseline prod-r0] [--json out.json]
"""

import argparse
import json
import sys


def v2(c):
    return c.get("adjustedFinalHpV2")


def table(ref, names, labels, cfgs):
    best = {r["name"]: r["best"] for r in ref["roots"]}
    cands = {r["name"]: r.get("candidates", {}) for r in ref["roots"]}
    rows = []
    for lb in labels:
        won = lost = miss = 0
        tot = reg = 0.0
        nreg = 0
        nodes = 0
        elapsed = 0
        for n in names:
            c = cands[n].get(lb)
            if c is None:
                miss += 1
                continue
            won += c["won"]
            lost += not c["won"]
            tot += v2(c)
            g = round(v2(best[n]) - v2(c), 2)
            if g > 0:
                reg += g
                nreg += 1
            nodes += c.get("nodesExpanded") or 0
        sm = (cfgs.get(lb) or {}).get("summary") or {}
        elapsed = sm.get("elapsedMsTotal")
        rows.append({"label": lb, "won": won, "lost": lost, "missing": miss, "v2Total": round(tot, 2),
                     "regret": round(reg, 2), "regretRoots": nreg, "nodesTotal": nodes,
                     "elapsedSecAllRoots": round(elapsed / 1000) if elapsed is not None else None})
    return rows


def print_rows(title, rows, ref_total):
    print(f"\n{title}（参照 v2 合计 {ref_total}）")
    print(f"{'配置':<18} {'胜':>3} {'负':>3} {'缺':>3} {'v2 合计':>9} {'遗憾':>8} {'根':>3} {'节点合计':>11} {'耗时 s':>7}")
    for r in rows:
        print(f"{r['label']:<18} {r['won']:>3} {r['lost']:>3} {r['missing']:>3} {r['v2Total']:>9} {r['regret']:>8} "
              f"{r['regretRoots']:>3} {r['nodesTotal']:>11} {str(r['elapsedSecAllRoots']):>7}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("reference")
    ap.add_argument("--baseline", default="prod-r0", help="判断「有区分度」用的基准配置")
    ap.add_argument("--json")
    a = ap.parse_args()
    with open(a.reference, encoding="utf-8") as f:
        ref = json.load(f)
    cfgs = ref.get("candidateConfigs", {})
    labels = list(cfgs)
    all_names = [r["name"] for r in ref["roots"]]
    split = ref.get("split") or {}
    best = {r["name"]: r["best"] for r in ref["roots"]}
    out = {"reference": a.reference, "tables": {}}
    for title, names in (("全部", all_names), ("调试集", split.get("debug", [])), ("保留集", split.get("holdout", []))):
        if not names:
            continue
        rows = table(ref, names, labels, cfgs)
        ref_total = round(sum(v2(best[n]) for n in names), 2)
        print_rows(f"{title} {len(names)} 根", rows, ref_total)
        out["tables"][title] = {"roots": len(names), "referenceV2Total": ref_total, "rows": rows}
    counts = {}
    for r in ref["roots"]:
        counts[r["best"].get("sourceLabel")] = counts.get(r["best"].get("sourceLabel"), 0) + 1
    print("\n参照来源（每根最好结果的来源；并列时取先并入的）:", counts)
    out["bestSourceCounts"] = counts
    disc = []
    for r in ref["roots"]:
        b = r.get("candidates", {}).get(a.baseline)
        if b is None:
            continue
        g = round(v2(r["best"]) - v2(b), 2)
        if g > 0 or (r["best"]["won"] and not b["won"]):
            disc.append((r["name"], g, r["best"].get("sourceLabel")))
    print(f"\n有区分度的根（参照严格好于 {a.baseline}）: {len(disc)} 根，差合计 {round(sum(g for _, g, _ in disc), 2)}")
    out["discriminating"] = [{"name": n, "gap": g, "bestSource": s} for n, g, s in disc]
    if "csharp-teacher" in cfgs:
        rust_labels = [lb for lb in labels if lb != "csharp-teacher"]
        better, worse, tie, only = [], [], 0, 0
        for r in ref["roots"]:
            cs = r.get("candidates", {}).get("csharp-teacher")
            rs = [r["candidates"][lb] for lb in rust_labels if lb in r.get("candidates", {})]
            if cs is None or not rs:
                only += cs is None
                continue
            rb = max(rs, key=lambda c: (c["won"], v2(c), c["finalHp"]))
            k_cs = (cs["won"], v2(cs), cs["finalHp"])
            k_rs = (rb["won"], v2(rb), rb["finalHp"])
            g = round(v2(cs) - v2(rb), 2)
            if k_cs > k_rs:
                better.append((r["name"], g, cs["won"], rb["won"]))
            elif k_cs < k_rs:
                worse.append((r["name"], g))
            else:
                tie += 1
        print(f"\nC# 老师路线 vs Rust 各配置最好（{len(better) + len(worse) + tie} 根可比）："
              f"C# 更好 {len(better)} 根（差合计 {round(sum(g for _, g, _, _ in better), 2)}），"
              f"Rust 更好 {len(worse)} 根（差合计 {round(-sum(g for _, g in worse), 2)}），相同 {tie} 根")
        for n, g, cw, rw in sorted(better, key=lambda x: -x[1]):
            print(f"  C# 更好 {g:>7}  {n}" + ("（C# 胜、Rust 负）" if cw and not rw else ""))
        out["csharpVsRust"] = {"csharpBetter": [{"name": n, "gap": g} for n, g, _, _ in better],
                               "rustBetter": [{"name": n, "gap": -g} for n, g in worse], "tie": tie}
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
            f.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
