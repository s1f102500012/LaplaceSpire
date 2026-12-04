"""漏杀率诊断的汇总（读 --probe-floors 跑出的 leak_probes.jsonl 与各种子的 summary.json）。

    python3 -m laplace.search.leak_report DIR [--out-prefix DIR/leak_report]

产出 <前缀>.json 与 <前缀>.md：
1. 每颗种子每个探测层：候选数、留 / 淘汰（按分 beam_cut、去重 dedup）数、各自续打结局。
2. 漏杀：某层「被淘汰的候选里有续打能通关的」。按探测层所在的幕分开，分三种情况数种子数：
   a. 同层幸存者里也有续打能通关的（淘汰没造成损失）；
   b. 同层幸存者续打都不能通关（真漏杀）；
   c. 束搜索最终没通关、而被淘汰分支续打能通关。
   「被淘汰」= 按分淘汰 + 去重淘汰；另报只算按分淘汰的一版。
3. 同种子同层成对准确率：只取续打结局不同的候选对，看各排序分（混合分、V、S_total、平均 log p、累计 log p）是否把结局好的
   那个排得高；同分记半对。V 两栏：排序用的 V（只剩一格可走时为空）与 v_full（空时用单动作补算的价值头输出）。两版：通关 对 没通关；按塑形回报（rl/ppo.progress_return：到达层、过首领、通关）分高下。按幕分开，带对数。
   混合分只在去重后的候选里有定义（去重淘汰的没有），所以混合分的对数可能少于其它分。
4. 幸存者自己的续打结局 vs 束搜索最终结局：束搜索比「从该层贪心续打（幸存者中任一能通关）」多救回 / 少救回几颗。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys

SCORES = ("mix", "value", "v_full", "s_total", "avg_logp", "cum_logp")
PRUNED = ("beam_cut", "dedup")


def shaped(ro):
    from ..rl.ppo import progress_return
    return round(progress_return(ro.get("floor") or 0, ro.get("act") or 1, bool(ro.get("won"))), 6)


def load(d):
    """→ {(角色, 种子): {"summary": …, "layers": {depth: [候选行…]}}}。DIR 下任意深度的 <模式>/<角色>/<种子>/summary.json 都收
    （一颗种子一个 --out 子目录、多进程并行跑的批次直接给父目录即可）；同一 (角色, 种子) 出现两次报错。"""
    out = {}
    for sp in sorted(glob.glob(os.path.join(d, "**", "summary.json"), recursive=True)):
        sd = os.path.dirname(sp)
        with open(sp) as f:
            s = json.load(f)
        layers = {}
        pp = os.path.join(sd, "leak_probes.jsonl")
        if os.path.exists(pp):
            with open(pp) as f:
                for line in f:
                    r = json.loads(line)
                    layers.setdefault(r["depth"], []).append(r)
        if s.get("seed") is None:
            continue
        k = (s.get("character"), s.get("seed"))
        if k in out:
            raise ValueError(f"种子重复：{k}")
        out[k] = {"summary": s, "layers": dict(sorted(layers.items()))}
    return out


def pair_stats(rows, better):
    """rows：同一层的候选；better(a, b) → +1（a 结局好）/ −1 / 0（不比）。返回 {分: [对, 半对（同分）, 对数]}。"""
    st = {k: [0, 0, 0] for k in SCORES}
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            a, b = rows[i], rows[j]
            c = better(a["rollout"], b["rollout"])
            if c == 0:
                continue
            hi, lo = (a, b) if c > 0 else (b, a)
            for k in SCORES:
                x, y = hi.get(k), lo.get(k)
                if x is None or y is None:
                    continue
                st[k][2] += 1
                if x > y:
                    st[k][0] += 1
                elif x == y:
                    st[k][1] += 1
    return st


def by_win(a, b):
    return (bool(a.get("won")) > bool(b.get("won"))) - (bool(a.get("won")) < bool(b.get("won")))


def by_shaped(a, b):
    x, y = shaped(a), shaped(b)
    return (x > y) - (x < y)


def acc(st):
    c, t, n = st
    return {"n_pairs": n, "correct": c, "ties": t, "acc": round((c + 0.5 * t) / n, 3) if n else None}


def summarize(data):
    seeds, layer_rows = [], []
    leak = {}          # 幕 → 统计
    pairs = {"win": {}, "shaped": {}}
    greedy = {}
    for (ch, seed), s in data.items():
        summ = s["summary"]
        beam_won = bool(summ.get("won"))
        seed_rec = {"character": ch, "seed": seed, "beam_won": beam_won, "beam_floor": summ.get("best_floor"),
                    "beam_solves": summ.get("total_combats_solved"),
                    "probe_solves": (summ.get("leak_probe") or {}).get("probe_solves"),
                    "picked": (summ.get("leak_probe") or {}).get("picked"), "layers": []}
        for depth, rows in s["layers"].items():
            act = rows[0]["act"]
            surv = [r for r in rows if r["keep"] == "survivor"]
            pr = [r for r in rows if r["keep"] in PRUNED]
            prc = [r for r in rows if r["keep"] == "beam_cut"]
            sw = any(r["rollout"].get("won") for r in surv)
            pw = any(r["rollout"].get("won") for r in pr)
            pcw = any(r["rollout"].get("won") for r in prc)
            errs = sum(1 for r in rows if r["rollout"].get("status") == "probe_error")
            L = {"depth": depth, "floor": rows[0]["floor"], "act": act, "tags": rows[0]["probe_tags"], "candidates": len(rows),
                 "kept": len(surv), "beam_cut": len(prc), "dedup": len(pr) - len(prc), "probe_errors": errs,
                 "survivor_wins": sum(1 for r in surv if r["rollout"].get("won")),
                 "pruned_wins": sum(1 for r in pr if r["rollout"].get("won")),
                 "beam_cut_wins": sum(1 for r in prc if r["rollout"].get("won")),
                 "cands": [{"branch_id": r["branch_id"], "keep": r["keep"], "niche": r.get("niche"), "mix": r.get("mix"),
                            "value": r.get("value"), "v_full": r.get("v_full"), "s_total": r.get("s_total"), "avg_logp": r.get("avg_logp"),
                            "won": bool(r["rollout"].get("won")), "status": r["rollout"].get("status"),
                            "end_act": r["rollout"].get("act"), "end_floor": r["rollout"].get("floor"),
                            "death": r["rollout"].get("death_encounter") or r["rollout"].get("death_event"),
                            "probe_solves": r["rollout"].get("probe_solves")} for r in rows]}
            seed_rec["layers"].append(L)
            lk = leak.setdefault(act, {"probed_seeds": set(), "probe_layers": 0, "candidates": 0,
                                       "leak_any": set(), "a": set(), "b": set(), "c": set(),
                                       "cut_leak_any": set(), "cut_a": set(), "cut_b": set(), "cut_c": set()})
            lk["probed_seeds"].add(seed)
            lk["probe_layers"] += 1
            lk["candidates"] += len(rows)
            for flag, pre in ((pw, ""), (pcw, "cut_")):
                if flag:
                    lk[pre + "leak_any"].add(seed)
                    lk[pre + ("a" if sw else "b")].add(seed)
                    if not beam_won:
                        lk[pre + "c"].add(seed)
            for name, fn in (("win", by_win), ("shaped", by_shaped)):
                st = pair_stats(rows, fn)
                tot = pairs[name].setdefault(act, {k: [0, 0, 0] for k in SCORES})
                for k in SCORES:
                    for i in range(3):
                        tot[k][i] += st[k][i]
            g = greedy.setdefault(act, {"layers": 0, "beam_won_survivor_won": 0, "beam_won_no_survivor_won": 0,
                                        "beam_lost_survivor_won": 0, "beam_lost_none": 0, "seeds_beam_rescued": set(),
                                        "seeds_beam_lost_but_survivor_won": set()})
            g["layers"] += 1
            key = ("beam_won_" if beam_won else "beam_lost_") + ("survivor_won" if sw else ("no_survivor_won" if beam_won else "none"))
            g[key] += 1
            if beam_won and not sw:
                g["seeds_beam_rescued"].add(seed)
            if not beam_won and sw:
                g["seeds_beam_lost_but_survivor_won"].add(seed)
            layer_rows.append(L)
        seeds.append(seed_rec)

    def fin(x):
        return {k: (sorted(v) if isinstance(v, set) else v) for k, v in x.items()}

    leak_out = {}
    for act, lk in sorted(leak.items()):
        o = fin(lk)
        for k in ("probed_seeds", "leak_any", "a", "b", "c", "cut_leak_any", "cut_a", "cut_b", "cut_c"):
            o["n_" + k] = len(lk[k])
        leak_out[str(act)] = o
    allacts = {}
    for k in ("leak_any", "a", "b", "c", "cut_leak_any", "cut_a", "cut_b", "cut_c", "probed_seeds"):
        u = set().union(*[lk[k] for lk in leak.values()]) if leak else set()
        allacts["n_" + k] = len(u)
        allacts[k] = sorted(u)
    leak_out["all"] = allacts
    pairs_out = {name: {str(act): {k: acc(v) for k, v in tot.items()} for act, tot in sorted(d.items())} for name, d in pairs.items()}
    for name, d in pairs.items():
        tot = {k: [sum(d[a][k][i] for a in d) for i in range(3)] for k in SCORES}
        pairs_out[name]["all"] = {k: acc(v) for k, v in tot.items()}
    greedy_out = {str(a): fin(g) for a, g in sorted(greedy.items())}
    return {"seeds": seeds, "leak": leak_out, "pairs": pairs_out, "greedy_vs_beam": greedy_out,
            "n_seeds": len(seeds), "n_beam_won": sum(s["beam_won"] for s in seeds),
            "probe_solves_total": sum(s["probe_solves"] or 0 for s in seeds),
            "beam_solves_total": sum(s["beam_solves"] or 0 for s in seeds)}


def render_md(rep, title="漏杀率诊断"):
    L = [f"# {title}", "",
         f"种子 {rep['n_seeds']} 颗，束搜索通关 {rep['n_beam_won']} 颗，束搜索真解场数合计 {rep['beam_solves_total']}；续打真解场数合计 {rep['probe_solves_total']}（不计入束搜索预算）。", "",
         "## 漏杀（按探测层所在的幕；数种子数）", "",
         "淘汰 = 按分淘汰 + 去重淘汰；括号里是只算按分淘汰的数。a = 同层幸存者也有续打能通关的；b = 同层幸存者续打都不能通关（真漏杀）；"
         "c = 束搜索最终没通关而被淘汰分支续打能通关。", "",
         "| 幕 | 探测种子 | 探测层 | 候选 | 有漏杀 | a | b | c |", "|---|---|---|---|---|---|---|---|"]
    for act, o in rep["leak"].items():
        if act == "all":
            continue
        L.append(f"| {act} | {o['n_probed_seeds']} | {o['probe_layers']} | {o['candidates']} | {o['n_leak_any']}（{o['n_cut_leak_any']}） | "
                 f"{o['n_a']}（{o['n_cut_a']}） | {o['n_b']}（{o['n_cut_b']}） | {o['n_c']}（{o['n_cut_c']}） |")
    o = rep["leak"]["all"]
    L.append(f"| 合计（种子去重） | {o['n_probed_seeds']} | | | {o['n_leak_any']}（{o['n_cut_leak_any']}） | {o['n_a']}（{o['n_cut_a']}） | "
             f"{o['n_b']}（{o['n_cut_b']}） | {o['n_c']}（{o['n_cut_c']}） |")
    L += ["", f"b 类种子：{', '.join(o['b']) or '无'}；c 类种子：{', '.join(o['c']) or '无'}", ""]
    for name, desc in (("win", "通关 对 没通关"), ("shaped", "按塑形回报分高下（到达层 / 过首领 / 通关）")):
        L += [f"## 同种子同层成对准确率：{desc}", "", "准确率 = (排对 + 0.5 × 同分) / 对数；括号里是对数。", "",
              "| 幕 | 混合分 | V（排序用） | V（含单动作补算） | S_total | 平均 log p | 累计 log p |", "|---|---|---|---|---|---|---|"]
        for act, d in rep["pairs"][name].items():
            cells = [f"{d[k]['acc'] if d[k]['acc'] is not None else '-'}（{d[k]['n_pairs']}）" for k in SCORES]
            L.append(f"| {'合计' if act == 'all' else act} | " + " | ".join(cells) + " |")
        L.append("")
    L += ["## 幸存者贪心续打 vs 束搜索最终结局（按探测层计）", "",
          "| 幕 | 探测层 | 束通关·幸存者有通关 | 束通关·幸存者全没通关（束多救回） | 束没通关·幸存者有通关 | 都没通关 |", "|---|---|---|---|---|---|"]
    for act, g in rep["greedy_vs_beam"].items():
        L.append(f"| {act} | {g['layers']} | {g['beam_won_survivor_won']} | {g['beam_won_no_survivor_won']} | {g['beam_lost_survivor_won']} | "
                 f"{g['beam_lost_none']} |")
    L += ["", "## 每颗种子每个探测层", ""]
    for s in rep["seeds"]:
        L.append(f"### {s['seed']}（束搜索{'通关' if s['beam_won'] else '没通关，止于第 %s 层' % s['beam_floor']}；探测层 {s['picked']}；"
                 f"束搜索真解 {s['beam_solves']}，续打真解 {s['probe_solves']}）")
        if not s["layers"]:
            L += ["", "（没有探测层）", ""]
            continue
        for Lr in s["layers"]:
            L += ["", f"- 束层 {Lr['depth']}（第 {Lr['act']} 幕第 {Lr['floor']} 层，标签 {Lr['tags']}）：候选 {Lr['candidates']}，留 {Lr['kept']}，"
                      f"按分淘汰 {Lr['beam_cut']}，去重淘汰 {Lr['dedup']}；续打通关：幸存 {Lr['survivor_wins']}、淘汰 {Lr['pruned_wins']}", "",
                  "| 节点 | 去留 | 混合分 | V | V（含补算） | S_total | 平均 log p | 续打结局 |", "|---|---|---|---|---|---|---|---|"]
            for c in Lr["cands"]:
                end = "通关" if c["won"] else f"{c['status']} 第 {c['end_act']} 幕第 {c['end_floor']} 层 {c['death'] or ''}".strip()
                keep = c["keep"] + (f"/{c['niche']}" if c.get("niche") else "")
                L.append(f"| {c['branch_id']} | {keep} | {c['mix']} | {c['value']} | {c.get('v_full')} | {c['s_total']} | {c['avg_logp']} | {end} |")
        L.append("")
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dir")
    ap.add_argument("--out-prefix", default=None, help="缺省 <DIR>/leak_report")
    a = ap.parse_args(argv)
    rep = summarize(load(a.dir))
    pre = a.out_prefix or os.path.join(a.dir, "leak_report")
    with open(pre + ".json", "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    with open(pre + ".md", "w") as f:
        f.write(render_md(rep))
    print(json.dumps({"leak": {k: {kk: v for kk, v in o.items() if kk.startswith("n_")} for k, o in rep["leak"].items()},
                      "pairs_win_all": rep["pairs"]["win"].get("all"), "probe_solves_total": rep["probe_solves_total"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
