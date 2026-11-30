#!/usr/bin/env python3
"""自适应分级走到第几级、每段用多少节点、因何停止（docs/NODE-CAP-ANALYSIS-2026-11-30.md 第 1 节）。

靠 sts2-search 里默认关闭的诊断输出：环境变量 STS2_ADAPTIVE_TRACE=1 时每段向 stderr 打 `[adaptive] {json}`。
对两份语料调试集的每根，用生产配置（首领房用 prod-boss.json，恢复语料并进根旁 .policy.json）各跑一次
不精修的 `sts2 bench`（并行度 1，一次一根），按 --nodes 列出的每个值汇总：

  python3 -I tools/node_cap_trace.py --nodes 150000,2000000 -o target/nc/trace.json

只用 Python 3 标准库；在工程根目录运行。保留集不跑。
"""

import argparse
import json
import os
import subprocess
import sys

POL = "tools/policy-lab/policies"
CORPORA = {"community": "corpus/community/scenarios", "restored": "target/nc/hostroots"}


def merged_policy(base, extra, path):
    with open(base, encoding="utf-8") as f:
        p = json.load(f)
    p.update(extra)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(p, f)
    return path


def run_one(sts2, root_path, nodes, tmp):
    extra = {}
    pp = root_path[:-5] + ".policy.json"
    if os.path.exists(pp):
        with open(pp, encoding="utf-8") as f:
            extra = json.load(f)
    name = os.path.basename(root_path)[:-5]
    pol = merged_policy(f"{POL}/prod.json", extra, os.path.join(tmp, f"{name}.p.json"))
    boss = merged_policy(f"{POL}/prod-boss.json", extra, os.path.join(tmp, f"{name}.b.json"))
    out = os.path.join(tmp, f"{name}.out.json")
    env = dict(os.environ, STS2_ADAPTIVE_TRACE="1")
    p = subprocess.run([sts2, "bench", root_path, "--policy", pol, "--boss-policy", boss, "--nodes", str(nodes),
                        "--dop", "1", "-o", out], capture_output=True, text=True, env=env, timeout=300)
    events = [json.loads(l.split(" ", 1)[1]) for l in p.stderr.splitlines() if l.startswith("[adaptive] ")]
    with open(out, encoding="utf-8") as f:
        r = json.load(f)["roots"][0]
    passes = [e for e in events if e["ev"] == "pass"]
    st1 = next((e for e in events if e["ev"] == "stage1"), {})
    st2 = next((e for e in events if e["ev"] == "stage2"), {})
    # 第几级：A 段按出现顺序分级（每级先 A 后可选 B），用宽度区分
    widths = []
    for e in passes:
        if e["tag"].startswith("A"):
            widths.append(e["width"])
    return {
        "stages": len(widths), "stageWidths": widths,
        "stage1EarlyExit": st1.get("earlyExit"), "stage1ExitByLe3": st1.get("exitByLe3"),
        "stage1MeetsTarget": st1.get("meetsTarget"), "eliteOrBoss": st1.get("eliteOrBoss"),
        "needStage3": st2.get("needStage3"), "stage3BlockedByNonDefault": st2.get("stage3BlockedByNonDefault"),
        "passes": [{k: e[k] for k in ("tag", "width", "budget", "nodes", "termination", "won", "hp", "effLoss", "paid")}
                   for e in passes],
        "nodes": r["nodesExpanded"], "won": r["won"], "v2": r["metricV2"]["adjustedCenti"] / 100,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sts2", default="target/release/sts2")
    ap.add_argument("--nodes", default="150000,2000000")
    ap.add_argument("--corpora", default="community,restored")
    ap.add_argument("-o", "--output", required=True)
    a = ap.parse_args()
    tmp = os.path.join(os.path.dirname(a.output) or ".", "trace-tmp")
    os.makedirs(tmp, exist_ok=True)
    res = {}
    for c in a.corpora.split(","):
        with open(f"corpus/{c}/reference.json", encoding="utf-8") as f:
            dbg = json.load(f)["split"]["debug"]
        res[c] = {}
        for n in dbg:
            path = os.path.join(CORPORA[c], n + ".json")
            if not os.path.exists(path):
                continue
            res[c][n] = {}
            for nodes in a.nodes.split(","):
                try:
                    res[c][n][nodes] = run_one(a.sts2, path, int(nodes), tmp)
                except Exception as e:  # 导入失败等
                    res[c][n][nodes] = {"error": str(e)}
        print(c, len(res[c]), "根", flush=True)
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
        f.write("\n")
    for c, rows in res.items():
        for nodes in a.nodes.split(","):
            ok = [v[nodes] for v in rows.values() if "error" not in v[nodes]]
            hist = {}
            for x in ok:
                hist[x["stages"]] = hist.get(x["stages"], 0) + 1
            print(f"{c} nodes={nodes}: 根 {len(ok)}，走到的级数分布 {dict(sorted(hist.items()))}，"
                  f"第 1 级收工 {sum(bool(x['stage1EarlyExit']) for x in ok)}（其中靠「普通战 ≤3」{sum(bool(x['stage1ExitByLe3']) for x in ok)}），"
                  f"第 3 级被非默认档挡掉 {sum(bool(x['stage3BlockedByNonDefault']) for x in ok)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
