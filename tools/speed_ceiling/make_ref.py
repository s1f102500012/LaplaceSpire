#!/usr/bin/env python3
"""实验 A 的参照：逐根取「生产配置单次搜索」与「生产配置 + 逐回合重解 3 回合」里更好的一条
（先比胜负，再比缺省定价的求解器目标值 metricV2.solverObjectiveCenti），写成 bench 结果格式（roots[].actions）。
用法：python3 -I tools/speed_ceiling/make_ref.py <r0.jsonl 或 bench json> <r3.jsonl 或 bench json> --only A,B -o ref.json
"""
import argparse, json


def load(p):
    if p.endswith(".jsonl"):
        return {json.loads(l)["root"]["name"]: json.loads(l)["root"] for l in open(p) if l.strip()}
    return {r["name"]: r for r in json.load(open(p))["roots"]}


ap = argparse.ArgumentParser()
ap.add_argument("r0")
ap.add_argument("r3")
ap.add_argument("--only", required=True)
ap.add_argument("-o", required=True)
a = ap.parse_args()
r0, r3 = load(a.r0), load(a.r3)
out = []
for n in a.only.split(","):
    x, y = r0[n], r3[n]
    kx = (x["won"], x["metricV2"]["solverObjectiveCenti"])
    ky = (y["won"], y["metricV2"]["solverObjectiveCenti"])
    src = "r3" if ky > kx else "r0"
    b = y if src == "r3" else x
    out.append({"name": n, "source": src, "won": b["won"], "objective": b["metricV2"]["solverObjectiveCenti"],
                "r0Objective": kx[1], "r3Objective": ky[1], "r0Nodes": x["nodesExpanded"], "r3Nodes": y["nodesExpanded"],
                "actions": b["actions"]})
json.dump({"roots": out}, open(a.o, "w"), ensure_ascii=False, indent=1)
print(f"{len(out)} 根，取 r3 的 {sum(o['source'] == 'r3' for o in out)} 根")
