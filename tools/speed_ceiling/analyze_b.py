#!/usr/bin/env python3
"""实验 B 汇总：各裁剪档对生产基线（d1j4.jsonl）的节点、转移、耗时、胜负翻转、遗憾。
用法：python3 -I tools/speed_ceiling/analyze_b.py <批跑目录> <d1j4.jsonl> 配置,配置,...
遗憾按缺省定价的求解器目标值（metricV2.solverObjectiveCenti，点生命）与 v2（adjustedCenti）各给一份，
只在两边都胜的根上算；正 = 比基线差。
"""
import json, os, sys

d, base_p, cfgs = sys.argv[1], sys.argv[2], sys.argv[3].split(",")


def load(p):
    return {json.loads(l)["root"]["name"]: json.loads(l)["root"] for l in open(p) if l.strip()}


base = load(base_p)
first = load(os.path.join(d, cfgs[0] + ".jsonl"))
names = sorted(first)
B = {n: base[n] for n in names}
bn = sum(r["nodesExpanded"] for r in B.values())
bt = sum(r["transitionCount"] for r in B.values())
bm = sum(r["elapsedMs"] for r in B.values())
print(f"根 {len(names)}；基线 胜 {sum(r['won'] for r in B.values())} 节点 {bn} 转移 {bt} 耗时 {bm / 1000:.1f} s 转移/节点 {bt / bn:.2f}")
print("| 档 | 胜 | 胜→负 | 负→胜 | 节点（×基线） | 转移（×基线） | 转移/节点 | 耗时 s（×基线，参考） | 两边都胜根数 | 遗憾 V 合计（点） | 遗憾 V 最大 | 遗憾 v2 合计 | 更好 / 更差 / 相同 | 与基线逐根相同 |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
for c in cfgs:
    R = load(os.path.join(d, c + ".jsonl"))
    n_ = sum(R[n]["nodesExpanded"] for n in names)
    t_ = sum(R[n]["transitionCount"] for n in names)
    m_ = sum(R[n]["elapsedMs"] for n in names)
    wl = sum(1 for n in names if B[n]["won"] and not R[n]["won"])
    lw = sum(1 for n in names if not B[n]["won"] and R[n]["won"])
    both = [n for n in names if B[n]["won"] and R[n]["won"]]
    reg = [(B[n]["metricV2"]["solverObjectiveCenti"] - R[n]["metricV2"]["solverObjectiveCenti"]) / 100 for n in both]
    reg2 = [(B[n]["metricV2"]["adjustedCenti"] - R[n]["metricV2"]["adjustedCenti"]) / 100 for n in both]
    better = sum(1 for n in names if (R[n]["won"], R[n]["metricV2"]["solverObjectiveCenti"]) > (B[n]["won"], B[n]["metricV2"]["solverObjectiveCenti"]))
    worse = sum(1 for n in names if (R[n]["won"], R[n]["metricV2"]["solverObjectiveCenti"]) < (B[n]["won"], B[n]["metricV2"]["solverObjectiveCenti"]))
    same = sum(1 for n in names if R[n]["nodesExpanded"] == B[n]["nodesExpanded"] and R[n]["actions"] == B[n]["actions"])
    print(f"| {c} | {sum(R[n]['won'] for n in names)} | {wl} | {lw} | {n_}（×{n_ / bn:.2f}） | {t_}（×{t_ / bt:.2f}） | {t_ / n_:.2f} | {m_ / 1000:.1f}（×{m_ / bm:.2f}） | {len(both)} | {sum(reg):.2f} | {max(reg) if reg else 0:.2f} | {sum(reg2):.2f} | {better} / {worse} / {len(names) - better - worse} | {same} |")
print()
print("逐根转移倍数（档 / 基线）：")
for n in names:
    cells = []
    for c in cfgs:
        R = load(os.path.join(d, c + ".jsonl"))
        r = R[n]
        dv = (B[n]["metricV2"]["solverObjectiveCenti"] - r["metricV2"]["solverObjectiveCenti"]) / 100
        cells.append(f"{c} ×{r['transitionCount'] / B[n]['transitionCount']:.2f}{'' if r['won'] == B[n]['won'] else (' 翻负' if B[n]['won'] else ' 翻胜')}{'' if not (r['won'] and B[n]['won']) or dv == 0 else f' 遗憾{dv:+.2f}'}")
    print(f"  {n} {'W' if B[n]['won'] else 'L'} 转移/节点 {B[n]['transitionCount'] / B[n]['nodesExpanded']:.1f}: " + "；".join(cells))
