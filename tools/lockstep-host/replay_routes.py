#!/usr/bin/env python3
"""--replay-routes 的配套脚本（只用标准库，在工程根目录用 python3 -I 运行）。

子命令：
  build   把路线来源整理成宿主读的路线文件。来源写成 标签=路径，可重复：
            - `sts2 bench` / tools/batch_bench.py 的结果 JSON（roots[].actions、won、finalHp、potionsUsed、metricV2.maxHpEnd）
            - 参照表（corpus/restored/reference.json，roots[].best）
          根状态取 --hostroots（tools/batch_bench.py prepare-host 的输出，与求解时同一份根），
          对局包目录名与恢复等级取 --manifest。
  report  汇总宿主的 results.jsonl：真游戏结局 vs Rust 自称 / Rust 现走，按状态与差值分类，可写 Markdown 逐根表。

口径：折算 = 终局生命 − 9 × 用药瓶数，没打赢记 −9 × 开战持有瓶数（docs/eval/reference-table-v1.md 的 v1）；
用药瓶数 = max(UsePotion 条数, 开战与终局药水栏净减少)。
"""

import argparse
import json
import os
import sys


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def cmd_build(a):
    man = load(a.manifest)
    entries = {e["name"]: e for e in man["entries"]}
    routes = []
    skipped = []
    for spec in a.source:
        label, _, path = spec.partition("=")
        data = load(path)
        for r in data["roots"]:
            name = r["name"]
            e = entries.get(name)
            root = os.path.join(a.hostroots, name + ".json")
            if e is None or not os.path.exists(root):
                skipped.append(f"{label}:{name} 没有清单条目或根文件")
                continue
            if "best" in r:  # 参照表
                b = r["best"]
                acts, claim = b.get("actions"), {
                    "won": b["won"], "finalHp": b["finalHp"], "potionsUsed": b["potionsUsed"],
                    "maxHp": None, "sourceLabel": b.get("sourceLabel"), "startPotions": r.get("startPotions"),
                    "adjustedFinalHpV2": b.get("adjustedFinalHpV2"),
                }
            else:  # bench 结果
                if r.get("error"):
                    skipped.append(f"{label}:{name} 求解出错 {r['error']}")
                    continue
                acts, claim = r.get("actions"), {
                    "won": r["won"], "finalHp": r["finalHp"], "potionsUsed": r["potionsUsed"],
                    "maxHp": r.get("metricV2", {}).get("maxHpEnd"), "startPotions": r.get("potionsHeldAtStart"),
                    "replayMatchesSearch": r.get("replay", {}).get("matchesSearch"),
                    "adjustedFinalHpV2": r.get("metricV2", {}).get("adjustedCenti", 0) / 100,
                }
            if not acts:
                skipped.append(f"{label}:{name} 没有动作")
                continue
            src = e["source"]
            routes.append({
                "name": name, "source": label, "bundle": f"{src['batch']}-{src['entry']}".upper(),
                "root": os.path.abspath(root), "restoreLevel": e.get("level"), "corrections": e.get("corrections"),
                "actions": acts, "claim": claim,
            })
    routes.sort(key=lambda x: (x["name"], x["source"]))
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump({"routes": routes}, f, ensure_ascii=False)
    print(f"写了 {len(routes)} 条路线到 {a.output}；跳过 {len(skipped)}")
    for s in skipped:
        print("  跳过", s)
    return 0


def folded(won, hp, used, start_potions):
    if not won:
        return -9 * (start_potions or 0)
    return hp - 9 * used


def classify(row):
    """返回 (类别, 真游戏折算 − 自称折算)。"""
    st = row["status"]
    claim, live, rust = row.get("claim") or {}, row.get("live"), row.get("rust")
    sp = claim.get("startPotions")
    if sp is None and row.get("rustStart"):
        sp = len(row["rustStart"].get("potions") or [])
    if st == "rust_route_broken":
        return "旧内核路线·当前内核走不通", None
    if st in ("live_map_fail", "pick_map_fail", "live_rejected", "error", "max_steps", "route_unfinished"):
        return f"回放不通:{st}", None
    if not live:
        return "回放不通:无结局", None
    lf = folded(live["won"], live["hp"], live["potionsUsed"], sp)
    cf = folded(claim["won"], claim["finalHp"], claim["potionsUsed"], sp)
    d = lf - cf
    if live["won"] == claim["won"] and live["hp"] == claim["finalHp"] and live["potionsUsed"] == claim["potionsUsed"]:
        return "一致", 0
    return ("Rust 高估" if d < 0 else "Rust 低估" if d > 0 else "生命/用药不同·折算相同"), d


def rust_vs_claim(row):
    claim, rust = row.get("claim") or {}, row.get("rust")
    if not rust or row["status"] == "rust_route_broken":
        return None
    return (rust["won"], rust["hp"], rust["potionsUsed"]) == (claim["won"], claim["finalHp"], claim["potionsUsed"])


def cmd_report(a):
    rows = []
    with open(a.results, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))
    last = {}
    for r in rows:  # 续跑时同一（根，来源）以最后一行为准
        last[(r["name"], r["source"])] = r
    rows = sorted(last.values(), key=lambda r: (r["source"], r["name"]))
    out = {}
    for src in sorted({r["source"] for r in rows}):
        rs = [r for r in rows if r["source"] == src]
        cats, over, under = {}, [], []
        for r in rs:
            c, d = classify(r)
            r["_cat"], r["_d"] = c, d
            cats[c] = cats.get(c, 0) + 1
            if c == "Rust 高估":
                over.append(d)
            elif c == "Rust 低估":
                under.append(d)
        stale = sum(1 for r in rs if rust_vs_claim(r) is False)
        out[src] = {"routes": len(rs), "categories": cats, "overestimateRoots": len(over), "overestimateTotal": -sum(over),
                    "underestimateRoots": len(under), "underestimateTotal": sum(under),
                    "rustReplayDiffersFromClaim": stale,
                    "firstDivergence": sum(1 for r in rs if r.get("firstDivergenceStep") is not None)}
        print(f"== {src}: {len(rs)} 条")
        for c, n in sorted(cats.items(), key=lambda kv: -kv[1]):
            print(f"   {c}: {n}")
        print(f"   Rust 高估 {len(over)} 根，合计 {-sum(over)} 点；低估 {len(under)} 根，合计 {sum(under)} 点；"
              f"有实质分歧的 {out[src]['firstDivergence']} 根；Rust 现走结局 ≠ 自称 {stale} 根")
        # 终局摘要的新字段（RouteReplay.cs 的 summaryCmp）：每项一致的条数 / 比较了的条数。
        sc = [r["summaryCmp"] for r in rs if isinstance(r.get("summaryCmp"), dict) and "error" not in r["summaryCmp"]]
        if sc:
            keys = ["rngRun", "rngPlayer", "deck", "deckFields", "relicCounters", "potions", "recoverableGold", "thiefReturnedCards"]
            agg = {k: sum(1 for s in sc if s.get(k, {}).get("ok")) for k in keys}
            out[src]["terminalSummary"] = {"compared": len(sc), "ok": agg}
            print("   终局摘要 " + "，".join(f"{k} {agg[k]}/{len(sc)}" for k in keys))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"summary": out, "rows": [{k: v for k, v in r.items() if not k.startswith("_") or k in ("_cat", "_d")} for r in rows]},
                      f, ensure_ascii=False, indent=1)
    if a.md:
        lines = ["| 根 | 来源 | 恢复等级 | 状态 | 自称 | Rust 现走 | 真游戏 | 类别 | 折算差 | 第一处实质分歧 |", "|---|---|---|---|---|---|---|---|---|---|"]
        for r in rows:
            c = r.get("claim") or {}
            cl = f"{'胜' if c.get('won') else '负'}/{c.get('finalHp')}/p{c.get('potionsUsed')}"
            fd = "—" if r.get("firstDivergenceStep") is None else f"s{r['firstDivergenceStep']} t{r.get('firstDivergenceTurn')} {r.get('firstDivergenceAction')}: {'; '.join(r.get('firstDivergenceClasses') or [])[:120]}"
            if r["status"] not in ("completed",):
                fd = f"停在 s{r.get('stopStep')}: {(r.get('stopReason') or '')[:120]}" + ("" if r.get("firstDivergenceStep") is None else f"；先有分歧 s{r['firstDivergenceStep']}")
            lines.append(f"| `{r['name']}` | {r['source']} | {r.get('restoreLevel')} | {r['status']} | {cl} | {r.get('rustSummary') or '—'} | {r.get('liveSummary') or '—'} | {r['_cat']} | {'' if r['_d'] is None else r['_d']} | {fd.replace('|', '/')} |")
        with open(a.md, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--source", action="append", required=True, help="标签=bench 结果或参照表 JSON")
    b.add_argument("--hostroots", required=True)
    b.add_argument("--manifest", default="corpus/restored/manifest.json")
    b.add_argument("-o", "--output", required=True)
    r = sub.add_parser("report")
    r.add_argument("results")
    r.add_argument("--json")
    r.add_argument("--md")
    a = ap.parse_args()
    return cmd_build(a) if a.cmd == "build" else cmd_report(a)


if __name__ == "__main__":
    sys.exit(main())
