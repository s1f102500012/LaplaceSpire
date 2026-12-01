#!/usr/bin/env python3
"""普通战极速档扫描的辅助脚本（docs/FAST-PRESET-2026-12-01.md；只用标准库，在工程根目录用 python3 -I 运行）。

  lists -o DIR                        写三份语料的普通战根名单（房间类型 Monster）：DIR/normal-{community,restored,gatekeeper}.txt，
                                      逗号分隔，直接给 batch_bench.py run --only-roots；恢复语料只列有宿主请求的根
  table RESULTS prod CAND...          汇总 RESULTS/{community,restored,gk}/<配置>.json（batch_bench.py run 的产物），
                                      各候选相对 prod 的胜负翻转、遗憾增量（v2，点生命）、最差 5 根、耗时、节点、峰值内存；
                                      JSON 写 stdout，Markdown 表写 stderr
"""
import json, os, statistics, sys

REF = {"community": "corpus/community/reference.json", "restored": "corpus/restored/reference.json",
       "gk": "corpus/gatekeeper/reference.json"}


def load(path):
    with open(path, encoding="utf-8") as f:
        return {r["name"]: r for r in json.load(f)["roots"]}


def ref_v2(corpus):
    with open(REF[corpus], encoding="utf-8") as f:
        return {r["name"]: r["best"]["adjustedFinalHpV2"] for r in json.load(f)["roots"]}


def pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def cmd_table(base_dir, prod, cands):
    rows = {}
    for corpus in ("community", "restored", "gk"):
        d = os.path.join(base_dir, corpus)
        if not os.path.exists(os.path.join(d, f"{prod}.json")):
            continue
        refs = ref_v2(corpus)
        P = load(os.path.join(d, f"{prod}.json"))
        for c in [prod] + cands:
            C = load(os.path.join(d, f"{c}.json"))
            for name, r in C.items():
                rows.setdefault(c, []).append((corpus, name, r, P.get(name), refs.get(name)))
    out = {}
    for c in [prod] + cands:
        R = rows[c]
        ok = [(co, n, r, p, ref) for co, n, r, p, ref in R if not r.get("error") and p and not p.get("error")]
        errs = [n for co, n, r, p, ref in R if r.get("error")]
        flips_lost = [f"{co}/{n}" for co, n, r, p, ref in ok if p["won"] and not r["won"]]
        flips_won = [f"{co}/{n}" for co, n, r, p, ref in ok if not p["won"] and r["won"]]
        deltas = [((p["metricV2"]["adjustedCenti"] - r["metricV2"]["adjustedCenti"]) / 100, f"{co}/{n}") for co, n, r, p, ref in ok]
        reg_inc = []
        for co, n, r, p, ref in ok:
            if ref is None:
                continue
            rr = max(0.0, ref - r["metricV2"]["adjustedCenti"] / 100)
            rp = max(0.0, ref - p["metricV2"]["adjustedCenti"] / 100)
            reg_inc.append(rr - rp)
        el = [r["elapsedMs"] for co, n, r, p, ref in ok]
        nodes = [r["nodesExpanded"] for co, n, r, p, ref in ok]
        rss = [r["maxRssMb"] for co, n, r, p, ref in ok if r.get("maxRssMb") is not None]
        replay_bad = [f"{co}/{n}" for co, n, r, p, ref in ok if not r["replay"]["ok"]]
        worst = sorted(deltas, key=lambda x: -x[0])[:5]
        N = len(ok)
        out[c] = {
            "roots": N, "errors": errs, "won": sum(1 for x in ok if x[2]["won"]),
            "flipsToLoss": flips_lost, "flipsToWin": flips_won,
            "flipRate": (len(flips_lost) + len(flips_won)) / N if N else None,
            "meanDeltaV2": sum(d for d, _ in deltas) / N, "meanDeltaV2Pos": sum(max(0, d) for d, _ in deltas) / N,
            "meanRegretIncrement": sum(reg_inc) / len(reg_inc) if reg_inc else None, "regretRoots": len(reg_inc),
            "rootsWorse": sum(1 for d, _ in deltas if d > 0), "rootsBetter": sum(1 for d, _ in deltas if d < 0),
            "worst5": worst,
            "elapsedMsMedian": statistics.median(el), "elapsedMsP95": pct(el, 0.95), "elapsedMsMax": max(el),
            "nodesMedian": statistics.median(nodes), "nodesP95": pct(nodes, 0.95),
            "maxRssMbMax": max(rss) if rss else None, "maxRssMbMedian": statistics.median(rss) if rss else None,
            "replayIssues": replay_bad,
        }
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    print()
    print("\n| 配置 | 根 | 胜 | 翻转（胜→负 / 负→胜） | 翻转率 | 平均遗憾增量 | 有符号均差 | 变差/变好根 | 耗时中位 ms | P95 ms | 节点中位 | 峰值内存 MB（最大 / 中位） | 回放问题 |", file=sys.stderr)
    for c, s in out.items():
        print(f"| {c} | {s['roots']} | {s['won']} | {len(s['flipsToLoss'])} / {len(s['flipsToWin'])} | {s['flipRate']*100:.2f}% | "
              f"{s['meanRegretIncrement']:.2f} | {s['meanDeltaV2']:.2f} | {s['rootsWorse']}/{s['rootsBetter']} | {s['elapsedMsMedian']:.0f} | {s['elapsedMsP95']:.0f} | "
              f"{s['nodesMedian']:.0f} | {s['maxRssMbMax']:.0f} / {s['maxRssMbMedian']:.0f} | {len(s['replayIssues'])} |", file=sys.stderr)


def cmd_lists(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    out = {}
    m = json.load(open("corpus/community/manifest.json", encoding="utf-8"))
    out["community"] = [os.path.basename(e["scenario"])[:-5] for e in m["entries"]
                        if e.get("roomType") == "Monster" and not e.get("skipped")]
    m = json.load(open("corpus/restored/manifest.json", encoding="utf-8"))
    out["restored"] = [e["name"] for e in m["entries"] if e.get("roomType") == "Monster"
                       and os.path.exists(f"corpus/restored/host-requests/{e['name']}.json")]
    m = json.load(open("corpus/gatekeeper/manifest.json", encoding="utf-8"))
    out["gatekeeper"] = [e["name"] for e in m["entries"] if e.get("roomType") == "Monster"]
    for k, v in out.items():
        with open(os.path.join(out_dir, f"normal-{k}.txt"), "w", encoding="utf-8") as f:
            f.write(",".join(v))
        print(f"{k}: {len(v)} 根普通战")


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "lists" and sys.argv[2] == "-o":
        cmd_lists(sys.argv[3])
    elif len(sys.argv) >= 4 and sys.argv[1] == "table":
        cmd_table(sys.argv[2], sys.argv[3], sys.argv[4:])
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
