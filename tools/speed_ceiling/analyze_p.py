#!/usr/bin/env python3
"""实验 P 汇总：读 run_each.py 写出的每根 JSON（sts2 pricing-pool 的输出），打表。
用法：python3 -I tools/speed_ceiling/analyze_p.py target/sc/p [基线 d1j4.jsonl]
"""
import collections, json, os, statistics, sys

d = sys.argv[1]
base = {}
if len(sys.argv) > 2:
    for line in open(sys.argv[2]):
        r = json.loads(line)["root"]
        base[r["name"]] = r
rows = []
for f in sorted(os.listdir(d)):
    if f.endswith(".json"):
        rows.append((f[:-5], json.load(open(os.path.join(d, f)))))
print(f"根数 {len(rows)}")

# 打开收集开关不改搜索：与基线比节点、转移、动作
if base:
    same = sum(1 for n, r in rows if base[n]["nodesExpanded"] == r["default"]["nodes"]
               and base[n]["transitionCount"] == r["default"]["transitions"] and base[n]["actions"] == r["default"]["actions"])
    print(f"收集开关打开时与 d1j4 基线节点数、转移数、动作序列相同: {same}/{len(rows)}")

sizes = [r["pool"]["kept"] for _, r in rows]
nd = [r["pool"]["nonDominated"] for _, r in rows]
combos = [r["pool"]["potionCombos"] for _, r in rows]
distinct = [r["pool"]["wonDistinctVectors"] for _, r in rows]
pots = [r["startPotions"] for _, r in rows]
print("非支配集大小 分布:", sorted(collections.Counter(nd).items()), " 中位", statistics.median(nd), " 最大", max(nd))
print("其中用药组合数 分布:", sorted(collections.Counter(combos).items()))
print("开战药水瓶数 分布:", sorted(collections.Counter(pots).items()))
print("可能的用药组合数（2^瓶数）合计", sum(2 ** p for p in pots), " 覆盖", sum(combos))
print("胜利终局不同资源向量 中位", statistics.median(distinct), " 最大", max(distinct))
print("重放失败合计", sum(r["pool"]["replayFailed"] for _, r in rows))

names = [v["pricing"] for v in rows[0][1]["variants"]]
print()
print("| 定价 | 根 | 重排 ≥ 重解 | 重排 = 重解 | 重排 > 重解 | 重排落后根数 | 落后中位（点） | 落后最大（点） | 重解胜负翻转 | 重解向量在缺省搜索里见过 | 全量池比非支配池更好 | 缺省路线 = 重解 |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|")
tot = collections.Counter()
detail = []
for i, name in enumerate(names):
    ge = eq = gt = 0
    gaps = []
    flips = seen = allbetter = defeq = 0
    for n, r in rows:
        v = r["variants"][i]
        rr = v["rerankObjective"]
        rs = v["resolveObjective"]
        if not v["resolveWon"]:
            flips += 1
            ge += 1
            gt += 1
            continue
        seen += bool(v["resolveVectorSeenInDefaultSearch"])
        allbetter += (v["rerankAllObjective"] or -10**12) > (rr or -10**12)
        defeq += v["defaultPickObjective"] == rs
        if rr is None:
            gaps.append(None)
            continue
        if rr >= rs:
            ge += 1
            eq += rr == rs
            gt += rr > rs
        else:
            gaps.append((rs - rr) / 100)
            detail.append((name, n, (rs - rr) / 100, v))
    g = [x for x in gaps if x is not None]
    tot.update(ge=ge, n=len(rows))
    print(f"| {name} | {len(rows)} | {ge} | {eq} | {gt} | {len(gaps)} | {statistics.median(g) if g else '-'} | {max(g) if g else '-'} | {flips} | {seen}/{len(rows) - flips} | {allbetter} | {defeq} |")
print(f"合计 重排 ≥ 重解 {tot['ge']}/{tot['n']}")
print()
print("落后明细（定价、根、落后点数、重排终局生命 / 药是否还在、重解终局生命 / 药是否还在、重解向量见过）：")
for name, n, gap, v in sorted(detail, key=lambda x: -x[2]):
    print(f"  {name:8s} {n:26s} {gap:6.2f}  重排 {v['rerankFinalHp']} {v['rerankPotionsPresent']}  重解 {v['resolveFinalHp']} {v['resolvePotionsPresent']}  见过={v['resolveVectorSeenInDefaultSearch']}")

# 节点：重解各定价的节点合计与缺省
print()
dn = sum(r["default"]["nodes"] for _, r in rows)
print(f"缺省一次搜索节点合计 {dn}；各定价重解节点合计：")
for i, name in enumerate(names):
    s = sum(r["variants"][i]["resolveNodes"] for _, r in rows)
    print(f"  {name}: {s}（×{s / dn:.2f}）")
