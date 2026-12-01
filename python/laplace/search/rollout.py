"""续跑对比 v0（局外模型的主标签，设计出处 docs/plan/route-followup-2.md 第 3 节）：从整局束搜索落盘的沿途快照出发，
在抽中的关键决策点上把每个合法选项各续跑一次，量出各选项的结局差别，导出成对标签。

在 python/ 目录下运行：

python3 -m laplace.search.rollout run --beam ../target/macro-beam/smoke-final --out ../target/rollouts/r1 \\
    [--points 7] [--policy Balanced[,GreedyElite]] [--workers 2] [--max-options 4] [--seeds SEED,...]
python3 -m laplace.search.rollout export ../target/rollouts/r1 [--margin 75] [--weights '{"pass":1000,...}']
python3 -m laplace.search.rollout compare DIR_A DIR_B     # 确定性核对：导出的 decisions / pairs 逐字比较

做法（细节见 docs/plan/counterfactual-rollouts-v0.md）：
- 决策点来自束搜索最终分支：地图分叉（沿途每层的地图快照）与房内分叉点（分支记录的 room_decisions）。抽样规则见
  order_candidates：类别轮转 + 幕覆盖 + 内容哈希定序，完全确定；运行时只有一个选项或各选项等价的点跳过、顺延下一个。
- 每个选项：restore 快照（开局先古之民从 reset 起）→ 照最终分支的房内动作走到决策点（战斗用真求解器，同一点内的重复前缀
  走 cached_route）→ 执行这个选项 → 续跑策略（启发式，不套束搜索）一路走到「下一场首领战结束」（第一、二幕）或整局结束
  （第三幕）或死亡。战斗一律 solve_combat(preset=auto)，与整局外壳缺省一致。
- 执行完选项后的局面指纹相同的选项算等价，只续跑一次（结果照抄、记 equivalent_to）。
- 原始记录 decisions.raw.jsonl 只追加（断点续跑：已处理的点跳过）；打分、分化判定与成对导出是纯函数（export 可单独重算）。
全程在 guard.Guard 里（拉起前查游戏进程、前后比对存档目录）。
"""
import argparse
import collections
import gzip
import hashlib
import json
import os
import queue
import shutil
import statistics
import sys
import threading
import time
import traceback

# ---------------------------------------------------------------- 可配置项（集中在这里）

# 终点标量分的权重（文档第 4 节）。活着到达终点（过了本幕首领 / 通关）：
#   pass + hp_frac·生命比例 + hp·生命 + potion·药水数 + gold·金币 + relic·遗物数 + floor·推进层数
# 死亡：floor·推进层数（只用于排序，不参与分化判定）。中止 / 失败：无分。
SCORE_WEIGHTS = {"pass": 1000.0, "hp_frac": 300.0, "hp": 1.0, "potion": 20.0, "gold": 0.05, "relic": 5.0, "floor": 10.0}
# 「明确分化」的分差阈值（两边都活着到达终点时）：75 ≈ 生命比例差 25%
MARGIN = 75.0
# 汇总里另报「稳健的胜负分化」：活下来的那个选项终点生命比例 ≥ 这个值（排除首领战残血险胜这种对微小扰动很敏感的翻转）
ROBUST_HP_FRAC = 0.10
POINTS_PER_RUN = 7
MAX_OPTIONS = 4
MAX_ATTEMPT_FACTOR = 3          # 每局最多尝试 points×3 个候选（跳过的也算）
ROLLOUT_STEP_CAP = 4000         # 单次续跑的局外步上限（防死循环）
PRESET = "auto"
CATEGORIES = ("ancient", "map", "card_reward", "shop", "rest", "event", "bundle")
# 抽样轮转的一轮（开局先古之民另外先排）：卡牌奖励最多，每轮占两格
ROUND = ("map", "card_reward", "rest", "shop", "event", "card_reward", "ancient", "bundle")
SHOP_MACROS = ("@policy", "@buy", "@remove", "@leave")
_VOLATILE = ("runId", "step", "save")
ALIVE = ("passed_boss", "won")
VALID = ("passed_boss", "won", "dead")


def _h(*parts):
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


# ---------------------------------------------------------------- 读束搜索产物（纯函数）

def chain_from_layers(layers, final_id):
    """layers：layers.jsonl 的行。返回最终分支沿途的分支记录（深度从小到大）。"""
    idx = {}
    for r in layers:
        for k in ("survivors", "won", "pruned"):
            for b in r.get(k) or []:
                idx[b["branch_id"]] = b
    ch = []
    b = idx.get(final_id)
    while b is not None:
        ch.append(b)
        b = idx.get(b.get("parent_id"))
    return list(reversed(ch))


def map_fanout(layers, parent_id, depth):
    """第 depth 层里父分支为 parent_id 的不同地图动作数（束搜索在这一层展开过的地图候选数；地图上限为 1 时为 None）。"""
    for r in layers:
        if r.get("depth") != depth:
            continue
        keys = set()
        for k in ("survivors", "won", "pruned"):
            for b in r.get(k) or []:
                if b.get("parent_id") == parent_id and b.get("map_action"):
                    keys.add(b["map_action"])
        if len(keys) < 2 and (r.get("map_cap") or 2) < 2:
            return None
        return len(keys)
    return None


def load_beam_run(run_dir):
    """一局束搜索结果目录 → {key, seed, character, game_mode, ascension, chain, layers, snapshots{depth: data}, dir}。"""
    with open(os.path.join(run_dir, "summary.json")) as f:
        s = json.load(f)
    with open(os.path.join(run_dir, "layers.jsonl")) as f:
        layers = [json.loads(l) for l in f]
    snaps = {}
    sp = os.path.join(run_dir, "best_snapshots.jsonl.gz")
    if os.path.exists(sp):
        with gzip.open(sp, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                snaps[r["depth"]] = r["data"]
    chain = chain_from_layers(layers, s.get("final_branch_id"))
    return {"key": f"{s['game_mode']}/{s['character']}/{s['seed']}", "seed": s["seed"], "character": s["character"],
            "game_mode": s["game_mode"], "ascension": s["ascension"], "final_status": s.get("final_status"),
            "chain": chain, "layers": layers, "snapshots": snaps, "dir": os.path.abspath(run_dir)}


def find_runs(roots, seeds=None):
    out = []
    for root in roots:
        for dp, dns, fns in os.walk(root):
            dns.sort()
            if "summary.json" in fns and "best_snapshots.jsonl.gz" in fns and "layers.jsonl" in fns:
                if seeds and os.path.basename(dp) not in seeds:
                    continue
                out.append(dp)
    return sorted(set(out))


# ---------------------------------------------------------------- 决策点候选与抽样（纯函数）

def screen_category(screen, depth, state_before):
    if screen == "event":
        if depth == 0 or (state_before or {}).get("actFloor") == 0:
            return "ancient"
        return "event"
    return {"card_reward": "card_reward", "rest_site": "rest", "shop": "shop", "fake_merchant": "shop",
            "choose_bundle": "bundle"}.get(screen)


def candidates(run):
    """最终分支沿途的全部候选决策点（未定序）。每项：
    {point_id, kind, depth（决策所在房间的层号；地图点为下一房间的层号）, snap_depth（起跑快照的层号，None = 从 reset 起）,
     prefix（从起跑点到决策点的动作键）, step, act, floor, screen, legal_keys, beam_choice, beam_candidates, heuristic_scores}"""
    chain = run["chain"]
    snaps = run["snapshots"]
    out = []
    for i, n in enumerate(chain):
        d = n["depth"]
        sb = n.get("state_before") or {}
        # 地图分叉：第 d-1 层快照处选第 d 层的房间
        if d >= 1 and (d - 1) in snaps and n.get("map_action"):
            fan = map_fanout(run["layers"], n.get("parent_id"), d)
            if fan is None or fan >= 2:
                out.append({"point_id": f"map@d{d}", "kind": "map", "depth": d, "snap_depth": d - 1, "prefix": [], "step": 0,
                            "act": sb.get("act"), "floor": sb.get("floor"), "screen": "map", "legal_keys": None,
                            "beam_choice": n["map_action"], "beam_candidates": [], "heuristic_scores": {},
                            "static_fanout": fan})
        # 房内分叉点
        if d >= 1 and (d - 1) not in snaps:
            continue
        for rd in n.get("room_decisions") or []:
            if rd.get("screen") == "card_select":
                continue        # 开战选牌（求解器之前）不做
            cat = screen_category(rd["screen"], d, sb)
            if cat is None:
                continue
            beam_choice = rd.get("chosen_candidate") or rd.get("chosen_key")
            if cat == "shop":
                beam_choice = {"@shop:buy": "@buy", "@shop:remove": "@remove"}.get(rd.get("chosen_candidate"), "@policy")
            out.append({"point_id": f"{cat}@d{d}s{rd['step']}", "kind": cat, "depth": d, "snap_depth": d - 1 if d >= 1 else None,
                        "prefix": list(n["room_actions"][:rd["step"]]), "step": rd["step"],
                        "act": sb.get("act") or 1, "floor": sb.get("floor") or 1, "screen": rd["screen"],
                        "legal_keys": rd.get("legal_keys"), "beam_choice": beam_choice,
                        "beam_candidates": [c for c in rd.get("candidates") or []],
                        "heuristic_scores": rd.get("heuristic_scores") or {}})
    return out


def order_candidates(cands, seed, character):
    """全部候选的确定性次序（取前若干个有效点）：
    1. 先排开局先古之民（第一幕、层号 0）。
    2. 之后按 ROUND 轮转（地图、卡牌奖励、休息处、商店、事件、卡牌奖励、换幕先古之民、卡包）：每格取一个
       「本类别里所在幕已选次数最少」的候选，同次数按内容哈希 sha256(种子|角色|决策点编号) 小者先；
       某类别取完就跳过这一格。直到全部排完。缺省取前 7 个有效点时 = 先古之民、地图、卡牌奖励、休息处、商店、事件、卡牌奖励。
    同一输入 → 同一次序；与文件读取次序无关。"""
    pool = collections.defaultdict(list)
    for c in cands:
        pool[c["kind"]].append(c)
    for k in pool:
        pool[k].sort(key=lambda c: _h(seed, character, c["point_id"]))
    act_count = collections.Counter()
    ordered = []
    neow = [c for c in pool.get("ancient", []) if c["depth"] == 0]
    for c in neow:
        ordered.append(c)
        act_count[c["act"]] += 1
        pool["ancient"].remove(c)
    while any(pool.values()):
        for cat in ROUND:
            if not pool.get(cat):
                continue
            best = min(pool[cat], key=lambda c: (act_count[c["act"]], _h(seed, character, c["point_id"])))
            pool[cat].remove(best)
            ordered.append(best)
            act_count[best["act"]] += 1
    for i, c in enumerate(ordered):
        c["order"] = i
    return ordered


def option_list(kind, legal, beam_choice, policy_choice, beam_candidates, cap=MAX_OPTIONS):
    """决策点的选项（已截断）与截断前的总数。legal：决策点的合法动作（外壳的 legal_actions 项）。
    截断优先级：束搜索实际选的 → 续跑策略自己会选的 → 束搜索的其余候选 → 其余合法选项（按合法动作次序）。"""
    if kind == "shop":
        allopts = list(SHOP_MACROS)
    else:
        kinds = {"map": ("map",), "card_reward": ("card_reward_pick", "card_reward_alt"), "event": ("event",),
                 "ancient": ("event",), "rest": ("rest",), "bundle": ("bundle_pick", "bundle_skip")}[kind]
        allopts = [a["key"] for a in legal if a.get("kind") in kinds]
    pri = []
    for k in [beam_choice, policy_choice] + list(beam_candidates or []) + allopts:
        if k in allopts and k not in pri:
            pri.append(k)
    return pri[:cap], len(allopts)


# ---------------------------------------------------------------- 打分、分化判定、成对导出（纯函数）

def terminal_score(res, weights=None):
    """一个选项续跑终点的标量分；中止 / 失败返回 None。"""
    w = dict(SCORE_WEIGHTS, **(weights or {}))
    st = res.get("status")
    if st not in VALID:
        return None
    floors = max(0, (res.get("end_floor") or 0) - (res.get("start_floor") or 0))
    if st == "dead":
        return round(w["floor"] * floors, 4)
    hp, mhp = res.get("hp") or 0, max(1, res.get("maxHp") or 1)
    s = (w["pass"] + w["hp_frac"] * hp / mhp + w["hp"] * hp + w["potion"] * (res.get("potions") or 0)
         + w["gold"] * (res.get("gold") or 0) + w["relic"] * (res.get("relics") or 0) + w["floor"] * floors)
    return round(s, 4)


def pair_gap(a, b, margin=MARGIN):
    """两个选项（已有 score）的分化类别：'outcome'（一个活着到达终点、一个没有）/ 'margin'（都到达、分差 ≥ margin）/ None。"""
    if a["result"]["status"] not in VALID or b["result"]["status"] not in VALID:
        return None
    la, lb = a["result"]["status"] in ALIVE, b["result"]["status"] in ALIVE
    if la != lb:
        return "outcome"
    if la and lb and abs(a["score"] - b["score"]) >= margin:
        return "margin"
    return None


def judge_decision(rec, weights=None, margin=MARGIN):
    """给一条决策点记录补上每个选项的 score 与 divergence；返回成对样本（好的在前）。只比较不等价的代表选项。"""
    opts = rec.get("options") or []
    for o in opts:
        o["score"] = terminal_score(o.get("result") or {}, weights)
    reps = [o for o in opts if not o.get("equivalent_to") and o.get("score") is not None]
    pairs = []
    kinds = collections.Counter()
    for i in range(len(reps)):
        for j in range(i + 1, len(reps)):
            a, b = reps[i], reps[j]
            g = pair_gap(a, b, margin)
            if g is None:
                continue
            hi, lo = (a, b) if (a["score"], -i) >= (b["score"], -j) else (b, a)
            kinds[g] += 1
            pairs.append({"run": rec["run"], "policy": rec["policy"], "point_id": rec["point_id"], "kind": rec["kind"],
                          "act": rec["act"], "floor": rec["floor"], "gap": g,
                          "better": hi["key"], "worse": lo["key"], "score_better": hi["score"], "score_worse": lo["score"],
                          "delta": round(hi["score"] - lo["score"], 4),
                          "better_status": hi["result"]["status"], "worse_status": lo["result"]["status"],
                          "better_is_beam": hi.get("beam_choice"), "worse_is_beam": lo.get("beam_choice"),
                          "better_is_policy": hi.get("policy_choice"), "worse_is_policy": lo.get("policy_choice")})
    statuses = sorted({o["result"]["status"] for o in reps})
    best = max(reps, key=lambda o: o["score"]) if reps else None
    robust = any(p["gap"] == "outcome" and _hp_frac(next(o for o in reps if o["key"] == p["better"])["result"]) >= ROBUST_HP_FRAC
                 for p in pairs)
    rec["divergence"] = {"any": bool(pairs), "outcome": kinds["outcome"] > 0, "outcome_robust": robust, "margin_only": bool(pairs) and kinds["outcome"] == 0,
                         "pairs": len(pairs), "valid_options": len(reps), "statuses": statuses,
                         "best": best["key"] if best else None,
                         "beam_choice_is_best": bool(best and any(o.get("beam_choice") and o["score"] >= best["score"] for o in reps)),
                         "policy_choice_is_best": bool(best and any(o.get("policy_choice") and o["score"] >= best["score"] for o in reps))}
    return pairs


def _hp_frac(res):
    return (res.get("hp") or 0) / max(1, res.get("maxHp") or 1)


def _rate(n, d):
    return round(n / d, 4) if d else None


def summarize(recs, timing):
    """决策点汇总：总数、有明确分化的比例（按类别、按幕）、耗时。recs 已经 judge_decision 过。"""
    ok = [r for r in recs if r["status"] == "ok"]
    out = {"decisions_ok": len(ok), "processed": len(recs),
           "skipped": dict(collections.Counter(r.get("skip_reason") for r in recs if r["status"] == "skipped")),
           "failed": sum(1 for r in recs if r["status"] == "failed")}
    div = [r for r in ok if r["divergence"]["any"]]
    out["divergent"] = len(div)
    out["divergent_rate"] = _rate(len(div), len(ok))
    out["outcome_flip_rate"] = _rate(sum(r["divergence"]["outcome"] for r in ok), len(ok))
    out["outcome_robust_rate"] = _rate(sum(r["divergence"]["outcome_robust"] for r in ok), len(ok))
    out["margin_only_rate"] = _rate(sum(r["divergence"]["margin_only"] for r in ok), len(ok))
    for field, keyf in (("by_kind", lambda r: r["kind"]), ("by_act", lambda r: str(r["act"])), ("by_policy", lambda r: r["policy"])):
        g = collections.defaultdict(list)
        for r in ok:
            g[keyf(r)].append(r)
        out[field] = {k: {"n": len(v), "divergent": sum(x["divergence"]["any"] for x in v),
                          "rate": _rate(sum(x["divergence"]["any"] for x in v), len(v)),
                          "outcome": sum(x["divergence"]["outcome"] for x in v),
                          "outcome_robust": sum(x["divergence"]["outcome_robust"] for x in v)} for k, v in sorted(g.items())}
    opts = [o for r in ok for o in r["options"]]
    reps = [o for o in opts if not o.get("equivalent_to")]
    out["options"] = len(opts)
    out["rollouts"] = len(reps)
    out["equivalent_options"] = len(opts) - len(reps)
    out["rollout_status"] = dict(collections.Counter(o["result"]["status"] for o in reps))
    out["rollouts_with_mismatch"] = sum(1 for o in reps if (o["result"].get("mismatch_combats") or 0) > 0)
    out["rollouts_with_combat_abort"] = sum(1 for o in reps if (o["result"].get("combat_aborts") or 0) > 0)
    out["all_options_dead"] = sum(1 for r in ok if r["divergence"]["statuses"] == ["dead"])
    out["all_options_alive"] = sum(1 for r in ok if r["divergence"]["statuses"] and all(s in ALIVE for s in r["divergence"]["statuses"]))
    out["beam_choice_is_best"] = sum(r["divergence"]["beam_choice_is_best"] for r in div)
    out["policy_choice_is_best"] = sum(r["divergence"]["policy_choice_is_best"] for r in div)
    combats = [o["result"].get("combats") or 0 for o in reps]
    out["combats_per_rollout_mean"] = round(statistics.mean(combats), 2) if combats else None
    # 耗时（不进确定性比较）
    t = {}
    walls = [x["wall_s"] for x in timing if x.get("status") == "ok"]
    ow = [w for x in timing if x.get("status") == "ok" for w in x.get("option_wall_s") or [] if w is not None]
    if walls:
        t["per_decision_mean_s"] = round(statistics.mean(walls), 2)
        t["per_decision_median_s"] = round(statistics.median(walls), 2)
        t["per_decision_max_s"] = round(max(walls), 2)
    if ow:
        t["per_rollout_mean_s"] = round(statistics.mean(ow), 2)
        t["per_rollout_median_s"] = round(statistics.median(ow), 2)
        t["per_rollout_max_s"] = round(max(ow), 2)
    t["total_decision_s"] = round(sum(x.get("wall_s") or 0 for x in timing), 1)
    return out, t


def export(out_dir, weights=None, margin=MARGIN):
    """从 decisions.raw.jsonl 重算：export/decisions.jsonl（排好序、不含耗时）、pairs.jsonl、timing.jsonl、summary.json。"""
    raw = read_raw(os.path.join(out_dir, "decisions.raw.jsonl"))
    rows = sorted(raw.values(), key=lambda r: (r["run"], r["policy"], r["order"]))
    recs, timing, pairs = [], [], []
    for r in rows:
        r = json.loads(json.dumps(r))
        t = r.pop("timing", None) or {}
        timing.append(dict(t, run=r["run"], policy=r["policy"], point_id=r["point_id"], status=r["status"]))
        if r["status"] == "ok":
            pairs += judge_decision(r, weights, margin)
        recs.append(r)
    ed = os.path.join(out_dir, "export")
    os.makedirs(ed, exist_ok=True)
    for name, data in (("decisions.jsonl", recs), ("pairs.jsonl", pairs), ("timing.jsonl", timing)):
        with open(os.path.join(ed, name), "w") as f:
            for x in data:
                f.write(json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    summ, tsum = summarize(recs, timing)
    summ["pairs"] = len(pairs)
    summ["pairs_by_gap"] = dict(collections.Counter(p["gap"] for p in pairs))
    summ["weights"] = dict(SCORE_WEIGHTS, **(weights or {}))
    summ["margin"] = margin
    with open(os.path.join(ed, "summary.json"), "w") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1, sort_keys=True)
    with open(os.path.join(ed, "timing-summary.json"), "w") as f:
        json.dump(tsum, f, ensure_ascii=False, indent=1, sort_keys=True)
    return summ, tsum


def read_raw(path):
    """{(run, policy, point_id): 记录}；同一点出现多次取最后一次；坏行（中途被杀写了半行）跳过。"""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path) as f:
        lines = f.readlines()
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        out[(r["run"], r["policy"], r["point_id"])] = r
    return out


# ---------------------------------------------------------------- 与外壳交互的部分

def obs_fingerprint(obs):
    o = {k: v for k, v in obs.items() if k not in _VOLATILE}
    return hashlib.sha256(json.dumps(o, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:24]


class SkipTracker:
    """跟踪「打开过又跳过的卡牌奖励」，交给续跑策略（与启发式 _s_rewards 的签名同一写法），免得它在奖励界面又打开同一份。"""

    def __init__(self):
        self.pending = None
        self.skipped = set()

    def see(self, resp, key):
        if resp.get("screen") == "rewards" and key.startswith("reward:take:"):
            a = next((x for x in resp.get("legal_actions") or [] if x.get("key") == key), None)
            if a and a.get("rewardKind") == "card":
                obs = resp["observation"]
                scr = obs.get("screen") or {}
                rewards = scr.get("rewards") or []
                r = rewards[a["index"]] if a["index"] < len(rewards) else {}
                self.pending = ((obs.get("run") or {}).get("floor"), scr.get("depth"), a["index"],
                                tuple(c.get("id") for c in r.get("cards") or []))
        elif key == "card_reward:alt:Skip" and self.pending is not None:
            self.skipped.add(self.pending)

    def apply(self, pol):
        pol.card_skipped |= set(self.skipped)


class ShellHolder:
    def __init__(self, out, idx):
        self.out = out
        self.idx = idx
        self.sh = None
        self.restarts = 0
        self.gen = 0

    def get(self):
        from ..host_client.client import Shell
        if self.sh is None or self.sh.proc.poll() is not None:
            self.sh = Shell(os.path.join(self.out, f"shell-{self.idx}.stderr.log"), logs_dir=os.path.join(self.out, "gamelogs"))
            self.gen += 1
        return self.sh

    def restart(self):
        try:
            if self.sh is not None:
                self.sh.close()
        except Exception:
            pass
        self.sh = None
        self.restarts += 1

    def close(self):
        self.restart()
        self.restarts -= 1


class Runner:
    """一局（一个续跑策略）的全部决策点，在一个外壳进程里顺序处理。"""

    def __init__(self, holder, run, policy, hcat, catalog_data, cfg):
        self.holder = holder
        self.run = run
        self.policy = policy
        self.hcat = hcat
        self.catalog_data = catalog_data
        self.cfg = cfg
        self.cache = {}        # 同战缓存（只在本局内；命中与否由外壳按根指纹裁决，结果与真解相同）
        self.base_tag = None   # (外壳代数, 决策点) —— 槽位 base 里放的是哪个快照
        self.run_tag = f"{run['character']}-{run['seed']}-{run['game_mode']}-A{run['ascension']}-ro-{policy}"

    # -- 起跑与前缀
    def _start(self, sh, cand):
        if cand["snap_depth"] is None:
            r = self.run
            self.base_tag = None
            return sh.call("reset", character=r["character"], seed=r["seed"], ascension=r["ascension"], game_mode=r["game_mode"],
                           include_save=False, run_id=f"{self.run_tag}-{cand['point_id']}")
        tag = (self.holder.gen, cand["snap_depth"])
        if self.base_tag != tag:
            if self.base_tag is not None:
                try:
                    sh.call("drop", slot="base")
                except Exception:
                    pass
            sh.call("restore", data=self.run["snapshots"][cand["snap_depth"]], run_id=f"{self.run_tag}-{cand['point_id']}",
                    include_save=False)
            sh.call("snapshot", slot="base")
            self.base_tag = tag
        return sh.call("restore", slot="base")

    def _solve(self, sh, resp, stats):
        from .scoring import combat_cache_key
        from .expand import merge_entry
        key = combat_cache_key(resp["observation"], PRESET)
        ent = self.cache.get(key)
        kw = {"preset": PRESET, "return_route": True, "extra": {"policy": f"rollout-{self.policy}"}}
        if ent:
            kw["cached_route"] = ent["route"]
        r = sh.call("solve_combat", **kw)
        log = r["combat_log"]
        used = log.get("cached_route") == "used"
        root0 = ((log.get("segments") or [{}])[0]).get("rootSha")
        if used:
            stats["cache_hits"] += 1
        elif log.get("route"):
            self.cache[key] = merge_entry(ent, log["route"], root0, "-")
        log.pop("route", None)
        return r, log

    def goto_point(self, sh, cand, tracker):
        resp = self._start(sh, cand)
        st = collections.Counter()
        for key in cand["prefix"]:
            if key == "combat:solve":
                if resp["screen"] != "combat":
                    raise PointError("prefix_mismatch", f"前缀要打战斗，界面是 {resp['screen']}")
                resp, _ = self._solve(sh, resp, st)
            else:
                tracker.see(resp, key)
                resp = sh.call("step", action=key, extra={"policy": f"rollout-{self.policy}"})
        return resp, st

    # -- 选项与续跑
    def _policy(self, name=None, params=None):
        from ..policies.heuristic import HeuristicPolicy, PARAMS
        name = name or self.policy
        return HeuristicPolicy(name, self.hcat, seed=self.run["seed"], params=params or dict(PARAMS[name]))

    def apply_option(self, sh, resp, key, pol, tracker, peek):
        """执行选项。单键：走一步；商店宏：在本房商店界面上一直用宏策略，其余界面用续跑策略，直到离开房间。
        返回 (resp, 执行过的动作键)。"""
        from ..policies.heuristic import PARAMS
        from .expand import shop_remove_action
        if not key.startswith("@"):
            tracker.see(resp, key)
            return sh.call("step", action=key, extra={"policy": f"rollout-{self.policy}"}), [key]
        pol_buy = self._policy(params=dict(PARAMS[self.policy], shop_removal="off"))
        acts = []
        for _ in range(200):
            scr = resp["screen"]
            if scr in ("map", "game_over", "aborted", "combat") or resp.get("aborted"):
                break
            if scr in ("shop", "fake_merchant"):
                buy_kind = "shop_buy" if scr == "shop" else "fake_merchant_buy"
                leave = "shop:leave" if scr == "shop" else "fake_merchant:leave"
                k = {"@policy": lambda: pol.act(resp, peek=peek), "@buy": lambda: pol_buy.act(resp, peek=peek),
                     "@remove": lambda: shop_remove_action(resp, buy_kind), "@leave": lambda: leave}[key]()
            else:
                k = pol.act(resp, peek=peek)
            tracker.see(resp, k)
            resp = sh.call("step", action=k, extra={"policy": f"rollout-{self.policy}"})
            acts.append(k)
        return resp, acts

    def rollout(self, sh, resp, pol, peek, start_floor):
        """续跑到下一场首领战结束（第一、二幕）/ 整局结束（第三幕）/ 死亡。返回结果字段。"""
        st = collections.Counter()
        steps = 0
        status = reason = None
        last_log = None
        while True:
            scr = resp["screen"]
            if resp.get("aborted") or scr == "aborted":
                status, reason = "aborted", str(resp.get("aborted") or "aborted")[:200]
                break
            if scr == "game_over":
                end = resp["observation"].get("end") or {}
                status = "won" if end.get("victory") else "dead"
                if end.get("abortReason"):
                    status, reason = "aborted", str(end.get("abortReason"))[:200]
                break
            if steps >= ROLLOUT_STEP_CAP:
                status, reason = "aborted", "rollout_step_cap"
                break
            steps += 1
            if scr == "combat":
                resp, log = self._solve(sh, resp, st)
                last_log = log
                st["combats"] += 1
                st["mismatch_combats"] += bool(log.get("mismatch"))
                st["combat_aborts"] += bool(log.get("abort"))
                st["solver_error_combats"] += bool(log.get("solver_errors"))
                if log.get("encounter_class") == "boss" and log.get("live_won") and (log.get("act") or 0) < 3:
                    status = "passed_boss"
                    break
                continue
            if not resp.get("legal_actions"):
                status, reason = "aborted", f"no_legal_actions:{scr}"
                break
            k = pol.act(resp, peek=peek)
            resp = sh.call("step", action=k, extra={"policy": f"rollout-{self.policy}"})
        obs = resp.get("observation") or {}
        p = obs.get("player") or {}
        run = obs.get("run") or {}
        end = obs.get("end") or {}
        res = {"status": status, "reason": reason, "start_floor": start_floor, "end_act": run.get("act"),
               "end_floor": run.get("floor"), "hp": p.get("hp"), "maxHp": p.get("maxHp"), "hp_source": "observation",
               "potions": sum(1 for x in p.get("potionSlots") or [] if x), "gold": p.get("gold"),
               "relics": len(p.get("relics") or []), "deck_size": len(p.get("deck") or []), "steps": steps,
               "combats": st["combats"], "cache_hits": st["cache_hits"], "mismatch_combats": st["mismatch_combats"],
               "combat_aborts": st["combat_aborts"], "solver_error_combats": st["solver_error_combats"]}
        if status == "won" and last_log:
            # 通关时观测里的生命是 0（已知现象，见 macro-beam-v0-results.md 第 3 节）：取最后一场战后的实际生命
            apc = last_log.get("afterPostCombat") or last_log.get("at_combat_end") or {}
            res["hp"], res["maxHp"], res["hp_source"] = apc.get("hp"), apc.get("maxHp") or res["maxHp"], "afterPostCombat"
        if status in ("dead", "won"):
            res["death"] = {"act": end.get("act"), "floor": end.get("floor"), "room_type": end.get("deathRoomType"),
                            "encounter": end.get("deathEncounter"), "event": end.get("deathEvent")} if status == "dead" else None
        if last_log is not None:
            res["last_encounter"] = last_log.get("encounter")
        return res

    def process(self, cand):
        """一个决策点：返回原始记录（status ok / skipped / failed）。"""
        t0 = time.time()
        run = self.run
        rec = {"run": run["key"], "seed": run["seed"], "character": run["character"], "game_mode": run["game_mode"],
               "ascension": run["ascension"], "policy": self.policy, "point_id": cand["point_id"], "order": cand["order"],
               "kind": cand["kind"], "screen": cand["screen"], "act": cand["act"], "floor": cand["floor"],
               "depth": cand["depth"], "snap_depth": cand["snap_depth"], "step": cand["step"], "beam_dir": run["dir"],
               "beam_choice": cand["beam_choice"], "status": "ok"}
        timing = {"option_wall_s": []}
        try:
            sh = self.holder.get()
            tracker = SkipTracker()
            tp = time.time()
            resp, _ = self.goto_point(sh, cand, tracker)
            timing["prefix_s"] = round(time.time() - tp, 3)
            want_screen = cand["screen"]
            if resp["screen"] != want_screen and not (want_screen == "shop" and resp["screen"] == "fake_merchant"):
                raise PointError("prefix_mismatch", f"走到决策点时界面是 {resp['screen']}，应为 {want_screen}")
            legal = resp.get("legal_actions") or []
            if cand["legal_keys"] is not None and [a["key"] for a in legal] != cand["legal_keys"]:
                raise PointError("prefix_mismatch", "决策点的合法动作与束搜索记录不同")
            from .scoring import state_summary
            rec["state"] = state_summary(resp["observation"])
            rec["legal_keys"] = [a["key"] for a in legal]

            def peek(q):
                return sh.call("peek", queries=q)
            probe = self._policy()
            tracker.apply(probe)
            if cand["kind"] == "shop":
                pchoice = "@policy"
            else:
                pchoice = probe.act(resp, peek=peek)
            rec["policy_choice"] = pchoice
            keys, total = option_list(cand["kind"], legal, cand["beam_choice"], pchoice, cand["beam_candidates"], self.cfg.max_options)
            rec["options_total"] = total
            rec["options_truncated"] = max(0, total - len(keys))
            if len(keys) < 2:
                rec.update(status="skipped", skip_reason="single_option")
                return self._done(rec, timing, t0)
            options = []
            seen_fp = {}
            for k in keys:
                to = time.time()
                opt = {"key": k, "beam_choice": k == cand["beam_choice"], "policy_choice": k == pchoice}
                try:
                    sh = self.holder.get()
                    tracker_o = SkipTracker()
                    resp, _ = self.goto_point(sh, cand, tracker_o)
                    pol = self._policy()
                    resp, acts = self.apply_option(sh, resp, k, pol, tracker_o, peek)
                    fp = obs_fingerprint(resp["observation"])
                    opt["fingerprint"] = fp
                    opt["option_actions"] = acts
                    if fp in seen_fp:
                        opt["equivalent_to"] = seen_fp[fp]
                        rep = next(o for o in options if o["key"] == seen_fp[fp])
                        opt["result"] = rep["result"]
                        timing["option_wall_s"].append(None)
                        options.append(opt)
                        continue
                    seen_fp[fp] = k
                    tracker_o.apply(pol)
                    opt["result"] = self.rollout(sh, resp, pol, peek, cand["floor"])
                    if opt["result"]["status"] == "aborted":
                        self.holder.restart()        # 中止过的进程换新（防状态泄漏）
                        self.base_tag = None
                except PointError:
                    raise
                except Exception as e:
                    opt["result"] = {"status": "failed", "reason": f"{type(e).__name__}: {e}"[:300], "start_floor": cand["floor"]}
                    opt["fingerprint"] = None
                    self.holder.restart()
                    self.base_tag = None
                    self._fail(rec, k, e)
                timing["option_wall_s"].append(round(time.time() - to, 3))
                options.append(opt)
            rec["options"] = options
            classes = {o.get("equivalent_to") or o["key"] for o in options}
            if len(classes) < 2:
                rec.update(status="skipped", skip_reason="all_equivalent")
        except PointError as e:
            rec.update(status="failed" if e.code != "single_option" else "skipped", skip_reason=e.code, error=e.msg)
            self._fail(rec, None, e)
            self.holder.restart()
            self.base_tag = None
        except Exception as e:
            rec.update(status="failed", skip_reason="exception", error=f"{type(e).__name__}: {e}"[:500])
            self._fail(rec, None, e)
            self.holder.restart()
            self.base_tag = None
        return self._done(rec, timing, t0)

    def _done(self, rec, timing, t0):
        timing["wall_s"] = round(time.time() - t0, 3)
        rec["timing"] = timing
        return rec

    def _fail(self, rec, key, e):
        self.cfg.on_failure({"run": rec["run"], "policy": rec["policy"], "point_id": rec["point_id"], "option": key,
                             "error": f"{type(e).__name__}: {e}"[:500], "trace": traceback.format_exc()[-2000:]})


class PointError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code = code
        self.msg = msg


class RunCfg:
    def __init__(self, points=POINTS_PER_RUN, max_options=MAX_OPTIONS, on_failure=None):
        self.points = points
        self.max_options = max_options
        self.on_failure = on_failure or (lambda r: None)


def process_run(holder, run, policy, hcat, catalog_data, cfg, done, emit, stop):
    """一局：按抽样次序处理候选，直到有效点数达到 cfg.points（已处理过的点跳过、计入）。"""
    order = order_candidates(candidates(run), run["seed"], run["character"])
    rn = Runner(holder, run, policy, hcat, catalog_data, cfg)
    valid = attempts = 0
    for cand in order:
        if valid >= cfg.points or attempts >= cfg.points * MAX_ATTEMPT_FACTOR or stop():
            break
        attempts += 1
        k = (run["key"], policy, cand["point_id"])
        if k in done:
            valid += done[k]["status"] == "ok"
            continue
        if game_running():
            stop.reason = "game_running"
            break
        rec = rn.process(cand)
        if game_running():
            # 处理这个点的途中游戏本体被拉起：这条记录不写（外壳可能起不来、结果不可信），整批停下
            stop.reason = "game_running"
            break
        emit(rec)
        valid += rec["status"] == "ok"
    return valid


def game_running():
    from ..host_client import guard
    return guard.game_running()


def run_batch(beam_roots, out, points=POINTS_PER_RUN, policies=("Balanced",), workers=2, max_options=MAX_OPTIONS, seeds=None,
              weights=None, margin=MARGIN, retry_failed=False):
    from ..host_client import guard
    from ..policies.heuristic import Catalog
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    raw_path = os.path.join(out, "decisions.raw.jsonl")
    done = read_raw(raw_path)
    if retry_failed:
        done = {k: v for k, v in done.items() if v["status"] != "failed"}
    run_dirs = find_runs(beam_roots, seeds)
    lock = threading.Lock()

    def emit(rec):
        with lock:
            with open(raw_path, "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            d = rec.get("divergence")
            print(json.dumps({"run": rec["run"], "point": rec["point_id"], "status": rec["status"], "skip": rec.get("skip_reason"),
                              "options": [(o["key"][-40:], (o.get("result") or {}).get("status")) for o in rec.get("options") or []],
                              "wall_s": rec["timing"]["wall_s"]}, ensure_ascii=False), flush=True)

    def on_failure(r):
        with lock:
            with open(os.path.join(out, "failures.jsonl"), "a") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def stop():
        return stop.reason is not None or os.path.exists(os.path.join(out, "STOP"))
    stop.reason = None

    cfg = RunCfg(points, max_options, on_failure)
    t0 = time.time()
    tasks = queue.Queue()
    for rd in run_dirs:
        for p in policies:
            tasks.put((rd, p))
    results = []
    with guard.Guard(f"rollouts {out}") as g:
        cat_path = os.path.join(out, "catalog.json")
        if not os.path.exists(cat_path):
            src = next((os.path.join(r, "catalog.json") for r in beam_roots if os.path.exists(os.path.join(r, "catalog.json"))), None)
            if src:
                shutil.copyfile(src, cat_path)
            else:
                from ..host_client.client import Shell
                with Shell(os.path.join(out, "catalog.stderr.log")) as sh:
                    sh.call("catalog", out=cat_path + ".tmp")
                os.replace(cat_path + ".tmp", cat_path)
        with open(cat_path) as f:
            catalog_data = json.load(f)
        hcat = Catalog(catalog_data)
        holders = [ShellHolder(out, i) for i in range(workers)]

        def loop(h):
            try:
                while not stop():
                    try:
                        rd, p = tasks.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        run = load_beam_run(rd)
                        n = process_run(h, run, p, hcat, catalog_data, cfg, done, emit, stop)
                        results.append({"run": run["key"], "policy": p, "valid": n})
                    except Exception as e:
                        on_failure({"run": rd, "policy": p, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-2000:]})
            finally:
                h.close()

        ths = [threading.Thread(target=loop, args=(h,), daemon=True) for h in holders]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
    batch = {"beam_roots": [os.path.abspath(r) for r in beam_roots], "runs": len(run_dirs), "policies": list(policies),
             "points": points, "workers": workers, "max_options": max_options, "wall_s": round(time.time() - t0, 1),
             "guard_ok": g.ok, "guard": g.report, "stopped": stop.reason, "shell_restarts": sum(h.restarts for h in holders),
             "results": sorted(results, key=lambda r: (r["run"], r["policy"]))}
    with open(os.path.join(out, "batches.jsonl"), "a") as f:
        f.write(json.dumps(batch, ensure_ascii=False) + "\n")
    summ, tsum = export(out, weights, margin)
    print(json.dumps({"summary": summ, "timing": tsum, "wall_s": batch["wall_s"], "guard_ok": g.ok, "stopped": stop.reason},
                     ensure_ascii=False, indent=1))
    return 0 if g.ok and stop.reason is None else 99


def _read_text(p):
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return f.read()


def compare(a, b):
    ok = True
    for name in ("decisions.jsonl", "pairs.jsonl", "summary.json"):
        pa, pb = os.path.join(a, "export", name), os.path.join(b, "export", name)
        x = _read_text(pa)
        y = _read_text(pb)
        same = x is not None and x == y
        info = {"file": name, "identical": same}
        if not same and x and y:
            for i, (u, v) in enumerate(zip(x.splitlines(), y.splitlines())):
                if u != v:
                    info["first_diff_line"] = i + 1
                    break
            info["lines"] = [len(x.splitlines()), len(y.splitlines())]
        ok &= same
        print(json.dumps(info, ensure_ascii=False))
    print(json.dumps({"all_identical": ok}))
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m laplace.search.rollout")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--beam", nargs="+", required=True, help="束搜索结果目录（可多个；下面每局一个子目录）")
    r.add_argument("--out", required=True)
    r.add_argument("--points", type=int, default=POINTS_PER_RUN)
    r.add_argument("--policy", default="Balanced", help="续跑策略名，逗号分隔可多个")
    r.add_argument("--workers", type=int, default=2)
    r.add_argument("--max-options", type=int, default=MAX_OPTIONS)
    r.add_argument("--seeds", default=None, help="只跑这些种子（逗号分隔）")
    r.add_argument("--margin", type=float, default=MARGIN)
    r.add_argument("--weights", default=None, help="JSON，覆盖 SCORE_WEIGHTS 的部分键")
    r.add_argument("--retry-failed", action="store_true", help="断点续跑时重做记为失败的点（缺省跳过）")
    e = sub.add_parser("export")
    e.add_argument("out")
    e.add_argument("--margin", type=float, default=MARGIN)
    e.add_argument("--weights", default=None)
    c = sub.add_parser("compare")
    c.add_argument("a")
    c.add_argument("b")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        seeds = set(a.seeds.split(",")) if a.seeds else None
        return run_batch(a.beam, a.out, a.points, tuple(a.policy.split(",")), a.workers, a.max_options, seeds,
                         json.loads(a.weights) if a.weights else None, a.margin, a.retry_failed)
    if a.cmd == "export":
        summ, tsum = export(a.out, json.loads(a.weights) if a.weights else None, a.margin)
        print(json.dumps({"summary": summ, "timing": tsum}, ensure_ascii=False, indent=1))
        return 0
    return compare(a.a, a.b)


if __name__ == "__main__":
    sys.exit(main())
