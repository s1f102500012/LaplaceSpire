"""束搜索评测臂的只读诊断：估值头改了多少层的幸存者、策略先验换了多少展开候选、预算降档、最终轨迹的拿牌 / 跳过。

    python -m laplace.eval.arm_diag --arm p3all=<目录> --arm orclin=<目录> [...] --out <输出前缀>

每个臂目录下按 **/summary.json 找局（云上布局 <臂>/g*/Standard/DEFECT/<种子>/，本机布局 <臂>/Standard/DEFECT/<种子>/ 都行），
同目录要有 layers.jsonl；(d) 另读 best_trajectory.macro.jsonl。写 <输出前缀>.json 与 <输出前缀>.md。

(a) 估值头臂（层里有 scores.oracle_p / v0_total）：每层把「去重后进入选择的分支」（幸存者 + beam_cut 截掉的）的 total 换回 v0_total，
    用同一个 select_by_niches 与同一组配额重选，比较幸存者集合是否相同。去重不重跑：缺省去重按 (hp, gold, S_total) 取舍，
    S_total 只在 hp、金币都相同时才起作用，忽略不计。只数有 ≥2 个候选、且候选数 > b_cur 的层（可比层）。
    核对：用记录里的 total 按同法重选，528 层里 526 层集合与实际一致（另 2 层是记录分数四舍五入到 4 位后并列，次序打破不同）。
(b) 策略先验臂：summary.policy_prior.changed（各界面「策略换了展开候选 / 次序」的决策点数）与 calls / fails；另从各层所有分支的
    room_decisions 数卡牌奖励决策点：候选里有「跳过」的个数、「跳过」实际被走成一个叶子的个数（同一决策点按 (房间任务, 步) 去重）。
    这部分对所有臂都算（对照臂的「跳过」候选来自牌值前 K + 跳过）。
(c) 首次进入第 1 / 第 2 档降档的深度分布、最终一层的 b_cur。
(d) 最终轨迹里卡牌奖励的拿 / 跳过次数，按「首次降档那一层对应的楼层」之前 / 之后分。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
from collections import Counter, defaultdict


class _N:
    __slots__ = ("scores", "order", "branch_id", "niche", "prune_reason")

    def __init__(self, rec, total_key):
        sc = dict(rec.get("scores") or {})
        sc["total"] = sc.get(total_key, sc.get("total"))
        self.scores = sc
        d, i, k = (int(x) for x in rec["branch_id"].split("-")[:3])
        self.order = (i, k)
        self.branch_id = rec["branch_id"]
        self.niche = None
        self.prune_reason = None


def _jsonl(p):
    with open(p) as f:
        return [json.loads(l) for l in f if l.strip()]


def _is_skip(key):
    return isinstance(key, str) and key.startswith("card_reward:") and "skip" in key.lower()


def diag_run(run_dir):
    from ..search.scoring import select_by_niches

    s = json.load(open(os.path.join(run_dir, "summary.json")))
    layers = _jsonl(os.path.join(run_dir, "layers.jsonl"))
    out = {"seed": s.get("seed"), "won": bool(s.get("won")), "best_floor": s.get("best_floor"),
           "degrade": {e["stage"]: e["depth"] for e in s.get("degrade_events") or []},
           "final_b_cur": layers[-1].get("b_cur") if layers else None, "policy_prior": s.get("policy_prior")}
    # (a)
    a = defaultdict(lambda: [0, 0])          # 幕 → [可比层, 幸存者集合不同的层]
    has_oracle = False
    for L in layers:
        cand = list(L.get("survivors") or []) + [n for n in L.get("pruned") or [] if n.get("prune_reason") == "beam_cut"]
        if not cand or not all("oracle_p" in (n.get("scores") or {}) for n in cand):
            continue
        has_oracle = True
        if len(cand) < 2 or len(cand) <= L["b_cur"]:
            continue
        surv, _ = select_by_niches([_N(n, "v0_total") for n in cand], L["b_cur"], L["quotas"])
        act = L.get("act") or 0
        a[act][0] += 1
        a[act][1] += int({n.branch_id for n in surv} != {n["branch_id"] for n in L["survivors"]})
    out["oracle_layers"] = {str(k): v for k, v in sorted(a.items())} if has_oracle else None
    # (b) 卡牌奖励的「跳过」：候选里有 / 实际走成叶子
    dp = {}                                  # (房间任务, 步) → [幕, 候选含跳过, 跳过被走成叶子, 是否在降档后]
    for L in layers:
        for n in list(L.get("survivors") or []) + list(L.get("pruned") or []) + list(L.get("won") or []):
            task = "-".join(n["branch_id"].split("-")[:2])
            for rd in n.get("room_decisions") or []:
                if rd.get("screen") != "card_reward":
                    continue
                k = (task, rd.get("step"))
                e = dp.setdefault(k, [L.get("act") or 0, any(_is_skip(c) for c in rd.get("candidates") or []), False,
                                      L.get("stage", 0) > 0])
                if rd.get("mode") in ("first", "replayed") and _is_skip(rd.get("chosen_candidate")):
                    e[2] = True
    b = defaultdict(lambda: Counter())
    for act, has_skip, took, post in dp.values():
        c = b[act]
        c["card_reward_forks"] += 1
        c["skip_in_candidates"] += int(has_skip)
        c["skip_expanded"] += int(took)
    out["card_reward_forks"] = {str(k): dict(v) for k, v in sorted(b.items())}
    # (d) 最终轨迹拿 / 跳过，按首次降档楼层分
    first = min(out["degrade"].values()) if out["degrade"] else None
    by_depth = {L["depth"]: L.get("floor") for L in layers}
    cut_floor = by_depth.get(first) if first is not None else None
    d = Counter()
    tp = os.path.join(run_dir, "best_trajectory.macro.jsonl")
    if os.path.exists(tp):
        for r in _jsonl(tp):
            if r.get("kind") != "step" or r.get("screen") != "card_reward":
                continue
            key = (r.get("action") or {}).get("key") if isinstance(r.get("action"), dict) else r.get("action")
            if not isinstance(key, str) or not key.startswith("card_reward:"):
                continue
            seg = "post" if cut_floor is not None and (r.get("floor") or 0) >= cut_floor else "pre"
            kind = "skip" if _is_skip(key) else ("take" if ":pick:" in key else "other")
            d[f"{seg}_{kind}"] += 1
    out["final_card_reward"] = dict(d)
    return out


def summarize(runs):
    res = {"runs": len(runs), "wins": sum(r["won"] for r in runs)}
    # (a)
    oa = defaultdict(lambda: [0, 0])
    any_or = False
    for r in runs:
        if r["oracle_layers"] is not None:
            any_or = True
            for act, (n, ch) in r["oracle_layers"].items():
                oa[act][0] += n
                oa[act][1] += ch
    res["a_oracle_changed_layers"] = ({act: {"comparable": n, "changed": ch, "frac": round(ch / n, 4) if n else None}
                                       for act, (n, ch) in sorted(oa.items())} if any_or else None)
    # (b)
    pp = [r["policy_prior"] for r in runs if r.get("policy_prior")]
    if pp:
        ch = Counter()
        for p in pp:
            ch.update((p.get("stats") or p).get("changed") or {})
        res["b_policy_prior"] = {"runs": len(pp), "calls": sum((p.get("stats") or p).get("calls", 0) for p in pp),
                                 "fails": sum((p.get("stats") or p).get("fails", 0) for p in pp), "changed": dict(sorted(ch.items()))}
    else:
        res["b_policy_prior"] = None
    cf = defaultdict(Counter)
    for r in runs:
        for act, c in r["card_reward_forks"].items():
            cf[act].update(c)
    res["b_card_reward_forks"] = {act: dict(c) for act, c in sorted(cf.items())}
    # (c)
    c = {}
    for st in (1, 2):
        ds = [r["degrade"][st] for r in runs if st in r["degrade"]]
        c[f"stage{st}"] = {"runs": len(ds), "median_depth": statistics.median(ds) if ds else None,
                           "p25": statistics.quantiles(ds, n=4)[0] if len(ds) >= 2 else None,
                           "p75": statistics.quantiles(ds, n=4)[2] if len(ds) >= 2 else None}
    c["final_b_cur"] = dict(Counter(str(r["final_b_cur"]) for r in runs))
    res["c_degrade"] = c
    # (d)
    d = Counter()
    for r in runs:
        d.update(r["final_card_reward"])
    res["d_final_card_reward"] = dict(sorted(d.items()))
    return res


def to_md(arms):
    lines = []
    for name, s in arms.items():
        lines.append(f"## {name}（{s['runs']} 局，通关 {s['wins']}）")
        a = s["a_oracle_changed_layers"]
        if a:
            lines.append("(a) 估值头改变幸存者集合的层（可比层 / 改变 / 比例）：" +
                         "；".join(f"act{k} {v['comparable']} / {v['changed']} / {v['frac']}" for k, v in a.items()))
        b = s["b_policy_prior"]
        if b:
            lines.append(f"(b) 策略先验：调用 {b['calls']}，失败 {b['fails']}，换了候选的决策点 {json.dumps(b['changed'], ensure_ascii=False)}")
        lines.append("(b) 卡牌奖励分叉点（分叉点 / 候选含跳过 / 跳过走成叶子）：" +
                     "；".join(f"act{k} {v.get('card_reward_forks', 0)} / {v.get('skip_in_candidates', 0)} / {v.get('skip_expanded', 0)}"
                              for k, v in s["b_card_reward_forks"].items()))
        c = s["c_degrade"]
        lines.append(f"(c) 降档：第 1 档 {c['stage1']['runs']} 局（中位深度 {c['stage1']['median_depth']}），"
                     f"第 2 档 {c['stage2']['runs']} 局（中位 {c['stage2']['median_depth']}）；最终 b_cur {c['final_b_cur']}")
        d = s["d_final_card_reward"]
        lines.append(f"(d) 最终轨迹卡牌奖励：降档前 拿 {d.get('pre_take', 0)} / 跳过 {d.get('pre_skip', 0)}，"
                     f"降档后 拿 {d.get('post_take', 0)} / 跳过 {d.get('post_skip', 0)}")
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--arm", action="append", required=True, help="名字=臂输出目录[,目录…]（可多次）")
    ap.add_argument("--out", required=True, help="输出前缀（写 .json 与 .md）")
    a = ap.parse_args(argv)
    arms = {}
    for spec in a.arm:
        name, ds = spec.split("=", 1)
        runs = []
        sps = sorted({sp for d in ds.split(",") for sp in glob.glob(os.path.join(d, "**", "summary.json"), recursive=True)})
        for sp in sps:
            rd = os.path.dirname(sp)
            if os.path.exists(os.path.join(rd, "layers.jsonl")):
                runs.append(diag_run(rd))
        arms[name] = summarize(runs)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
    with open(a.out + ".json", "w") as f:
        json.dump(arms, f, ensure_ascii=False, indent=1)
    md = to_md(arms)
    with open(a.out + ".md", "w") as f:
        f.write(md)
    print(md)


if __name__ == "__main__":
    main()
