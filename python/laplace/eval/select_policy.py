"""策略头选型：一组导出前缀在开发集 `LDV-DEFECT-001..100` 上各跑 tau=0 单跑，出对比表（与 GreedyElite 同种子配对）。

    python -m laplace.eval.select_policy --out ../target/policy-select/<名字> --catalog <catalog-v2.json> \
        --model p010=<导出前缀> --model p025=<导出前缀> [--n 100] [--procs 3] [--tau 0] [--no-greedy]
    python -m laplace.eval.select_policy --out <同一目录> --report-only      # 只重出表

每个模型（与 GreedyElite 基线）各跑一个 runner 批（经 runner 自带的存档保护），输出在 OUT/<名字>/；表写 OUT/select.md 与 select.json。
指标：通关、到第 17 / 33 / 48 层（含通关）、离店时平均金币、每次进店购买次数、与 GreedyElite 同种子配对（都过 / 只有模型过 / 只有基线过）。
开发集不是留出集（LHO-），不需要 --allow-holdout；runner 会照常拒绝 LHO- 种子。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from collections import defaultdict

DEV_SEEDS = [f"LDV-DEFECT-{i:03d}" for i in range(1, 101)]


def run_one_policy(out, name, policy, seeds, procs, catalog):
    from ..host_client.runner import check_runs_holdout, run_batch

    runs = [("DEFECT", s, policy) for s in seeds]
    check_runs_holdout(runs)
    return run_batch(os.path.join(out, name), runs, procs, catalog=catalog)


def summarize_dir(d) -> dict:
    """一个 runner 输出目录 → {seed: {won, floor}} 与商店统计。"""
    per = {}
    for p in glob.glob(os.path.join(d, "runs-*.jsonl")):
        for line in open(p):
            r = json.loads(line)
            per[r["seed"]] = {"won": bool(r.get("won")), "floor": int(r.get("floor") or 0), "error": r.get("error")}
    leave_gold, visits, buys = [], 0, 0
    for p in glob.glob(os.path.join(d, "logs", "*.macro.jsonl")):
        for line in open(p):
            if '"kind":"step"' not in line[:40]:
                continue
            r = json.loads(line)
            if r.get("screen") not in ("shop", "fake_merchant"):
                continue
            a = r.get("action") or ""
            if a.startswith(("shop:buy", "fake_merchant:buy")):
                buys += 1
            elif a.startswith(("shop:leave", "fake_merchant:leave")):
                visits += 1
                leave_gold.append(((r.get("observation") or {}).get("player") or {}).get("gold") or 0)
    return {"per": per, "leave_gold": sum(leave_gold) / len(leave_gold) if leave_gold else None, "shop_visits": visits,
            "buys_per_visit": buys / visits if visits else None}


def table(out, names) -> tuple[list[dict], str]:
    res = {n: summarize_dir(os.path.join(out, n)) for n in names if os.path.isdir(os.path.join(out, n))}
    base = res.get("GreedyElite")
    rows = []
    for n, r in res.items():
        per = r["per"]
        k = len(per)
        row = {"name": n, "runs": k, "won": sum(v["won"] for v in per.values()),
               "f17": sum(v["won"] or v["floor"] >= 17 for v in per.values()),
               "f33": sum(v["won"] or v["floor"] >= 33 for v in per.values()),
               "f48": sum(v["won"] or v["floor"] >= 48 for v in per.values()),
               "errors": sum(1 for v in per.values() if v["error"]), "leave_gold": r["leave_gold"],
               "buys_per_visit": r["buys_per_visit"]}
        if base is not None and n != "GreedyElite":
            common = sorted(set(per) & set(base["per"]))
            row["paired"] = {"seeds": len(common),
                             "both": sum(per[s]["won"] and base["per"][s]["won"] for s in common),
                             "only_model": sum(per[s]["won"] and not base["per"][s]["won"] for s in common),
                             "only_greedy": sum(base["per"][s]["won"] and not per[s]["won"] for s in common)}
        rows.append(row)
    f = lambda x: "—" if x is None else (f"{x:.1f}" if isinstance(x, float) else str(x))
    md = ["| 策略 | 局数 | 通关 | 到 17 / 33 / 48 层 | 离店金币 | 每店购买 | 与 GreedyElite 配对（都过 / 只模型 / 只基线） | 出错 |",
          "|---|---:|---:|---|---:|---:|---|---:|"]
    for r in rows:
        pr = r.get("paired")
        ps = f"{pr['both']} / {pr['only_model']} / {pr['only_greedy']}（{pr['seeds']} 颗）" if pr else "—"
        md.append(f"| {r['name']} | {r['runs']} | {r['won']} | {r['f17']} / {r['f33']} / {r['f48']} | {f(r['leave_gold'])} | "
                  f"{f(r['buys_per_visit'])} | {ps} | {r['errors']} |")
    return rows, "\n".join(md)


def main(argv=None):
    ap = argparse.ArgumentParser(description="策略头开发集选型")
    ap.add_argument("--out", required=True)
    ap.add_argument("--catalog", default=None)
    ap.add_argument("--model", action="append", default=[], help="名字=导出前缀（可多次）")
    ap.add_argument("--n", type=int, default=100, help="用开发集前 n 颗种子")
    ap.add_argument("--seeds", default=None, help="逗号分隔，覆盖开发集")
    ap.add_argument("--procs", type=int, default=3)
    ap.add_argument("--tau", default="0")
    ap.add_argument("--no-greedy", action="store_true")
    ap.add_argument("--report-only", action="store_true")
    a = ap.parse_args(argv)
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    seeds = a.seeds.split(",") if a.seeds else DEV_SEEDS[:a.n]
    models = [tuple(x.split("=", 1)) for x in a.model]
    names = [n for n, _ in models] + ([] if a.no_greedy else ["GreedyElite"])
    if not a.report_only:
        jobs = [(n, f"Neural:{os.path.abspath(p)}@tau={a.tau}#s=0") for n, p in models]
        if not a.no_greedy:
            jobs.append(("GreedyElite", "GreedyElite"))
        guard = {}
        for n, pol in jobs:
            s = run_one_policy(out, n, pol, seeds, a.procs, a.catalog)
            guard[n] = s.get("guard_ok")
            print(json.dumps({"name": n, **{k: s.get(k) for k in ("runs", "wall_s", "guard_ok")}}, ensure_ascii=False), flush=True)
    rows, md = table(out, names)
    with open(os.path.join(out, "select.json"), "w") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    with open(os.path.join(out, "select.md"), "w") as f:
        f.write(md + "\n")
    print(md)


if __name__ == "__main__":
    main()
