#!/usr/bin/env python3
"""汇总 --versus 的 results.jsonl（只用标准库）。

用法: python3 tools/lockstep-host/versus_report.py <results.jsonl>... [--json 输出.json] [--manifest corpus/restored/manifest.json]

--manifest：根是恢复出的原局（--versus --bundles）时，加一段与包里记录的旧求解器/更优路线预测的并排（同口径：预测毛战损 + 9×用药）。

口径（与 docs/eval/reference-table-v1.md 一致）：
- 折算终局生命 = 终局生命 - 9 × 用药瓶数（打赢时）；没打赢记 -9 × 开战持有瓶数。
- 裁判结局：C# 取 HotSearchCoordinator 的 SolverResult；Rust 取 Materializer 物化出的 SolverResult（被拒绝的没有）。
- 「游戏内」视角：Rust 被拒绝或失败时游戏会回退到 C#，这里用同场 C# 的结果代替（近似：游戏里回退的 C# 只剩余下的时间）。
- 撞时间上限：本方求解耗时 >= 0.95 × 预算；C# 另外把 Snapshot.BoundaryReason == TimeLimit 也算撞限。
"""
import json
import statistics
import sys

POTION = 9
CFGS = ["cs", "rust-prod", "rust-best"]


def metric(won, hp, potions, start_potions):
    return hp - POTION * potions if won else -POTION * start_potions


def judged(row, cfg):
    """返回 (won, hp, potions, folded) 或 None（无裁判结局）。"""
    d = row.get(cfg)
    if not d or d.get("status") != "ok" or d.get("judgeWon") is None:
        return None
    w, hp, p = d["judgeWon"], d["judgeHp"], d["judgePotions"]
    return (w, hp if w else 0, p, metric(w, hp, p, row["startPotions"]))


def ingame(row, cfg):
    """游戏内视角：Rust 没被采纳就回退到 C#。"""
    if cfg == "cs":
        return judged(row, "cs"), "cs"
    j = judged(row, cfg)
    if j is not None:
        return j, cfg
    return judged(row, "cs"), "fallback"


def hit_time(row, cfg):
    d = row.get(cfg) or {}
    ms = d.get("searchMs")
    if ms is None:
        return None
    lim = 0.95 * row["budgetS"] * 1000
    if cfg == "cs" and d.get("boundary") == "TimeLimit":
        return True
    return ms >= lim


def summarize(rows):
    out = {}
    n = len(rows)
    out["fights"] = n
    out["errors"] = [r["tag"] + ": " + r["error"] for r in rows if r.get("error")]
    rows = [r for r in rows if not r.get("error")]
    per = {}
    for cfg in CFGS:
        if not any(cfg in r for r in rows):
            continue
        st = {}
        js = [judged(r, cfg) for r in rows]
        st["judged"] = sum(1 for j in js if j)
        st["wins"] = sum(1 for j in js if j and j[0])
        st["foldedSum"] = sum(j[3] for j in js if j)
        st["hpSum"] = sum(j[1] for j in js if j)
        st["potionsSum"] = sum(j[2] for j in js if j)
        ig = [ingame(r, cfg)[0] for r in rows]
        st["ingameWins"] = sum(1 for j in ig if j and j[0])
        st["ingameFoldedSum"] = sum(j[3] for j in ig if j)
        st["fallbacks"] = sum(1 for r in rows if ingame(r, cfg)[1] == "fallback")
        stat = {}
        for r in rows:
            s = (r.get(cfg) or {}).get("status", "missing")
            stat[s] = stat.get(s, 0) + 1
        st["status"] = stat
        rej = {}
        for r in rows:
            d = r.get(cfg) or {}
            if d.get("status") == "rejected":
                rej[d.get("rejectCode")] = rej.get(d.get("rejectCode"), 0) + 1
            if d.get("status") == "rust_failed":
                rej["failed:" + str(d.get("failureCode"))] = rej.get("failed:" + str(d.get("failureCode")), 0) + 1
        st["rejectCodes"] = rej
        times = [(r.get(cfg) or {}).get("searchMs") for r in rows]
        times = [t for t in times if t is not None]
        if times:
            st["searchMsMedian"] = round(statistics.median(times), 1)
            st["searchMsMax3"] = sorted(times)[-3:]
        walls = [(r.get(cfg) or {}).get("wallMs") or (r.get(cfg) or {}).get("processWallMs") for r in rows]
        walls = [w for w in walls if w is not None]
        if walls:
            st["wallMsMedian"] = round(statistics.median(walls), 1)
        nodes = [(r.get(cfg) or {}).get("nodes") for r in rows]
        nodes = [x for x in nodes if x is not None]
        if nodes:
            st["nodesMedian"] = statistics.median(nodes)
        st["hitTime"] = sum(1 for r in rows if hit_time(r, cfg))
        if cfg != "cs":
            mism = []
            for r in rows:
                d = r.get(cfg) or {}
                if d.get("claimWon") is None or not d.get("replayOk"):
                    continue
                claim = (d["claimWon"], d["claimHp"])
                rep = (d["replayWon"], d["replayHp"])
                if claim != rep:
                    mism.append(f'{r["tag"]}: 自称 {claim} 裁判回放 {rep}')
            st["claimVsReplayMismatch"] = mism
            st["replayFail"] = [f'{r["tag"]}: {(r.get(cfg) or {}).get("replayFail")}' for r in rows
                                if (r.get(cfg) or {}).get("replayOk") is False]
        per[cfg] = st
    out["configs"] = per

    # 同场对比（C# vs 各 Rust 配置），分组：两边都自然搜完 / 至少一边撞时间上限
    pairs = {}
    for cfg in CFGS[1:]:
        if cfg not in per:
            continue
        for view in ("judge", "ingame"):
            groups = {"all": [], "natural": [], "timeBound": []}
            for r in rows:
                a = judged(r, "cs")
                b = judged(r, cfg) if view == "judge" else ingame(r, cfg)[0]
                if a is None or b is None:
                    continue
                g = "natural" if not hit_time(r, "cs") and not hit_time(r, cfg) else "timeBound"
                rec = (r["tag"], r["character"], r["encounter"], a, b)
                groups["all"].append(rec)
                groups[g].append(rec)
            res = {}
            for g, recs in groups.items():
                better = sum(1 for x in recs if x[4][3] > x[3][3])
                worse = sum(1 for x in recs if x[4][3] < x[3][3])
                res[g] = {
                    "n": len(recs),
                    "rustBetter": better,
                    "csBetter": worse,
                    "same": len(recs) - better - worse,
                    "rustMinusCs": sum(x[4][3] - x[3][3] for x in recs),
                    "csWins": sum(1 for x in recs if x[3][0]),
                    "rustWins": sum(1 for x in recs if x[4][0]),
                }
            top = sorted(groups["all"], key=lambda x: -abs(x[4][3] - x[3][3]))[:6]
            res["largest"] = [
                {"tag": t, "char": c, "enc": e, "cs": a, cfg: b, "diff": b[3] - a[3]}
                for (t, c, e, a, b) in top if b[3] != a[3]
            ]
            pairs[f"{cfg}/{view}"] = res
    out["pairs"] = pairs
    return out


DEAD = "dead"


def adj_loss(won, loss, potions):
    """包里记录的口径：预测战损（毛战损）+ 9 × 用药数；没打赢记 "dead"（比任何打赢都差）。越小越好。"""
    if loss is None:
        return None
    if not won:
        return DEAD
    return loss + POTION * (potions or 0)


def cmp_adj(a, b):
    """a 相对 b：负数 a 更好。返回 (符号, 数值差或 None)。"""
    if a == DEAD and b == DEAD:
        return 0, None
    if a == DEAD:
        return 1, None
    if b == DEAD:
        return -1, None
    return (a > b) - (a < b), a - b


def reference_compare(rows, manifest):
    """与包里记录（v0.111.0 + 旧求解器 0.44–0.50）的同口径预测并排。仅供参考。"""
    ents = {}
    for e in manifest["entries"]:
        ents[f'{e["source"]["batch"]}-{e["source"]["entry"]}'] = e
    out = {"note": "包里数字来自 v0.111.0 游戏数值与旧求解器；口径 = 预测毛战损 + 9×用药，越小越好；仅供参考",
           "perFight": []}
    agg = {}
    for r in rows:
        if r.get("error"):
            continue
        e = ents.get(r["tag"])
        if not e:
            continue
        ref = e.get("reference") or {}
        old = ref.get("oldSolverTurn1")
        imp = ref.get("improved")
        old_adj = adj_loss(old.get("deathTurn") is None, old.get("projectedBattleHpLost"), old.get("potionCount")) if old else None
        imp_adj = adj_loss(imp.get("deathTurn") is None, imp.get("projectedBattleHpLost"), imp.get("potionCount")) if imp else None
        row = {"tag": r["tag"], "level": e.get("level"), "oldTurn1": old_adj, "improved": imp_adj,
               "improvedFromTurn": ref.get("improvedFromTurn")}
        for cfg in ("cs", "rust-prod"):
            d = r.get(cfg) or {}
            if d.get("status") == "ok" and d.get("projectedBattleHpLost") is not None:
                row[cfg] = adj_loss(d.get("judgeWon"), d.get("projectedBattleHpLost"), d.get("judgePotions"))
            else:
                row[cfg] = None
            for refname in ("oldTurn1", "improved"):
                if row[refname] is None or row[cfg] is None:
                    continue
                if refname == "improved" and row["improvedFromTurn"] != 1:
                    key = f"{cfg}_vs_improved_laterStart"
                else:
                    key = f"{cfg}_vs_{refname}"
                a = agg.setdefault(key, {"n": 0, "better": 0, "same": 0, "worse": 0, "sumDiffBothWon": 0})
                a["n"] += 1
                sign, diff = cmp_adj(row[cfg], row[refname])
                if diff is not None:
                    a["sumDiffBothWon"] += diff
                a["better" if sign < 0 else "worse" if sign > 0 else "same"] += 1
        out["perFight"].append(row)
    out["aggregate"] = agg
    return out


def main(argv):
    paths, js, manifest = [], None, None
    it = iter(argv)
    for a in it:
        if a == "--json":
            js = next(it)
        elif a == "--manifest":
            with open(next(it), encoding="utf-8") as f:
                manifest = json.load(f)
        else:
            paths.append(a)
    allout = {}
    for p in paths:
        rows = [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
        s = summarize(rows)
        if manifest is not None:
            s["reference"] = reference_compare(rows, manifest)
        allout[p] = s
        print(f"== {p}")
        print(json.dumps(s, ensure_ascii=False, indent=1))
    if js:
        with open(js, "w", encoding="utf-8") as f:
            json.dump(allout, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main(sys.argv[1:])
