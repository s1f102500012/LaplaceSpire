#!/usr/bin/env python3
"""两次宿主运行（combats.jsonl）逐场对照：根状态、路线、求解自称、回放结局、终局摘要比较结果。

用法: python3 -I tools/laplace-host/compare_runs.py <运行A目录> <运行B目录>
按 (局, 第几场) 对齐。比较的键：rootSha、routeSha、routeSteps、claim、nodes、status、executed、live、rustOutcome、
endHp、liveAtEnd、summaryOk、summaryCmp（整份，去掉只与计时有关的字段——这里没有）。
"""
import json
import sys

KEYS = ["encounter", "rootSha", "routeSha", "routeSteps", "claim", "nodes", "status", "executed", "live",
        "rustOutcome", "endHp", "liveAtEnd", "summaryOk", "summaryCmp", "stop"]


def load(d):
    rows = {}
    with open(f"{d}/combats.jsonl", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                rows[(r["run"], r["fight"])] = r
    return rows


def main():
    a, b = load(sys.argv[1]), load(sys.argv[2])
    keys = sorted(set(a) | set(b))
    same = 0
    diffs = []
    for k in keys:
        ra, rb = a.get(k), b.get(k)
        if ra is None or rb is None:
            diffs.append((k, "只在一边", None, None))
            continue
        bad = [x for x in KEYS if json.dumps(ra.get(x), sort_keys=True, ensure_ascii=False) != json.dumps(rb.get(x), sort_keys=True, ensure_ascii=False)]
        if bad:
            for x in bad:
                diffs.append((k, x, ra.get(x), rb.get(x)))
        else:
            same += 1
    summ_a = sum(1 for r in a.values() if r.get("summaryOk"))
    summ_b = sum(1 for r in b.values() if r.get("summaryOk"))
    print(f"A={sys.argv[1]} ({len(a)} 场, 终局摘要全一致 {summ_a})")
    print(f"B={sys.argv[2]} ({len(b)} 场, 终局摘要全一致 {summ_b})")
    print(f"逐字相同的场次: {same}/{len(keys)}")
    for k, x, va, vb in diffs[:40]:
        print(f"  {k[0]} f{k[1]} {x}: A={json.dumps(va, ensure_ascii=False)[:200]} B={json.dumps(vb, ensure_ascii=False)[:200]}")
    return 0 if not diffs else 1


if __name__ == "__main__":
    sys.exit(main())
