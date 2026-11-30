#!/usr/bin/env python3
"""策略实验台批量驱动：按 experiments.json 逐个配置跑 policy-lab，再用 tools/reference.py regret 算遗憾，汇总成表。

在工程根目录运行：
  python3 -I tools/policy-lab/suite.py run [--only 名字或组,...] [--force]
  python3 -I tools/policy-lab/suite.py table [--only ...] [--md]

结果放 target/policy-lab/runs/：<名字>.json（policy-lab 结果，sts2 bench 格式）、<名字>.regret.json（逐根遗憾）、
<名字>.log（policy-lab 输出）。汇总写 target/policy-lab/summary.json。
"""

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
LAB = os.path.join(ROOT, "target/policy-lab/build/release/policy-lab")
STS2 = os.path.join(ROOT, "target/queen-rel/release/sts2")
SCEN = os.path.join(ROOT, "corpus/community/scenarios")
RUNS = os.path.join(ROOT, "target/policy-lab/runs")
REFWORK = os.path.join(ROOT, "target/policy-lab/refwork")
REFERENCE = os.path.join(ROOT, "corpus/community/reference.json")
NODES = 2_000_000
DOP = 4
TIMEOUT_S = 300
# 「束宽越大越差」的代表根（REFERENCE 文档第 3 节）
WATCH = [
    "q001-q05-ironclad-test-subject-boss",
    "q015-o066-regent-phrog-parasite-elite",
    "q014-o061-regent-aeonglass-boss",
    "q013-o058-ironclad-queen-boss",
    "q006-o022",
]


def load_experiments():
    with open(os.path.join(HERE, "experiments.json"), encoding="utf-8") as f:
        return json.load(f)["experiments"]


def selected(exps, only):
    if not only:
        return exps
    keys = only.split(",")
    return [e for e in exps if e["name"] in keys or e.get("group") in keys
            or any(k.endswith("*") and e["name"].startswith(k[:-1]) for k in keys)]


def run_one(e, force):
    out = os.path.join(RUNS, e["name"] + ".json")
    reg = os.path.join(RUNS, e["name"] + ".regret.json")
    if os.path.exists(reg) and not force:
        print(f"[跳过] {e['name']}（已有结果）")
        return
    cmd = [LAB, SCEN, "--policy", os.path.join(HERE, "policies", e["policy"] + ".json"),
           "--beam", str(e["beam"]), "--nodes", str(e.get("nodes", NODES)), "--dop", str(e.get("dop", DOP)),
           "-o", out]
    t0 = time.time()
    with open(os.path.join(RUNS, e["name"] + ".log"), "w", encoding="utf-8") as log:
        try:
            p = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, timeout=TIMEOUT_S, cwd=ROOT)
        except subprocess.TimeoutExpired:
            print(f"[超时] {e['name']} 超过 {TIMEOUT_S} s，已中止")
            with open(os.path.join(RUNS, e["name"] + ".timeout"), "w") as f:
                f.write(f"{TIMEOUT_S}\n")
            return
    wall = time.time() - t0
    if p.returncode != 0:
        print(f"[失败] {e['name']} 退出码 {p.returncode}，见 .log")
        return
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools/reference.py"), "regret", out,
                        "--sts2", STS2, "--scenarios", SCEN, "--work-dir", REFWORK, "--json", reg],
                       capture_output=True, text=True, cwd=ROOT)
    if r.returncode != 0:
        print(f"[regret 失败] {e['name']}: {r.stderr[-400:]}")
        return
    total = json.load(open(reg))["regretTotal"]
    print(f"[完成] {e['name']}  遗憾 {total}  墙钟 {wall:.1f} s")


def summarize(e):
    reg = os.path.join(RUNS, e["name"] + ".regret.json")
    res = os.path.join(RUNS, e["name"] + ".json")
    if not os.path.exists(reg):
        return None
    rg = json.load(open(reg))
    bench = json.load(open(res))
    rows = sorted(rg["roots"], key=lambda r: r["name"])
    names = [r["name"] for r in rows]
    half = {"even": sum(r["regret"] for i, r in enumerate(rows) if i % 2 == 0),
            "odd": sum(r["regret"] for i, r in enumerate(rows) if i % 2 == 1)}
    terms = {}
    for r in bench["roots"]:
        terms[r.get("termination", "Error")] = terms.get(r.get("termination", "Error"), 0) + 1
    watch = {}
    for w in WATCH:
        for r in rows:
            if r["name"].startswith(w):
                watch[w] = r["regret"]
    return {
        "name": e["name"], "group": e.get("group"), "policy": e["policy"], "beam": e["beam"],
        "won": sum(r["won"] for r in rows), "lost": sum(not r["won"] for r in rows),
        "regret": rg["regretTotal"], "zero": sum(r["regret"] == 0 for r in rows),
        "nodes": bench["summary"]["nodesTotal"], "wallMs": bench.get("wallMs"),
        "beats": [r["name"] for r in rows if r["beatsReference"]],
        "half": half, "terminations": terms, "watch": watch,
        "perRoot": {r["name"]: r["regret"] for r in rows}, "names": names,
        "perRootAdj": {r["name"]: (r["won"], r["adjustedFinalHp"], r["finalHp"]) for r in rows},
        "perRootNodes": {r["name"]: r["nodesExpanded"] for r in rows},
    }


def cmd_run(a):
    os.makedirs(RUNS, exist_ok=True)
    for e in selected(load_experiments(), a.only):
        run_one(e, a.force)


def cmd_table(a):
    out = [s for s in (summarize(e) for e in selected(load_experiments(), a.only)) if s]
    with open(os.path.join(ROOT, "target/policy-lab/summary.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("| 配置 | 组 | 束宽 | 胜/负 | 遗憾 | 零遗憾 | 节点 | 墙钟 s | 偶/奇半遗憾 | 超参照 | 终止 |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for s in sorted(out, key=lambda s: (s["regret"], s["nodes"])) if a.sort else out:
        print(f"| {s['name']} | {s['group']} | {s['beam']} | {s['won']}/{s['lost']} | {s['regret']} | {s['zero']} | "
              f"{s['nodes']:,} | {s['wallMs'] / 1000:.1f} | {s['half']['even']}/{s['half']['odd']} | "
              f"{len(s['beats'])} | {s['terminations']} |")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--only")
    r.add_argument("--force", action="store_true")
    t = sub.add_parser("table")
    t.add_argument("--only")
    t.add_argument("--sort", action="store_true", help="按遗憾排序")
    a = ap.parse_args()
    cmd_run(a) if a.cmd == "run" else cmd_table(a)


if __name__ == "__main__":
    main()
