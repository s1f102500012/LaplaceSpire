"""整局束搜索的命令行（规格第 1、5 节）。在 python/ 目录下运行：

python3 -m laplace.search.cli run --out ../target/macro-beam/b4 --runs IRONCLAD:BEAM-IRONCLAD-01,SILENT:BEAM-SILENT-01 \\
    [--beam 4] [--workers 3] [--mode Standard] [--ascension 10] [--max-combats N]
    [--rest-heal-below 0.85] [--relic-coef 1.6] [--deck-coef 1.5] [--surv-coef 1.0] [--dedup-by-total]
    [--card-fork-top 2] [--card-fork-keep-skip] [--enchant-bonus 1.0]
    [--card-prior FILE[@act2]] [--card-prior-weight 1] [--relic-prior FILE] [--relic-prior-weight 1] [--rarity-fix] [--stage2-keep-scale]
    [--shop-mode legacy|remove-then-buy|three-way] [--shop-remove-then-buy]
    [--card-bonus FILE [--card-bonus-weight 1]] [--scout-route W [--scout-thr 3.5 --scout-lambda 0.02 --scout-cap 2 --scout-agg blend --scout-gamma 0.85 --scout-per-cand 3 --scout-max-routes 10]]
    [--policy-prior PREFIX [--policy-topk 2]] [--scout-lock-width] [--scout-loss-gamma G] [--rest-heal-mid X] [--rest-heal-preboss Y]
    [--oracle EXPORT.npz --oracle-mode lin|full --oracle-blend 1.0]       # 局外估值头排序（缺省关；见 search/oracle.py）
    [--policy-actor CKPT_DIR|PREFIX [--no-fork] [--policy-gate 0.20 --policy-kmax 2 --policy-gate-act3 0.30 --policy-gate-ratio R]
     [--policy-rank --value-mix 0.5 --logp-coef 0.25 --parent-cap 2]] [--budget-by-act] [--only-failed-from DIR]
    [--probe-floors 8,24,40]                                               # 漏杀率诊断（缺省关；见 search/leak_probe.py）
                                                                           # 策略头接进束搜索（缺省全关；见 search/policy_actor.py）
python3 -m laplace.search.cli compare DIR_A DIR_B        # 确定性核对：逐层记录、摘要（去掉耗时）、最终轨迹动作键逐字比较
python3 -m laplace.search.cli report --beam DIR... [--heur DIR] [--common]   # 汇总表

一批运行全部在 guard.Guard 里（拉起前查游戏进程、前后比对存档 / mods / 模组用户目录并打印）；W 个外壳进程在这层保护之内。
"""
import argparse
import glob
import json
import os
import sys
import time

from ..host_client import guard
from ..host_client.client import Shell
from .beam import BeamConfig, ShellPool, run_seed
from .expand import CARD_FORK_TOP, REST_HEAL_BELOW
from .scoring import DECK_COEF, ENCHANT_BONUS, RELIC_COEF, SURV_COEF


def load_catalog(out):
    path = os.path.join(out, "catalog.json")
    if not os.path.exists(path):
        with Shell(os.path.join(out, "catalog.stderr.log")) as sh:
            sh.call("catalog", out=path + ".tmp")
        os.replace(path + ".tmp", path)
    with open(path) as f:
        return json.load(f)


def cmd_run(a):
    from .leak_probe import parse_floors
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    runs = [tuple(x.split(":", 1)) for x in a.runs.split(",") if x]
    cfg = BeamConfig(beam_width=a.beam, max_combats=a.max_combats, workers=a.workers, spec_exact=not a.no_spec_exact,
                     rest_heal_below=a.rest_heal_below, relic_coef=a.relic_coef, deck_coef=a.deck_coef,
                     surv_coef=a.surv_coef, dedup_by_total=a.dedup_by_total, card_fork_top=a.card_fork_top,
                     enchant_bonus=a.enchant_bonus, card_fork_keep_skip=a.card_fork_keep_skip,
                     oracle=a.oracle, oracle_mode=a.oracle_mode, oracle_blend=a.oracle_blend,
                     card_prior=a.card_prior, card_prior_weight=a.card_prior_weight, relic_prior=a.relic_prior,
                     relic_prior_weight=a.relic_prior_weight, rarity_fix=a.rarity_fix, stage2_keep_scale=a.stage2_keep_scale,
                     shop_mode="remove-then-buy" if a.shop_remove_then_buy and a.shop_mode == "legacy" else a.shop_mode,
                     card_bonus=a.card_bonus, card_bonus_weight=a.card_bonus_weight, scout_route=a.scout_route,
                     scout_thr=a.scout_thr, scout_lambda=a.scout_lambda, scout_per_cand=a.scout_per_cand,
                     scout_max_routes=a.scout_max_routes, scout_cap=a.scout_cap, scout_agg=a.scout_agg, scout_gamma=a.scout_gamma,
                     rest_heal_mid=a.rest_heal_mid, rest_heal_preboss=a.rest_heal_preboss,
                     scout_lock_width=a.scout_lock_width, scout_loss_gamma=a.scout_loss_gamma,
                     policy_prior=a.policy_prior, policy_topk=a.policy_topk,
                     policy_actor=a.policy_actor, no_fork=a.no_fork, policy_gate=a.policy_gate, policy_kmax=a.policy_kmax,
                     policy_gate_act3=a.policy_gate_act3, policy_gate_ratio=a.policy_gate_ratio, policy_rank=a.policy_rank,
                     value_mix=a.value_mix, logp_coef=a.logp_coef, parent_cap=a.parent_cap, budget_by_act=a.budget_by_act,
                     probe_floors=parse_floors(a.probe_floors))
    if a.only_failed_from:
        runs = [r for r in runs if r not in won_runs(a.only_failed_from)]
        print(json.dumps({"only_failed_from": os.path.basename(os.path.normpath(a.only_failed_from)), "runs": len(runs)},
                         ensure_ascii=False), flush=True)
    t0 = time.time()
    rows = []
    with guard.Guard(f"macro-beam {out}") as g:
        cat = load_catalog(out)
        pool = ShellPool(a.workers, out)
        every = getattr(a, "recycle_shells_every", 0) or 0
        done = 0
        try:
            for ch, seed in runs:
                if every and done and done % every == 0:
                    pool.recycle()  # 每跑完 N 局把这一批的外壳全部关掉，下一局用新进程

                if os.path.exists(os.path.join(out, "STOP")):
                    # 在 OUT 下建一个 STOP 文件就在下一颗种子之前停（存档比对照常做）
                    print("STOP 文件：停止", flush=True)
                    break
                try:
                    s = run_seed(pool, cat, ch, seed, a.mode, a.ascension, cfg, out)
                except Exception as e:
                    import traceback
                    s = {"character": ch, "seed": seed, "crash": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-3000:]}
                rows.append(s)
                done += 1
                brief = {k: s.get(k) for k in ("character", "seed", "won", "best_act", "best_floor", "total_combats_solved",
                                               "cache_hits", "degrade_stage", "crash")}
                brief["wall_s"] = round((s.get("timing") or {}).get("wall_ms", 0) / 1000, 1)
                print(json.dumps(brief, ensure_ascii=False), flush=True)
                with open(os.path.join(out, "runs.jsonl"), "a") as f:
                    f.write(json.dumps(s, ensure_ascii=False) + "\n")
        finally:
            pool.close()
    batch = {"runs": len(rows), "wall_s": round(time.time() - t0, 1), "guard_ok": g.ok, "guard": g.report,
             "beam": a.beam, "workers": a.workers, "mode": a.mode, "ascension": a.ascension}
    if every:
        batch["recycle_shells_every"] = every
    if cfg.knobs():
        batch["knobs"] = cfg.knobs()
    with open(os.path.join(out, "batch-summary.json"), "w") as f:
        json.dump(batch, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in batch.items() if k != "guard"}, ensure_ascii=False))
    return 0 if g.ok else 99


def won_runs(d):
    """另一批运行（runs.jsonl）里已通关的 (角色, 种子)。"""
    out = set()
    p = os.path.join(d, "runs.jsonl")
    if os.path.exists(p):
        for line in open(p):
            r = json.loads(line)
            if r.get("won"):
                out.add((r.get("character"), r.get("seed")))
    return out


def _norm_summary(p):
    s = json.load(open(p))
    s.pop("timing", None)
    return s


def _traj_actions(p):
    if not os.path.exists(p):
        return None
    acts = []
    for line in open(p):
        r = json.loads(line)
        if r.get("kind") == "step" or "action" in r:
            acts.append(r.get("action"))
    return acts


def cmd_compare(a):
    """逐颗种子比较两次运行：layers.jsonl 逐字、summary.json（去掉 timing）、最终轨迹的动作键序列。"""
    ok = True
    seeds = sorted(os.path.relpath(os.path.dirname(p), a.a) for p in glob.glob(os.path.join(a.a, "*", "*", "*", "summary.json")))
    for s in seeds:
        pa, pb = os.path.join(a.a, s), os.path.join(a.b, s)
        res = {"seed": s}
        la = open(os.path.join(pa, "layers.jsonl")).read() if os.path.exists(os.path.join(pa, "layers.jsonl")) else None
        lb = open(os.path.join(pb, "layers.jsonl")).read() if os.path.exists(os.path.join(pb, "layers.jsonl")) else None
        res["layers_identical"] = la is not None and la == lb
        if not res["layers_identical"] and la and lb:
            for i, (x, y) in enumerate(zip(la.splitlines(), lb.splitlines())):
                if x != y:
                    res["first_diff_layer"] = i
                    break
        try:
            res["summary_identical"] = _norm_summary(os.path.join(pa, "summary.json")) == _norm_summary(os.path.join(pb, "summary.json"))
        except FileNotFoundError:
            res["summary_identical"] = False
        ta = _traj_actions(os.path.join(pa, "best_trajectory.macro.jsonl"))
        tb = _traj_actions(os.path.join(pb, "best_trajectory.macro.jsonl"))
        res["trajectory_identical"] = ta is not None and ta == tb
        res["trajectory_steps"] = len(ta or [])
        ok &= res["layers_identical"] and res["summary_identical"] and res["trajectory_identical"]
        print(json.dumps(res, ensure_ascii=False))
    print(json.dumps({"seeds": len(seeds), "all_identical": ok}, ensure_ascii=False))
    return 0 if ok else 1


def _beam_rows(d):
    rows = []
    for l in open(os.path.join(d, "runs.jsonl")):
        r = json.loads(l)
        if r.get("crash"):
            rows.append({"character": r["character"], "seed": r["seed"], "crash": r["crash"]})
            continue
        dth = r.get("death") or {}
        rows.append({"character": r["character"], "seed": r["seed"], "won": r["won"], "act": r.get("best_act"),
                     "floor": r.get("best_floor"), "death": None if r["won"] else (dth.get("encounter") or dth.get("event") or r.get("final_status")),
                     "death_kind": None if r["won"] else (dth.get("room_type") or r.get("final_status")),
                     "solves": r.get("total_combats_solved"), "hits": r.get("cache_hits"), "rejected": r.get("cache_rejected"),
                     "stage": r.get("degrade_stage"), "wall_s": (r.get("timing") or {}).get("wall_ms", 0) / 1000,
                     "combats_true": r.get("combats_true"), "ts_ok": r.get("terminal_summary_ok"),
                     "replay_ok": (r.get("trajectory_replay") or {}).get("ok"), "task_errors": len(r.get("task_errors") or [])})
    return rows


def _heur_rows(d):
    b = json.load(open(os.path.join(d, "batch-summary.json")))
    rows = []
    for r in b["runs"]:
        rows.append({"character": r["character"], "seed": r["seed"], "policy": r.get("policy"), "won": r.get("won"), "act": r.get("act"),
                     "floor": r.get("floor"), "death": None if r.get("won") else r.get("death"),
                     "death_kind": None if r.get("won") else r.get("death_room_type"), "wall_s": r.get("wall_s"),
                     "solves": r.get("combats"), "mismatch": r.get("mismatch_combats"), "error": r.get("error") or r.get("crash")})
    return rows


def summarize(rows, label, seeds=None):
    if seeds is not None:
        rows = [r for r in rows if (r["character"], r["seed"]) in seeds]
    rows = [r for r in rows if not r.get("crash")]
    n = len(rows)
    if not n:
        return {"label": label, "n": 0}
    import collections
    out = {"label": label, "n": n, "won": sum(bool(r["won"]) for r in rows),
           "win_rate": round(sum(bool(r["won"]) for r in rows) / n, 3),
           "act3_rate": round(sum((r.get("act") or 0) >= 3 for r in rows) / n, 3),
           "mean_floor": round(sum(r.get("floor") or 0 for r in rows) / n, 1),
           "deaths_by_act": dict(sorted(collections.Counter(r.get("act") for r in rows if not r["won"]).items())),
           "death_kind": dict(collections.Counter(r.get("death_kind") for r in rows if not r["won"]).most_common()),
           "mean_wall_s": round(sum(r.get("wall_s") or 0 for r in rows) / n, 1),
           "mean_solves": round(sum(r.get("solves") or 0 for r in rows) / n, 1)}
    if "hits" in rows[0]:
        tot = sum((r.get("solves") or 0) + (r.get("hits") or 0) for r in rows)
        out.update(cache_hit_rate=round(sum(r.get("hits") or 0 for r in rows) / tot, 3) if tot else None,
                   degraded={s: sum(1 for r in rows if r.get("stage") == s) for s in (1, 2, 3)},
                   terminal_summary_rate=round(sum(r.get("ts_ok") or 0 for r in rows) / max(1, sum(r.get("combats_true") or 0 for r in rows)), 4),
                   replay_ok=sum(bool(r.get("replay_ok")) for r in rows), task_errors=sum(r.get("task_errors") or 0 for r in rows),
                   max_wall_s=round(max(r.get("wall_s") or 0 for r in rows), 1))
    return out


def cmd_report(a):
    """--beam DIR（可多个）与 --heur DIR（启发式 runner 的输出，四种策略在同一批里）；--seeds-from DIR 只统计与它同一批种子。"""
    seeds = None
    if a.common:
        sets = [{(r["character"], r["seed"]) for r in _beam_rows(d)} for d in a.beam]
        seeds = set.intersection(*sets) if sets else None
    res = []
    for d in a.beam:
        res.append(summarize(_beam_rows(d), os.path.basename(os.path.normpath(d)), seeds))
    for d in a.heur or []:
        rows = _heur_rows(d)
        for p in sorted({r["policy"] for r in rows}):
            res.append(summarize([r for r in rows if r["policy"] == p], p, seeds))
    for r in res:
        print(json.dumps(r, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run")
    r.add_argument("--out", required=True)
    r.add_argument("--runs", required=True, help="角色:种子,...")
    r.add_argument("--beam", type=int, default=4)
    r.add_argument("--workers", type=int, default=3)
    r.add_argument("--mode", default="Standard")
    r.add_argument("--ascension", type=int, default=10)
    r.add_argument("--max-combats", type=int, default=None)
    r.add_argument("--recycle-shells-every", type=int, default=0,
                   help="每跑完 N 局把这一批的外壳全部关掉重开（缺省 0 = 不换；长驻外壳内存会涨）")
    r.add_argument("--no-spec-exact", action="store_true", help="启用实现者对规格的修正（见 docs/plan/macro-beam-v0-results.md）")
    r.add_argument("--rest-heal-below", type=float, default=REST_HEAL_BELOW,
                   help=f"休息处生命比例低于它才把回血放进分叉候选（缺省 {REST_HEAL_BELOW}）；取非缺省值时，"
                        "不低于它且可锻造、又没形成分叉的休息处直接锻造（不交给启发式）")
    r.add_argument("--relic-coef", type=float, default=RELIC_COEF, help=f"规模分里遗物分的系数（缺省 {RELIC_COEF}）")
    r.add_argument("--deck-coef", type=float, default=DECK_COEF, help=f"规模分里牌组分的系数（缺省 {DECK_COEF}）")
    r.add_argument("--surv-coef", type=float, default=SURV_COEF,
                   help=f"生存分进总分时的整体乘数（缺省 {SURV_COEF}；按生存分排的小生境名额不受影响）")
    r.add_argument("--dedup-by-total", action="store_true",
                   help="去重同组保留哪条：改为先总分、再生命、再金币（缺省先生命、再金币、最后总分）")
    r.add_argument("--card-fork-top", type=int, default=CARD_FORK_TOP,
                   help=f"卡牌奖励处按 card_val 取前几张牌进分叉候选（缺省 {CARD_FORK_TOP}；「跳过」照旧排在后面，受房内叶子上限约束）")
    r.add_argument("--card-fork-keep-skip", action="store_true",
                   help="卡牌奖励分叉的候选 [牌1..牌K, 跳过] 全部展开：只对这一处把房内叶子上限临时放到 max(原上限, K+1)")
    r.add_argument("--card-prior", default=None,
                   help="单卡经验先验（laplace.train.fit_prior 的输出；FILE 或 FILE@act2|act3|combined，缺省 combined）")
    r.add_argument("--card-prior-weight", type=float, default=1.0, help="card_val += w × 20 × 收缩增量（缺省 1.0）")
    r.add_argument("--relic-prior", default=None, help="遗物经验先验（同上的文件格式）")
    r.add_argument("--relic-prior-weight", type=float, default=1.0, help="遗物分 += w × 100 × 收缩增量（缺省 1.0）")
    r.add_argument("--card-bonus", default=None,
                   help="{牌 id: 加分} 的 JSON（如 laplace/search/data/card_bonus_cold4.json），加在 card_val 上（与经验先验并列）")
    r.add_argument("--card-bonus-weight", type=float, default=1.0, help="--card-bonus 加分的倍数（缺省 1）")
    r.add_argument("--scout-route", type=float, default=0.0,
                   help="选路侦察加分的权重 W（缺省 0 = 关）；用到外壳的 debug_win_combat（见 search/scout_route.py）")
    r.add_argument("--scout-thr", type=float, default=3.5, help="侦察：选牌奖励最高 card_val 超过这个门槛的部分计分（缺省 3.5）")
    r.add_argument("--scout-lambda", type=float, default=0.02, help="侦察：期望战损的系数 λ（缺省 0.02 / 点生命）")
    r.add_argument("--scout-cap", type=float, default=2.0, help="侦察：单次选牌的超额封顶（缺省 2.0；0 = 不封顶）")
    r.add_argument("--scout-agg", default="blend", choices=["max", "mean", "blend"],
                   help="侦察：经过同一候选格的几条路线怎么合（缺省 blend = 0.5 最好 + 0.5 平均）")
    r.add_argument("--scout-gamma", type=float, default=0.85, help="侦察：离当前格 k 步的选牌得分乘 gamma^k（缺省 0.85；战损不衰减）")
    r.add_argument("--policy-prior", default=None,
                   help="策略头导出前缀（<前缀>.npz/.json，纯 NumPy 推理）当束搜索先验：卡牌奖励按策略概率取前 K、休息处 / 事件按概率排序、"
                        "地图第一名取概率最高的格（缺省关）")
    r.add_argument("--policy-topk", type=int, default=2, help="--policy-prior：卡牌奖励展开策略概率前 K 个（含跳过，缺省 2）")
    r.add_argument("--scout-lock-width", action="store_true",
                   help="侦察只换格不多展开：重排后先按 rank_map_options 的房型去重规则取格，再截断到原来要展开的格数")
    r.add_argument("--scout-loss-gamma", type=float, default=None,
                   help="侦察：期望战损也按 gamma^k 衰减（缺省不给 = 战损不衰减）")
    r.add_argument("--rest-heal-mid", type=float, default=None, help="幕中篝火的回血门槛（给了就覆盖 --rest-heal-below）")
    r.add_argument("--rest-heal-preboss", type=float, default=None, help="离本幕首领不超过 2 层的篝火的回血门槛（给了就覆盖 --rest-heal-below）")
    r.add_argument("--scout-per-cand", type=int, default=3, help="侦察：每个候选格最多几条路线（缺省 3）")
    r.add_argument("--scout-max-routes", type=int, default=10, help="侦察：每个决策点最多几条路线（缺省 10）")
    r.add_argument("--shop-mode", default="legacy", choices=["legacy", "remove-then-buy", "three-way"],
                   help="商店宏策略：legacy = 只买 / 删一张就走（缺省）；remove-then-buy = 删一张后继续买；three-way = 再加一条先买后删")
    r.add_argument("--shop-remove-then-buy", action="store_true", help="等于 --shop-mode remove-then-buy")
    r.add_argument("--rarity-fix", action="store_true", help="card_val 的稀有度表补上先古 3.0 / 事件 2.0")
    r.add_argument("--stage2-keep-scale", action="store_true", help="降级 2 档时留总分与成长分各 1（缺省总分与生存分）")
    r.add_argument("--enchant-bonus", type=float, default=ENCHANT_BONUS,
                   help=f"card_val 里带附魔的牌的加分（缺省 {ENCHANT_BONUS}；同时影响卡牌奖励排序与牌组分）")
    r.add_argument("--oracle", default=None,
                   help="局外估值头导出文件（export_macro_oracle 写的 .npz，同名 .json 放一起）；缺省不加载模型")
    r.add_argument("--oracle-mode", default="lin", choices=["lin", "full"], help="lin = 只用线性项（含遥测）；full = 线性项 + 残差")
    r.add_argument("--oracle-blend", type=float, default=1.0,
                   help="排序总分 = (1−w)·本层最小-最大归一化的 S_total + w·模型通关概率；1 = 完全替换（缺省）")
    r.add_argument("--policy-actor", default=None,
                   help="策略头检查点目录（含 policy.npz）或导出前缀：策略界面（含商店）的缺省动作取策略概率最高的动作，"
                        "其余界面走策略自带的 Balanced 底座（缺省关；见 search/policy_actor.py）")
    r.add_argument("--no-fork", action="store_true", help="不分叉：地图每节点只走 1 格、房内 1 个叶子、卡牌奖励不分叉")
    r.add_argument("--policy-gate", type=float, default=None,
                   help="--policy-actor：分叉候选换成「概率最高的动作 + 其余 p ≥ 门槛的动作，取前 kmax 个」（缺省关；建议 0.20）")
    r.add_argument("--policy-kmax", type=int, default=2, help="--policy-gate：每个分叉点最多几个候选（缺省 2）")
    r.add_argument("--policy-gate-act3", type=float, default=0.30, help="--policy-gate：第三幕起的门槛（缺省 0.30）")
    r.add_argument("--policy-gate-ratio", type=float, default=None, help="--policy-gate：另要求 p ≥ R·p_max（缺省不启用）")
    r.add_argument("--policy-rank", action="store_true",
                   help="--policy-actor：同层留存换成累计 log p 保送 1 席 + 混合分 w·z(V)+(1−w)·z(S_total)+c·z(平均 log p) + 同父上限")
    r.add_argument("--value-mix", type=float, default=0.5, help="--policy-rank：混合分里价值头的权重 w（缺省 0.5）")
    r.add_argument("--logp-coef", type=float, default=0.25, help="--policy-rank：平均每步 log p 的系数 c（缺省 0.25）")
    r.add_argument("--parent-cap", type=int, default=2, help="--policy-rank：同一父节点最多留几个（缺省 2）")
    r.add_argument("--budget-by-act", action="store_true",
                   help="预算按幕分：第一幕累计 35%%、第二幕累计 70%% 的 --max-combats 时本幕内收紧一档，换幕恢复；第三幕至少 30%%；"
                        "第三幕首领前 3 层束宽不降到 1")
    r.add_argument("--only-failed-from", default=None,
                   help="只跑另一批运行目录（runs.jsonl）里没通关的种子（如先用 --beam 1 --no-fork --policy-actor 打的第 0 趟）")
    r.add_argument("--probe-floors", default=None,
                   help="漏杀率诊断（配 --policy-actor，缺省关）：在每个 F 对应的束层（≥F、同幕、有淘汰的第一层）把排序前的全部活着的候选"
                        "各自用策略头 tau=0 续打到局末，写 leak_probes.jsonl；续打的真解场数单独记、不计入 --max-combats")
    c = sp.add_parser("compare")
    c.add_argument("a")
    c.add_argument("b")
    rp = sp.add_parser("report")
    rp.add_argument("--beam", nargs="*", default=[])
    rp.add_argument("--heur", nargs="*", default=[])
    rp.add_argument("--common", action="store_true", help="只统计各束搜索批次共有的种子")
    a = ap.parse_args()
    return {"run": cmd_run, "compare": cmd_compare, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
