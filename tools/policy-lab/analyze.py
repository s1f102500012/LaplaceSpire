#!/usr/bin/env python3
"""读 target/policy-lab/summary.json（suite.py table 生成），打印报告用的分析表。

  python3 -I tools/policy-lab/analyze.py
"""

import json
import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
S = {s["name"]: s for s in json.load(open(os.path.join(ROOT, "target/policy-lab/summary.json")))}
REF = {r["name"]: r["best"] for r in json.load(open(os.path.join(ROOT, "corpus/community/reference.json")))["roots"]}


def key(t):  # (won, adj, finalHp) 越大越好
    return (t[0], t[1], t[2])


def external_best(names):
    runs = [S[n] for n in names]
    roots = runs[0]["names"]
    total = 0
    for r in roots:
        best = max((tuple(x["perRootAdj"][r]) for x in runs), key=key)
        total += REF[r]["adjustedFinalHp"] - best[1]
    won = sum(max((tuple(x["perRootAdj"][r]) for x in runs), key=key)[0] for r in roots)
    return total, won, sum(x["nodes"] for x in runs)


def main():
    print("## 外部取最优（由本次 base 跑结果重算）")
    combos = {"120+480": ["base-b120", "base-b480"], "30+120+480": ["base-b30", "base-b120", "base-b480"],
              "10+30+120": ["base-b10", "base-b30", "base-b120"]}
    internal = {"120+480": "pf-w120-480", "30+120+480": "pf-w30-120-480", "10+30+120": "pf-w10-30-120"}
    for c, names in combos.items():
        if not all(n in S for n in names):
            continue
        reg, won, nodes = external_best(names)
        line = f"外部 {c}: 遗憾 {reg} 胜 {won} 节点 {nodes:,}"
        i = S.get(internal[c])
        if i:
            better = worse = 0
            for r in i["names"]:
                ext = max((tuple(S[n]["perRootAdj"][r]) for n in names), key=key)
                own = tuple(i["perRootAdj"][r])
                if key(own) > key(ext):
                    better += 1
                elif key(own) < key(ext):
                    worse += 1
            line += f" | 内置 {i['name']}: 遗憾 {i['regret']} 胜 {i['won']} 节点 {i['nodes']:,}；逐根 内置更好 {better} / 更差 {worse}"
        print(line)

    print("\n## 每项改动相对同束宽基线（遗憾降幅 / 每多 10 万节点）")
    rows = []
    for s in S.values():
        if s["group"] in ("base",) or s["name"].endswith("-r2"):
            continue
        base = S.get(f"base-b{s['beam']}")
        if not base:
            continue
        dr = base["regret"] - s["regret"]
        dn = s["nodes"] - base["nodes"]
        eff = dr / (dn / 1e5) if dn > 0 else None
        rows.append((s["name"], s["beam"], s["regret"], dr, s["nodes"], dn, eff))
    rows.sort(key=lambda r: (-(r[6] if r[6] is not None else (1e9 if r[3] > 0 else -1e9 + r[3]))))
    print("| 配置 | 束宽 | 遗憾 | 遗憾降幅 | 节点 | 节点增量 | 每 10 万节点降遗憾 |")
    print("|---|---|---|---|---|---|---|")
    for n, b, reg, dr, nodes, dn, eff in rows:
        e = f"{eff:.1f}" if eff is not None else ("节点不增反降" if dr > 0 else ("—" if dr == 0 else "更差且不省节点" if dn >= 0 else "省节点但更差"))
        print(f"| {n} | {b} | {reg} | {dr:+d} | {nodes:,} | {dn:+,} | {e} |")

    print("\n## 超过参照的根（beatsReference）")
    beat = {}
    for s in S.values():
        for r in s["beats"]:
            beat.setdefault(r, []).append(s["name"])
    for r, cfgs in sorted(beat.items()):
        best = max(((n, tuple(S[n]["perRootAdj"][r])) for n in cfgs), key=lambda x: key(x[1]))
        print(f"- {r}: 参照 折算 {REF[r]['adjustedFinalHp']}（束宽 {REF[r]['beam']}）；最好 {best[0]} 折算 {best[1][1]}；"
              f"共 {len(cfgs)} 个配置超过: {', '.join(sorted(cfgs))}")

    print("\n## 所有配置都没达到参照的根")
    names = next(iter(S.values()))["names"]
    for r in names:
        regs = [s["perRoot"][r] for s in S.values() if r in s["perRoot"]]
        if min(regs) > 0:
            print(f"- {r}: 最小遗憾 {min(regs)}（参照 {'胜' if REF[r]['won'] else '负'} 折算 {REF[r]['adjustedFinalHp']}）")

    print("\n## 「束宽越大越差」代表根：各配置遗憾")
    watch = ["q001-q05", "q015-o066", "q014-o061", "q013-o058", "q006-o022"]
    full = {w: next(n for n in names if n.startswith(w)) for w in watch}
    print("| 配置 | " + " | ".join(watch) + " |")
    print("|---" * (len(watch) + 1) + "|")
    for s in sorted(S.values(), key=lambda s: s["regret"]):
        print(f"| {s['name']} | " + " | ".join(str(s["perRoot"].get(full[w], "错")) for w in watch) + " |")


if __name__ == "__main__":
    main()
