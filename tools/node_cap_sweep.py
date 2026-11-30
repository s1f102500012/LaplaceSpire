#!/usr/bin/env python3
"""节点上限曲线（docs/NODE-CAP-ANALYSIS-2026-11-30.md）：只跑两份语料的调试集，汇总 v2 遗憾。

子命令：
  run      逐个配置调 tools/batch_bench.py run（并行度 1、同时求解 2 根、每根墙钟上限、逐根落盘，可续跑）
           --mode r0|r3 --nodes 20000,50000,... 生成 n<值>-<mode>=PROD --nodes <值> [--refine-turns 3]
           --config 名字=参数串 另加任意配置（原样交给 batch_bench）
  summary  读 <out>/<语料>/<名字>.json，按参照表的调试集算 v2 遗憾、胜场、节点合计（用批跑结果里的
           metricV2，与 tools/reference.py regret 的数相同）

只用 Python 3 标准库，在工程根目录用 python3 -I 运行。保留集不跑：--only-roots 只给调试集。
"""

import argparse
import json
import os
import subprocess
import sys

CORPORA = {
    "community": ["--corpus", "corpus/community/scenarios"],
    "restored": ["--host-roots", "target/nc/hostroots"],
}


def debug_roots(corpus):
    with open(f"corpus/{corpus}/reference.json", encoding="utf-8") as f:
        ref = json.load(f)
    return ref, ref["split"]["debug"]


def cmd_run(a):
    if not os.path.isdir("target/nc/hostroots"):
        subprocess.run([sys.executable, "-I", "tools/batch_bench.py", "prepare-host", "-o", "target/nc/hostroots"], check=True)
    configs = list(a.config or [])
    if a.nodes:
        refine = " --refine-turns 3" if a.mode == "r3" else ""
        configs += [f"n{n}-{a.mode}=PROD --nodes {n}{refine}" for n in a.nodes.split(",")]
    timeout = a.timeout or (900 if a.mode == "r3" else 300)
    for corpus in a.corpora.split(","):
        _, dbg = debug_roots(corpus)
        if a.only:
            dbg = [n for n in dbg if n in a.only.split(",")]  # 只取调试集里的这几根
        if not dbg:
            continue
        cmd = [sys.executable, "-I", "tools/batch_bench.py", "run", *CORPORA[corpus], "--only-roots", ",".join(dbg),
               "--out-dir", os.path.join(a.out, corpus), "--jobs", "2", "--timeout", str(timeout), "--quiet"]
        for c in configs:
            cmd += ["--config", c]
        print(" ".join(cmd[:4]), corpus, len(configs), "个配置", flush=True)
        subprocess.run(cmd, check=False)
    return 0


def summarize(corpus, path):
    ref, dbg = debug_roots(corpus)
    refv = {r["name"]: r["best"]["adjustedFinalHpV2"] for r in ref["roots"]}
    with open(path, encoding="utf-8") as f:
        bench = json.load(f)
    rows = {}
    for r in bench["roots"]:
        n = r["name"]
        if n not in dbg or n not in refv:
            continue
        if r.get("error"):
            rows[n] = {"error": r["error"]}
            continue
        v = r["metricV2"]["adjustedCenti"] / 100
        main = (r.get("refine") or {}).get("nodesMain", r["nodesExpanded"])
        rows[n] = {"regret": round(refv[n] - v, 2), "won": r["won"], "nodes": r["nodesExpanded"], "nodesMain": main,
                   "v2": v}
    ok = [x for x in rows.values() if "error" not in x]
    return {
        "roots": len(ok), "errors": len(rows) - len(ok),
        "regret": round(sum(x["regret"] for x in ok), 2),
        "regretRoots": sum(x["regret"] > 0 for x in ok),
        "won": sum(x["won"] for x in ok),
        "nodes": sum(x["nodes"] for x in ok),
        "nodesMain": sum(x["nodesMain"] for x in ok),
        "perRoot": rows,
    }


def cmd_summary(a):
    out = {}
    for corpus in a.corpora.split(","):
        d = os.path.join(a.out, corpus)
        names = a.names.split(",") if a.names else sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json"))
        print(f"\n## {corpus}（调试集）")
        print("| 配置 | 根 | 胜 | v2 遗憾（根） | 节点合计 | 主求解节点合计 |")
        print("|---|---|---|---|---|---|")
        out[corpus] = {}
        for n in names:
            p = os.path.join(d, n + ".json")
            if not os.path.exists(p):
                continue
            s = summarize(corpus, p)
            out[corpus][n] = s
            err = f"（错误 {s['errors']}）" if s["errors"] else ""
            print(f"| `{n}` | {s['roots']}{err} | {s['won']} | {s['regret']:.2f}（{s['regretRoots']}） | "
                  f"{s['nodes']:,} | {s['nodesMain']:,} |".replace(",", " "))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
            f.write("\n")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--mode", choices=["r0", "r3"], default="r0")
    r.add_argument("--nodes", help="逗号分隔的节点上限")
    r.add_argument("--config", action="append")
    r.add_argument("--corpora", default="community,restored")
    r.add_argument("--out", default="target/nc/sweep")
    r.add_argument("--timeout", type=int)
    r.add_argument("--only", help="逗号分隔的根名，只跑调试集里的这些根")
    s = sub.add_parser("summary")
    s.add_argument("--corpora", default="community,restored")
    s.add_argument("--out", default="target/nc/sweep")
    s.add_argument("--names", help="逗号分隔的配置名（缺省为目录下全部）")
    s.add_argument("--json")
    a = ap.parse_args()
    return cmd_run(a) if a.cmd == "run" else cmd_summary(a)


if __name__ == "__main__":
    sys.exit(main())
