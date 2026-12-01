#!/usr/bin/env python3
"""同时间对比（宿主 --timed-versus）的辅助脚本：选根、汇总报告（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

子命令：
  restored-tags      恢复语料里参与正式测量的根（corpus/restored/reference.json 的 61 根）对应的对局包目录名，
                     逗号分隔，直接给宿主的 --only。--split debug|holdout 只取调试集 / 保留集，--room 只取某类房间。
  gatekeeper-sample  从守门语料（corpus/gatekeeper/manifest.json）按房间类型分层、固定种子抽 N 场，
                     写宿主 --gatekeeper 要的列表文件（每行：名字 种子 phase 生成场数 场次）。
  report             汇总 results.jsonl：每根每档每个配置按重复次数取中位（分数取中位、耗时取中位），
                     报 Rust 各配置对 C# 的「同场 Rust 好 / C# 好 / 相同、合计差、胜场」与各配置的耗时中位 / P95、
                     撞时限比例、超出硬停比例、硬停次数、无路线 / 出错次数。

分数是 v2 口径（终局生命 + 终局药水栏价值 − 开战药水栏价值，默认版，见 docs/REFERENCE-V2-2026-11-30.md），
单位是生命点（结果里是 centi，这里除以 100）。没有裁判结局的（无路线、回放失败、出错）不进同场比较，单独计数。
用法见 docs/TIMED-VERSUS-2026-12-01.md。
"""

import argparse
import json
import math
import os
import random
import statistics
import sys
from collections import defaultdict

RUST_CFGS = ["rust-single", "rust-refine", "rust-prefine", "rust-host", "rust-host-single"]
CFG_NAMES = {"cs": "C#", "rust-single": "Rust 单次", "rust-refine": "Rust 含重解", "rust-prefine": "Rust 并行重解",
             "rust-host": "Rust 宿主入口（含并行重解）", "rust-host-single": "Rust 宿主入口（单次）"}


def load_rows(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass  # 中断留下的半行
    return rows


def bundle_tag(name):
    """q001-q01-defect-... → Q001-Q01（对局包目录名）。"""
    a, b = name.split("-")[:2]
    return f"{a.upper()}-{b.upper()}"


def cmd_restored_tags(a):
    with open(a.reference, encoding="utf-8") as f:
        ref = json.load(f)
    with open(a.manifest, encoding="utf-8") as f:
        man = {e["name"]: e for e in json.load(f)["entries"]}
    split = ref.get("split", {})
    want = None
    if a.split:
        key = {"debug": "debug", "holdout": "holdout"}[a.split]
        want = set(split.get(key, []))
    tags = []
    for r in ref["roots"]:
        n = r["name"]
        if want is not None and n not in want:
            continue
        if a.room and man.get(n, {}).get("roomType") not in a.room.split(","):
            continue
        tags.append(bundle_tag(n))
    print(",".join(tags))
    print(f"# {len(tags)} 根", file=sys.stderr)
    return 0


def cmd_gatekeeper_sample(a):
    with open(a.manifest, encoding="utf-8") as f:
        m = json.load(f)
    generated = {(s["seed"], s["phase"]): s["generated"] for s in m["sampling"]}
    by_room = defaultdict(list)
    for e in m["entries"]:
        by_room[e["roomType"]].append(e)
    total = sum(len(v) for v in by_room.values())
    rng = random.Random(a.seed)
    # 按房间类型比例分层（最大余数法），各层内随机抽
    quotas = {k: a.n * len(v) / total for k, v in by_room.items()}
    alloc = {k: int(q) for k, q in quotas.items()}
    for k in sorted(quotas, key=lambda k: quotas[k] - alloc[k], reverse=True)[: a.n - sum(alloc.values())]:
        alloc[k] += 1
    picked = []
    for k in sorted(by_room):
        pool = sorted(by_room[k], key=lambda e: e["name"])
        picked += rng.sample(pool, alloc[k])
    picked.sort(key=lambda e: e["name"])
    with open(a.output, "w", encoding="utf-8") as f:
        f.write(f"# 守门语料分层抽样 n={a.n} seed={a.seed}：{json.dumps(alloc, ensure_ascii=False)}\n")
        f.write("# 名字 种子 phase 生成场数 场次\n")
        for e in picked:
            f.write(f"{e['name']} {e['seed']} {e['phase']} {generated[(e['seed'], e['phase'])]} {e['fight']}\n")
    print(f"已写 {len(picked)} 场到 {a.output}：{alloc}")
    return 0


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, math.ceil(p / 100 * len(xs)) - 1)
    return xs[k]


def aggregate(rows):
    """(根, 档, 配置) → 每根汇总：分数取中位（偶数个取较低的中位，保证对应一次实际运行）、耗时取中位。"""
    groups = defaultdict(list)
    meta = {}
    for r in rows:
        if "cfg" not in r or "budgetMs" not in r:
            continue
        groups[(r["tag"], r["budgetMs"], r["cfg"])].append(r)
        meta.setdefault(r["tag"], {"roomType": r.get("roomType"), "encounter": r.get("encounter"), "character": r.get("character")})
    agg = {}
    for key, rs in groups.items():
        scored = [r for r in rs if r.get("v2Centi") is not None]
        walls = [r["wallMs"] for r in rs if isinstance(r.get("wallMs"), (int, float))]
        rec = {
            "runs": len(rs),
            "scoredRuns": len(scored),
            "wallMedian": statistics.median(walls) if walls else None,
            "hitLimit": sum(1 for r in rs if r.get("hitLimit")),
            "overHard": sum(1 for r in rs if r.get("overHard")),
            "hardStopped": sum(1 for r in rs if r.get("hardStopped")),
            "noRoute": sum(1 for r in rs if r.get("status") in ("hard_stop_none",)),
            "failed": sum(1 for r in rs if r.get("v2Centi") is None and r.get("status") != "hard_stop_none"),
            "statuses": sorted({str(r.get("status")) for r in rs}),
        }
        if scored:
            med = statistics.median_low([r["v2Centi"] for r in scored])
            pick = next(r for r in scored if r["v2Centi"] == med)
            rec.update(v2=med / 100, won=bool(pick.get("won")), v2Spread=(max(r["v2Centi"] for r in scored) - min(r["v2Centi"] for r in scored)) / 100)
        agg[key] = rec
    return agg, meta


def cmd_report(a):
    rows = []
    for p in a.results:
        rows += load_rows(p)
    agg, meta = aggregate(rows)
    rooms = set(a.room.split(",")) if a.room else None
    budgets = sorted({k[1] for k in agg})
    cfgs = [c for c in ["cs"] + RUST_CFGS if any(k[2] == c for k in agg)]
    tags = sorted({k[0] for k in agg if rooms is None or meta.get(k[0], {}).get("roomType") in rooms})
    out = {"budgets": {}, "roots": len(tags)}
    lines = []
    lines.append(f"根 {len(tags)} 个；结果行 {len(rows)} 条；文件 {', '.join(a.results)}" + (f"；只看 {a.room}" if rooms else ""))
    for b in budgets:
        ob = {"configs": {}, "pairs": {}}
        lines.append("")
        lines.append(f"## 预算 {b / 1000:g} 秒")
        lines.append("")
        lines.append("| 配置 | 有结局的根 | 胜 | v2 合计 | 耗时中位 ms | 耗时 P95 ms | 撞时限（运行） | 超出硬停（运行） | 硬停 | 无路线 | 失败 | 重复间 v2 极差 > 0 的根 |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for c in cfgs:
            recs = [agg[(t, b, c)] for t in tags if (t, b, c) in agg]
            if not recs:
                continue
            scored = [r for r in recs if "v2" in r]
            walls = [r["wallMedian"] for r in recs if r["wallMedian"] is not None]
            runs = sum(r["runs"] for r in recs)
            d = {
                "roots": len(recs),
                "scoredRoots": len(scored),
                "wins": sum(1 for r in scored if r["won"]),
                "v2Total": round(sum(r["v2"] for r in scored), 2),
                "wallMedianMs": statistics.median(walls) if walls else None,
                "wallP95Ms": pct(walls, 95),
                "runs": runs,
                "hitLimitRuns": sum(r["hitLimit"] for r in recs),
                "overHardRuns": sum(r["overHard"] for r in recs),
                "hardStoppedRuns": sum(r["hardStopped"] for r in recs),
                "noRouteRuns": sum(r["noRoute"] for r in recs),
                "failedRuns": sum(r["failed"] for r in recs),
                "unstableRoots": sum(1 for r in scored if r.get("v2Spread", 0) > 0),
            }
            ob["configs"][c] = d

            def frac(n):
                return f"{n}/{runs}（{100 * n / runs:.0f}%）" if runs else "-"

            lines.append(
                f"| {CFG_NAMES.get(c, c)} | {d['scoredRoots']}/{d['roots']} | {d['wins']} | {d['v2Total']:.2f} | "
                f"{d['wallMedianMs'] if d['wallMedianMs'] is None else round(d['wallMedianMs'])} | "
                f"{d['wallP95Ms'] if d['wallP95Ms'] is None else round(d['wallP95Ms'])} | {frac(d['hitLimitRuns'])} | {frac(d['overHardRuns'])} | "
                f"{d['hardStoppedRuns']} | {d['noRouteRuns']} | {d['failedRuns']} | {d['unstableRoots']} |"
            )
        if "cs" in cfgs:
            lines.append("")
            lines.append("| 对比（同场，两边都有结局） | 场数 | Rust 好 | C# 好 | 相同 | 合计差 Rust − C# | Rust 胜 / C# 胜 | 胜负翻转（Rust 胜 C# 负 / 反之） |")
            lines.append("|---|---|---|---|---|---|---|---|")
            for c in [c for c in cfgs if c != "cs"]:
                better = worse = same = 0
                diff = 0.0
                rw = cw = flip_r = flip_c = 0
                per = []
                for t in tags:
                    x, y = agg.get((t, b, c)), agg.get((t, b, "cs"))
                    if not x or not y or "v2" not in x or "v2" not in y:
                        continue
                    dv = x["v2"] - y["v2"]
                    diff += dv
                    better += dv > 0
                    worse += dv < 0
                    same += dv == 0
                    rw += x["won"]
                    cw += y["won"]
                    flip_r += x["won"] and not y["won"]
                    flip_c += y["won"] and not x["won"]
                    per.append({"tag": t, "rust": x["v2"], "cs": y["v2"], "diff": round(dv, 2)})
                n = better + worse + same
                ob["pairs"][c] = {"n": n, "rustBetter": better, "csBetter": worse, "same": same, "diffTotal": round(diff, 2),
                                  "rustWins": rw, "csWins": cw, "flipRustWins": flip_r, "flipCsWins": flip_c, "perRoot": per}
                lines.append(f"| {CFG_NAMES.get(c, c)} vs C# | {n} | {better} | {worse} | {same} | {diff:+.2f} | {rw} / {cw} | {flip_r} / {flip_c} |")
        out["budgets"][str(b)] = ob
    print("\n".join(lines))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("restored-tags")
    p.add_argument("--reference", default="corpus/restored/reference.json")
    p.add_argument("--manifest", default="corpus/restored/manifest.json")
    p.add_argument("--split", choices=["debug", "holdout"])
    p.add_argument("--room", help="Monster,Elite,Boss 中的若干个，逗号分隔")
    p = sub.add_parser("gatekeeper-sample")
    p.add_argument("--manifest", default="corpus/gatekeeper/manifest.json")
    p.add_argument("-n", type=int, default=60)
    p.add_argument("--seed", type=int, default=20261201)
    p.add_argument("-o", "--output", required=True)
    p = sub.add_parser("report")
    p.add_argument("results", nargs="+")
    p.add_argument("--room", help="只汇总这些房间类型（Monster,Elite,Boss）")
    p.add_argument("--json")
    a = ap.parse_args()
    return {"restored-tags": cmd_restored_tags, "gatekeeper-sample": cmd_gatekeeper_sample, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
