#!/usr/bin/env python3
"""实验 A 汇总。读批跑目录里的 p96 / e<W> / n<W>.jsonl、参照 ref.json、生产基线 d1j4.jsonl。
用法：python3 -I tools/speed_ceiling/analyze_a.py <批跑目录> <ref.json> <d1j4.jsonl> [宽度,逗号分隔]
"""
import json, os, statistics, sys

d, ref_p, base_p = sys.argv[1:4]
widths = [int(x) for x in (sys.argv[4] if len(sys.argv) > 4 else "2,4,8,16,24,48").split(",")]


def load(p):
    out = {}
    if os.path.exists(p):
        for l in open(p):
            if l.strip():
                r = json.loads(l)["root"]
                out[r["name"]] = r
    return out


ref = {r["name"]: r for r in json.load(open(ref_p))["roots"]}
base = load(base_p)
runs = {"p96": load(os.path.join(d, "p96.jsonl"))}
for w in widths:
    runs[f"e{w}"] = load(os.path.join(d, f"e{w}.jsonl"))
    runs[f"n{w}"] = load(os.path.join(d, f"n{w}.jsonl"))
names = sorted(ref)


def key(r):
    return (r["won"], r["metricV2"]["solverObjectiveCenti"])


def ok(r, n):
    return r is not None and not r.get("error") and key(r) >= (ref[n]["won"], ref[n]["objective"])


def q(xs, p):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def tpn(r):
    return r["transitionCount"] / max(1, r["nodesExpanded"])


print(f"根 {len(names)}（首领 {sum('-BOSS-' in n for n in names)}），参照取 r3 的 {sum(ref[n]['source'] == 'r3' for n in names)} 根")
# 对照基线：单趟 W96 无保送
p = runs["p96"]
pw = sum(1 for n in names if n in p and p[n]["won"])
pok = sum(1 for n in names if ok(p.get(n), n))
reg = [(ref[n]["objective"] - p[n]["metricV2"]["solverObjectiveCenti"]) / 100 for n in names if n in p and p[n]["won"]]
print(f"单趟 W96 无保送：胜 {pw}/{len(names)}，不差于参照 {pok}；胜根遗憾合计 {sum(reg):.2f} 点；节点合计 {sum(p[n]['nodesExpanded'] for n in names if n in p)}，"
      f"生产节点合计 {sum(base[n]['nodesExpanded'] for n in names)}")

print()
print("| 宽度 | 保送：不差于参照 | 保送：胜 | 保送：节点合计 | 保送：转移/节点 | 无保送：胜 | 无保送：不差于参照 | 无保送：胜负翻转（相对参照） | 无保送：胜根遗憾合计（点） | 无保送：节点合计 | 无保送：转移/节点 |")
print("|---|---|---|---|---|---|---|---|---|---|---|")
for w in widths:
    e, nn = runs[f"e{w}"], runs[f"n{w}"]
    eo = sum(ok(e.get(n), n) for n in names)
    ew = sum(1 for n in names if n in e and e[n]["won"])
    en = sum(e[n]["nodesExpanded"] for n in names if n in e)
    et = sum(e[n]["transitionCount"] for n in names if n in e) / max(1, en)
    nw = sum(1 for n in names if n in nn and nn[n]["won"])
    no = sum(ok(nn.get(n), n) for n in names)
    flips = sum(1 for n in names if n in nn and ref[n]["won"] and not nn[n]["won"])
    regs = sum((ref[n]["objective"] - nn[n]["metricV2"]["solverObjectiveCenti"]) / 100 for n in names if n in nn and nn[n]["won"])
    nnn = sum(nn[n]["nodesExpanded"] for n in names if n in nn)
    nt = sum(nn[n]["transitionCount"] for n in names if n in nn) / max(1, nnn)
    print(f"| {w} | {eo} | {ew} | {en} | {et:.2f} | {nw} | {no} | {flips} | {regs:.2f} | {nnn} | {nt:.2f} |")

# 每根最小束宽
print()
rows = []
for n in names:
    mw = next((w for w in widths if ok(runs[f"e{w}"].get(n), n)), None)
    r = runs[f"e{mw}"][n] if mw else None
    pr = base[n]
    esc = r.get("escort") if r else None
    rows.append((n, mw, r["nodesExpanded"] if r else None, r["transitionCount"] if r else None, pr["nodesExpanded"], pr["transitionCount"], esc))
print("| 根 | 参照来源 | 最小保送束宽 | 该宽度节点 | 生产节点 | 节点倍数（生产 / 保送） | 转移倍数 | 保送最大 k / 参照长度 |")
print("|---|---|---|---|---|---|---|---|")
for n, mw, nodes, tr, pn, pt, esc in rows:
    if mw:
        print(f"| {n} | {ref[n]['source']} | {mw} | {nodes} | {pn} | {pn / nodes:.1f} | {pt / tr:.1f} | {esc['maxKKept'] if esc else '-'} / {esc['refLen'] if esc else '-'} |")
    else:
        e = runs[f"e{widths[-1]}"].get(n, {})
        esc = e.get("escort") or {}
        print(f"| {n} | {ref[n]['source']} | > {widths[-1]} | - | {pn} | - | - | {esc.get('maxKKept')} / {esc.get('refLen')} |")
for label, sel in (("全部", lambda n: True), ("精英", lambda n: "-ELITE-" in n), ("首领", lambda n: "-BOSS-" in n)):
    rat = [pn / nodes for n, mw, nodes, tr, pn, pt, esc in rows if mw and sel(n)]
    rt = [pt / tr for n, mw, nodes, tr, pn, pt, esc in rows if mw and sel(n)]
    miss = sum(1 for n, mw, *_ in rows if not mw and sel(n))
    if rat:
        print(f"{label}: 有最小宽度的 {len(rat)} 根，节点倍数 中位 {statistics.median(rat):.1f}、四分位 {q(rat, .25):.1f}–{q(rat, .75):.1f}、最小 {min(rat):.1f}、最大 {max(rat):.1f}；"
              f"转移倍数 中位 {statistics.median(rt):.1f}、四分位 {q(rt, .25):.1f}–{q(rt, .75):.1f}；最宽仍保不住 {miss} 根")
mws = [mw for _, mw, *_ in rows if mw]
print("最小宽度分布:", {w: mws.count(w) for w in widths}, " 保不住:", sum(1 for _, mw, *_ in rows if not mw))
