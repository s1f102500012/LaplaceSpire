#!/usr/bin/env python3
"""噪声底与实验判定（只用 Python 3 标准库，在工程根目录用 python3 -I 运行）。
做法、数字与规则见 docs/NOISE-FLOOR-2026-12-01.md；入库的噪声底在 tools/noise_floor.json。

子命令
  measure  读噪声底批跑（`batch_bench.py run` 的 <配置>.json，r3 批跑，r0 取 refine.main）。--base 与各扰动
           配置看作同一个「零效应」分布的样本，按扰动族（配置名前缀：b 束宽、s 打平盐、j2- / j5- 排序分扰动）
           算各语料、各轨的噪声尺度，并用全部配置两两配对估计判定规则的误报率；写 JSON、打印摘要。
  judge    读基线与实验的批跑结果，输出每份语料与三份合计的：Δv2、噪声倍数 Δ/σ、逐根配对自助 95% 置信区间、
           截尾合计、好 / 差根数，以及三项准入（或保留集确认）各自是否通过；濒死局看胜场变化是否超出波动。

语料名固定为 community / restored / gatekeeper / neardeath；「三份合计」= 前三份（濒死局只看胜场）。
房间类型取自 corpus/<语料>/reference.json 与 corpus/near-death/*-manifest.json。
批跑带 --refine-turns 3 时同时判 r0（refine.main）与 r3；不带重解时只判 r0。

judge 例：
  python3 -I tools/noise_floor.py judge --set debug \\
      --base community=A/community/base.json --exp community=A/community/exp.json \\
      --base restored=... --exp restored=... --base gatekeeper=... --exp gatekeeper=... \\
      --base neardeath=... --exp neardeath=...
  保留集：--set holdout --kind score（打分 / 权重类）或 --kind structural（去重、剪枝等机理明确的结构性改动）。
"""

import argparse
import itertools
import json
import math
import os
import random
import statistics
import sys

CORPORA = ["community", "restored", "gatekeeper", "neardeath"]
SUM3 = ["community", "restored", "gatekeeper"]
ROOM_KEYS = {"Monster": "normal", "Elite": "elite", "Boss": "boss"}
DEFAULT_FLOOR = "tools/noise_floor.json"
FAMILIES = [("beam", "b"), ("salt", "s"), ("jitter2", "j2-"), ("jitter5", "j5-"), ("jitter", "j")]
# 判定规则的默认数字（measure 写进 JSON 的 rules，judge 读 JSON；这里是缺省值）
DEFAULT_RULES = {
    "debugK": 2.0,          # ① 三份合计 Δ > debugK × σ
    "trimCap": 15.0,        # ② 截尾合计：单根 |Δ| 截顶（分）
    "bootReps": 10000,      # ② 配对自助重采样次数
    "harmK": -1.0,          # 另一条轨 Δ/σ ≤ harmK 视为明显变差，不准入
    "holdoutHarmK": -1.0,   # 结构性改动保留集「不退步」：Δ/σ > holdoutHarmK
    "ndWinMargin": {"r0": 5, "r3": 3},  # 濒死局调试集（44 根）胜场 |Δ| 超过它才算数
}


# ---------------------------------------------------------------- 读数

def room_types():
    out = {}
    for c in SUM3:
        p = f"corpus/{c}/reference.json"
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                ref = json.load(f)
            out[c] = {r["name"]: ROOM_KEYS.get(r.get("roomType"), "normal") for r in ref["roots"]}
    nd = {}
    for m in ("debug", "holdout"):
        p = f"corpus/near-death/{m}-manifest.json"
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                for r in json.load(f)["roots"]:
                    nd[r["name"]] = ROOM_KEYS.get(r.get("roomType"), "normal")
    out["neardeath"] = nd
    return out


def load_run(path):
    """批跑结果 → ({根名: {"r0": (胜, v2 分), "r3": (胜, v2 分) 或 None}}, 出错根名表)。"""
    with open(path, encoding="utf-8") as f:
        res = json.load(f)
    roots, errors = {}, []
    for r in res["roots"]:
        if r.get("error"):
            errors.append(r["name"])
            continue
        fin = (bool(r["won"]), r["metricV2"]["adjustedCenti"] / 100)
        ref = r.get("refine")
        if ref:
            m = ref["main"]
            roots[r["name"]] = {"r0": (bool(m["won"]), m["v2Centi"] / 100), "r3": fin}
        else:
            roots[r["name"]] = {"r0": fin, "r3": None}
    return roots, errors


def tracks_of(*runs):
    return ["r0", "r3"] if all(v["r3"] is not None for run in runs for v in run.values()) else ["r0"]


def sign_test_p(good, bad):
    n = good + bad
    if n == 0:
        return 1.0
    k = min(good, bad)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def sd(xs):
    return statistics.stdev(xs) if len(xs) > 1 else 0.0


def quant(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0.0
    i = (len(xs) - 1) * p
    lo, hi = math.floor(i), math.ceil(i)
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


# ---------------------------------------------------------------- 配对比较（judge 与误报率共用）

def paired(base, exp, roots, t):
    """逐根差值、好 / 差根数、胜场。好坏按（胜负，v2）比。"""
    d = [exp[r][t][1] - base[r][t][1] for r in roots]
    good = sum(1 for r in roots if exp[r][t] > base[r][t])
    bad = sum(1 for r in roots if exp[r][t] < base[r][t])
    return {"d": d, "good": good, "bad": bad,
            "wins": (sum(base[r][t][0] for r in roots), sum(exp[r][t][0] for r in roots))}


def boot_ci(groups, reps, rng):
    """分层配对自助：每组（语料）内对逐根差值有放回重采样，求合计；返回 95% 区间。"""
    groups = [g for g in groups if g]
    if not groups:
        return (0.0, 0.0)
    sums = []
    for _ in range(reps):
        s = 0.0
        for g in groups:
            n = len(g)
            s += sum(g[int(rng.random() * n)] for _ in range(n))
        sums.append(s)
    sums.sort()
    return (sums[int(0.025 * reps)], sums[min(reps - 1, int(0.975 * reps))])


def trimmed(ds, cap):
    return sum(max(-cap, min(cap, x)) for x in ds)


def admit(stats, sigma, rules, rng, reps=None):
    """调试集三项：① Δ > k·σ ② 自助下界 > 0 且截尾合计 > 0 ③ 好 > 差。stats 是 [paired(...)]（各语料）。"""
    ds = [x for s in stats for x in s["d"]]
    total = sum(ds)
    k = total / sigma if sigma else 0.0
    lo, hi = boot_ci([s["d"] for s in stats], reps or rules["bootReps"], rng)
    tr = trimmed(ds, rules["trimCap"])
    good = sum(s["good"] for s in stats)
    bad = sum(s["bad"] for s in stats)
    c1 = k > rules["debugK"]
    c2 = lo > 0 and tr > 0
    c3 = good > bad
    return {"delta": total, "sigma": sigma, "k": k, "ci": (lo, hi), "trimmed": tr, "good": good, "bad": bad,
            "c1": c1, "c2": c2, "c3": c3, "pass": c1 and c2 and c3}


# ---------------------------------------------------------------- measure

def cmd_measure(a):
    rooms = room_types()
    names = [a.base] + a.perturb.split(",")
    floor = {"schema": 2, "base": a.base, "configs": names, "official": a.official,
             "rules": dict(DEFAULT_RULES), "corpora": {}, "sum3": {}, "falsePositive": {}}
    runs_all = {}
    for c in CORPORA:
        d = os.path.join(a.runs, c)
        if not os.path.isdir(d):
            continue
        runs = {}
        have = [n for n in names if os.path.exists(os.path.join(d, f"{n}.json"))]
        if names[0] not in have:
            print(f"!!! {c}: 没有基线 {names[0]}.json，跳过", file=sys.stderr)
            continue
        if len(have) < len(names):
            print(f"{c}: 只有 {len(have)} 个配置（缺 {', '.join(n for n in names if n not in have)}）", file=sys.stderr)
        for n in have:
            runs[n], errs = load_run(os.path.join(d, f"{n}.json"))
            if errs:
                print(f"!!! {c} {n}: {len(errs)} 根出错，跳过：{errs[:5]}", file=sys.stderr)
        common = sorted(set.intersection(*(set(r) for r in runs.values())))
        runs_all[c] = {n: {k: r[k] for k in common} for n, r in runs.items()}
        floor["corpora"][c] = measure_corpus(runs_all[c], have, rooms.get(c, {}))
    if "gatekeeper" not in runs_all and all(c in runs_all for c in ("community", "restored")):
        floor["corpora"]["gatekeeper"] = extrapolate_gatekeeper(floor, rooms)
    if all(c in floor["corpora"] for c in SUM3):
        floor["sum3"] = {t: {"sigma": round(sigma_for(floor, "sum3", t, None), 2)}
                         for t in floor["corpora"]["community"]["tracks"]}
        measured = [c for c in SUM3 if c in runs_all]
        common = [n for n in names if all(n in runs_all[c] for c in measured)]
        floor["falsePositive"] = false_positive(runs_all, common, floor, a.boot_reps, measured)
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(floor, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"已写 {a.output}")
    return 0


def family_members(names, pref):
    return [n for n in names[1:] if n.startswith(pref)]


def measure_corpus(runs, names, rooms):
    base = runs[names[0]]
    roots = sorted(base)
    out = {"nRoots": len(roots), "tracks": {}}
    rng = random.Random(20261201)
    for t in tracks_of(*runs.values()):
        tot = {n: sum(runs[n][r][t][1] for r in roots) for n in names}
        wins = {n: sum(runs[n][r][t][0] for r in roots) for n in names}
        fam = {}
        for f, pref in FAMILIES:
            mem = family_members(names, pref)
            if not mem:
                continue
            cs = [names[0]] + mem
            vals = [tot[n] for n in cs]
            rv = {r: statistics.pvariance([runs[n][r][t][1] for n in cs]) for r in roots}
            mv = statistics.mean(rv.values())
            per_abs, pairs_gb = [], []
            for x, y in itertools.combinations(cs, 2):
                g = sum(1 for r in roots if runs[x][r][t] > runs[y][r][t])
                b = sum(1 for r in roots if runs[x][r][t] < runs[y][r][t])
                pairs_gb.append((g, b))
                per_abs += [abs(runs[x][r][t][1] - runs[y][r][t][1]) for r in roots
                            if runs[x][r][t][1] != runs[y][r][t][1]]
            by_room = {}
            for rk in ("normal", "elite", "boss"):
                rr = [r for r in roots if rooms.get(r, "normal") == rk]
                if rr:
                    tv = [sum(runs[n][r][t][1] for r in rr) for n in cs]
                    by_room[rk] = {"nRoots": len(rr), "sd": round(sd(tv), 2),
                                   "sigmaDelta": round(math.sqrt(2) * sd(tv), 2),
                                   "maxAbsDeltaVsBase": round(max(abs(v - tv[0]) for v in tv[1:]), 2)}
            # 子抽样：大小 m 的根子集上，族内配置合计的标准差（400 次随机子集取均方根）
            sub = {}
            for frac in (0.125, 0.25, 0.5, 1.0):
                m = max(4, round(len(roots) * frac))
                reps = 1 if m >= len(roots) else 400
                acc = []
                for _ in range(reps):
                    pick = roots if m >= len(roots) else rng.sample(roots, m)
                    acc.append(statistics.variance([sum(runs[n][r][t][1] for r in pick) for n in cs]))
                sub[str(min(m, len(roots)))] = round(math.sqrt(statistics.mean(acc)), 2)
            xs = [math.log(int(m)) for m in sub]
            ys = [math.log(v) for v in sub.values() if v > 0]
            alpha = None
            if len(ys) == len(xs) >= 2:
                mx, my = statistics.mean(xs), statistics.mean(ys)
                alpha = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
            fwins = [wins[n] for n in cs]
            gbd = [g - b for g, b in pairs_gb]
            fam[f] = {
                "configs": cs,
                "totals": {n: round(tot[n], 2) for n in cs},
                "sd": round(sd(vals), 2),
                "sigmaDelta": round(math.sqrt(2) * sd(vals), 2),
                "sigmaDeltaFromRoots": round(math.sqrt(2 * mv * len(roots) * len(cs) / (len(cs) - 1)), 2),
                "meanDeltaVsBase": round(statistics.mean(tot[n] - tot[names[0]] for n in mem), 2),
                "maxAbsDeltaVsBase": round(max(abs(tot[n] - tot[names[0]]) for n in mem), 2),
                "maxAbsPairwise": round(max(abs(tot[x] - tot[y]) for x, y in itertools.combinations(cs, 2)), 2),
                "wins": {n: wins[n] for n in cs},
                "winsRange": [min(fwins), max(fwins)],
                "byRoom": by_room,
                "meanRootVar": round(mv * len(cs) / (len(cs) - 1), 4),
                "rootVarByRoom": {rk: [sum(1 for r in roots if rooms.get(r, "normal") == rk),
                                       round(statistics.mean([rv[r] for r in roots if rooms.get(r, "normal") == rk])
                                             * len(cs) / (len(cs) - 1), 4)]
                                  for rk in ("normal", "elite", "boss") if any(rooms.get(r, "normal") == rk for r in roots)},
                "changedPerPair": [round(statistics.mean(g + b for g, b in pairs_gb), 1),
                                   min(g + b for g, b in pairs_gb), max(g + b for g, b in pairs_gb)],
                "goodMinusBad": {"sd": round(sd(gbd), 2), "maxAbs": max(abs(v) for v in gbd)},
                "signTestShareP05": round(sum(sign_test_p(g, b) < 0.05 for g, b in pairs_gb) / len(pairs_gb), 3),
                "absDeltaQuantiles": {k: round(quant(per_abs, p), 2) for k, p in
                                      (("p50", .5), ("p75", .75), ("p90", .9), ("p99", .99), ("max", 1.0))},
                "topVarRoots": [[r, round(v, 1)] for r, v in sorted(rv.items(), key=lambda kv: -kv[1])[:6]],
                "subsample": sub,
                "subsampleAlpha": round(alpha, 3) if alpha is not None else None,
            }
        out["tracks"][t] = {"families": fam}
    return out


def discriminating_share(c):
    """调试集里「参照严格好于 15 万不重解（clone1-r0），或 clone1-r0 输」的根所占比例：搜索还有可改进余地的根。"""
    with open(f"corpus/{c}/reference.json", encoding="utf-8") as f:
        ref = json.load(f)
    dbg = set(ref["split"]["debug"])
    rs = [r for r in ref["roots"] if r["name"] in dbg]
    disc = sum(1 for r in rs if (not r["candidates"]["clone1-r0"]["won"])
               or r["best"]["adjustedFinalHpV2"] - r["candidates"]["clone1-r0"]["adjustedFinalHpV2"] > 1e-9)
    return disc / len(rs), len(rs)


def extrapolate_gatekeeper(floor, rooms):
    """守门语料没有实测时的外推：社区 + 恢复按房间类型合并的每根方差 × 守门调试集的房间构成，
    再乘「有改进余地的根」比例之比（守门 / 社区 + 恢复）。另记不打折的上界。"""
    share_gk, n_gk = discriminating_share("gatekeeper")
    sc, nc = discriminating_share("community")
    sr, nr = discriminating_share("restored")
    share_small = (sc * nc + sr * nr) / (nc + nr)
    ratio = share_gk / share_small
    gk_rooms = {}
    with open("corpus/gatekeeper/reference.json", encoding="utf-8") as f:
        ref = json.load(f)
    dbg = set(ref["split"]["debug"])
    for r in ref["roots"]:
        if r["name"] in dbg:
            rk = ROOM_KEYS.get(r.get("roomType"), "normal")
            gk_rooms[rk] = gk_rooms.get(rk, 0) + 1
    out = {"nRoots": n_gk, "extrapolated": True,
           "method": "社区 + 恢复按房间类型的每根方差 × 守门房间构成 × 有改进余地根比例之比",
           "shareGatekeeper": round(share_gk, 3), "shareSmall": round(share_small, 3), "ratio": round(ratio, 3),
           "rooms": gk_rooms, "tracks": {}}
    for t in floor["corpora"]["community"]["tracks"]:
        fams = {}
        for f in floor["corpora"]["community"]["tracks"][t]["families"]:
            pooled = {}
            for c in ("community", "restored"):
                for rk, (n, v) in floor["corpora"][c]["tracks"][t]["families"][f]["rootVarByRoom"].items():
                    a = pooled.setdefault(rk, [0, 0.0])
                    a[0] += n
                    a[1] += n * v
            per_room = {rk: a[1] / a[0] for rk, a in pooled.items()}
            upper = sum(gk_rooms.get(rk, 0) * per_room.get(rk, 0) for rk in gk_rooms) / n_gk
            fams[f] = {"meanRootVar": round(upper * ratio, 4), "meanRootVarUpper": round(upper, 4),
                       "sigmaDelta": round(math.sqrt(2 * upper * ratio * n_gk), 2),
                       "sigmaDeltaUpper": round(math.sqrt(2 * upper * n_gk), 2)}
        out["tracks"][t] = {"families": fams}
    return out


def false_positive(runs_all, names, floor, reps, corpora):
    """把全部零效应配置两两配对当作「假实验」，按调试集准入规则统计误报率（各项与三项同时）。
    只用实测了的语料（σ 也只按这些语料相加）。"""
    rules = floor["rules"]
    off = floor["official"]
    rng = random.Random(7)
    out = {"corpora": corpora}
    tr = tracks_of(*[runs_all[c][n] for c in corpora for n in names])
    for t in tr:
        sig = math.sqrt(sum(sigma_for(floor, c, t, None, off) ** 2 for c in corpora))
        cnt = {"c1": 0, "c2": 0, "c3": 0, "pass": 0, "n": 0, "kAbsMax": 0.0}
        for x, y in itertools.permutations(names, 2):
            stats = []
            for c in corpora:
                roots = sorted(runs_all[c][x])
                stats.append(paired(runs_all[c][x], runs_all[c][y], roots, t))
            res = admit(stats, sig, rules, rng, reps)
            cnt["n"] += 1
            cnt["kAbsMax"] = max(cnt["kAbsMax"], abs(res["k"]))
            for kk in ("c1", "c2", "c3", "pass"):
                cnt[kk] += int(res[kk])
        out[t] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in cnt.items()}
    return out


# ---------------------------------------------------------------- judge

def sigma_for(floor, c, t, n, family=None):
    """n 根时这份语料、这条轨「一次 A/B」的噪声标准差：2 × 每根方差 × 根数（√n 缩放）。
    n 为 None 时用噪声底本身的根数。三份合计 = 各语料方差相加。"""
    family = family or floor["official"]
    if c == "sum3":
        if n is not None:
            raise ValueError("三份合计请逐语料相加")
        return math.sqrt(sum(sigma_for(floor, cc, t, None, family) ** 2 for cc in SUM3))
    ent = floor["corpora"].get(c)
    if not ent or t not in ent["tracks"]:
        return None
    f = ent["tracks"][t]["families"][family]
    return math.sqrt(2 * f["meanRootVar"] * (n if n is not None else ent["nRoots"]))


def cmd_judge(a):
    with open(a.floor, encoding="utf-8") as f:
        floor = json.load(f)
    rules = {**DEFAULT_RULES, **floor.get("rules", {})}
    if a.trim_cap is not None:
        rules["trimCap"] = a.trim_cap
    fam = a.family or floor["official"]
    base = dict(x.split("=", 1) for x in a.base)
    exp = dict(x.split("=", 1) for x in a.exp)
    rng = random.Random(12345)
    print(f"判定集：{a.set}；噪声族：{fam}；σ = 一次 A/B 的噪声标准差（按根数 √n 缩放）；截尾 ±{rules['trimCap']:g} 分")
    print(f"{'语料':<12}{'轨':<4}{'根':>5}{'Δv2':>10}{'σ':>8}{'Δ/σ':>7}{'自助95%区间':>20}{'截尾':>9}  好/差  胜（基→实）")
    per_track, nd_rows = {}, []
    for c in CORPORA:
        if c not in base or c not in exp:
            continue
        b, _ = load_run(base[c])
        e, _ = load_run(exp[c])
        roots = sorted(set(b) & set(e))
        sub_b = {r: b[r] for r in roots}
        sub_e = {r: e[r] for r in roots}
        for t in tracks_of(sub_b, sub_e):
            st = paired(sub_b, sub_e, roots, t)
            sig = sigma_for(floor, c, t, len(roots), fam) if c in SUM3 else None
            res = admit([st], sig, rules, rng)
            ss = f"{sig:.1f}" if sig else "—"
            ks = f"{res['k']:+.2f}" if sig else "—"
            ext = "*" if floor["corpora"].get(c, {}).get("extrapolated") else " "
            print(f"{c:<11}{ext}{t:<4}{len(roots):>5}{res['delta']:>+10.2f}{ss:>8}{ks:>7}"
                  f"{'[%+.1f, %+.1f]' % res['ci']:>20}{res['trimmed']:>+9.1f}  {res['good']:>2}/{res['bad']:<3} {st['wins'][0]}→{st['wins'][1]}")
            if c in SUM3:
                acc = per_track.setdefault(t, {"stats": [], "var": 0.0, "n": 0, "corpora": 0})
                acc["stats"].append(st)
                acc["var"] += (sig or 0) ** 2
                acc["n"] += len(roots)
                acc["corpora"] += 1
            else:
                nd_rows.append((t, len(roots), st["wins"]))
    results = {}
    for t, acc in per_track.items():
        sig = math.sqrt(acc["var"])
        res = admit(acc["stats"], sig, rules, rng)
        results[t] = res
        label = "三份合计" if acc["corpora"] == 3 else f"{acc['corpora']}份合计"
        print(f"{label:<10}{t:<4}{acc['n']:>5}{res['delta']:>+10.2f}{sig:>8.1f}{res['k']:>+7.2f}"
              f"{'[%+.1f, %+.1f]' % res['ci']:>20}{res['trimmed']:>+9.1f}  {res['good']:>2}/{res['bad']:<3}")
    if any(floor["corpora"].get(c, {}).get("extrapolated") for c in base):
        print("* 该语料的 σ 是外推值（没有实测），见 docs/NOISE-FLOOR-2026-12-01.md")
    print()
    print(verdict_text(a.set, a.kind, results, nd_rows, floor, rules))
    return 0


def nd_text(nd_rows, floor, rules):
    lines = []
    n0 = floor["corpora"].get("neardeath", {}).get("nRoots", 44)
    for t, n, (wb, we) in nd_rows:
        m = rules["ndWinMargin"].get(t, 3)
        if n != n0:
            m = math.ceil(m * math.sqrt(n / n0))
        d = we - wb
        lines.append(f"濒死局 {t}：胜 {wb}→{we}（{d:+d}；|Δ| > {m} 才算数 → {'超出波动' if abs(d) > m else '在波动内'}）")
    return lines


def verdict_text(which, kind, results, nd_rows, floor, rules):
    if not results:
        return "\n".join(["没有三份语料的数据，只给逐语料数字。"] + nd_text(nd_rows, floor, rules))
    yes = lambda v: "过" if v else "不过"
    lines = []
    for t, r in results.items():
        lines.append(f"{t}：① Δ/σ {r['k']:+.2f} > {rules['debugK']:g} {yes(r['c1'])}；② 自助下界 {r['ci'][0]:+.1f} > 0 且截尾 {r['trimmed']:+.1f} > 0 {yes(r['c2'])}；"
                     f"③ 好 {r['good']} > 差 {r['bad']} {yes(r['c3'])} → {'三项全过' if r['pass'] else '未全过'}")
    if which == "debug":
        passed = [t for t, r in results.items() if r["pass"]]
        harm = [t for t, r in results.items() if r["k"] <= rules["harmK"]]
        n0 = floor["corpora"].get("neardeath", {}).get("nRoots", 44)
        for t, n, (wb, we) in nd_rows:
            m = rules["ndWinMargin"].get(t, 3)
            if n != n0:
                m = math.ceil(m * math.sqrt(n / n0))
            if wb - we > m:
                harm.append(f"濒死局 {t}")
        if harm:
            v = f"不准入：{'/'.join(harm)} 明显变差（合计 Δ/σ ≤ {rules['harmK']:g}，或濒死局胜场减少超出波动）"
        elif passed:
            v = f"准入保留集（{'/'.join(passed)} 三项全过，另一条轨未明显变差）；攒批后一起验保留集"
        elif any(r["k"] > rules["debugK"] / 2 for r in results.values()):
            v = "边缘：Δ/σ 过半但三项未全过；不进保留集（有机理理由时可加大语料或复测）"
        else:
            v = "在噪声内：不进保留集"
    else:
        lines.append("（保留集确认的前提：这项改动已在调试集准入；没准入的改动不看保留集）")
        same = all(r["delta"] > 0 for r in results.values())
        trim_ok = all(r["trimmed"] > 0 for r in results.values())
        no_regress = all(r["k"] > rules["holdoutHarmK"] for r in results.values())
        if kind == "score":
            v = ("确认（打分 / 权重类：保留集各轨同向为正且截尾合计 > 0），可默认打开" if same and trim_ok
                 else "不确认（打分 / 权重类要求保留集各轨同向为正且截尾合计 > 0），不默认打开")
        else:
            v = (f"确认（结构性：保留集同向或不退步，各轨 Δ/σ > {rules['holdoutHarmK']:g}），可默认打开" if (same or no_regress)
                 else f"不确认（结构性：有一条轨保留集 Δ/σ ≤ {rules['holdoutHarmK']:g}，退步），不默认打开")
    lines.append("判定：" + v)
    lines += nd_text(nd_rows, floor, rules)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure")
    m.add_argument("--runs", required=True, help="目录，下面每份语料一个子目录，里面是 <配置>.json")
    m.add_argument("--base", default="base")
    m.add_argument("--perturb", required=True, help="逗号分隔的扰动配置名（前缀定族：b / s / j2- / j5-）")
    m.add_argument("--official", default="jitter", help="judge 默认用的噪声族")
    m.add_argument("--boot-reps", type=int, default=400, help="误报率估计里每对的自助次数")
    m.add_argument("-o", "--output", required=True)
    j = sub.add_parser("judge")
    j.add_argument("--floor", default=DEFAULT_FLOOR)
    j.add_argument("--family", help="噪声族（默认取噪声底文件里的 official）")
    j.add_argument("--set", choices=["debug", "holdout"], default="debug")
    j.add_argument("--kind", choices=["score", "structural"], default="score", help="保留集确认用：改动类别")
    j.add_argument("--trim-cap", type=float, help="截尾合计的单根截顶（默认取噪声底文件）")
    j.add_argument("--base", action="append", required=True, help="语料=基线批跑结果.json")
    j.add_argument("--exp", action="append", required=True, help="语料=实验批跑结果.json")
    a = ap.parse_args()
    return cmd_measure(a) if a.cmd == "measure" else cmd_judge(a)


if __name__ == "__main__":
    sys.exit(main())
