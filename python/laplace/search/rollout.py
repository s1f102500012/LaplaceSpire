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


# ---------------------------------------------------------------- 打分 v1（设计出处 docs/plan/route-followup-3.md 设计方原文第 1 节）

SCORE_VERSIONS = ("v0", "v1", "v1.1")
DEFAULT_SCORE = "v1"
V1_MARGIN = 6.0               # 成对分化阈值：分差 ≥ 6
V1_ROBUST_DELTA = 20.0        # 成对权重里「稳健」的另一条件：分差 ≥ 20
V1_WEIGHT_SCALE = 25.0        # 成对权重与列表权重的分差尺度
V1_TEMPERATURE = 12.0         # 软分布 softmax(R / 12)
V1_BOSS_REM_DEFAULT = 0.5     # 死在首领战、读不到首领终局剩余生命比例时的缺省
# 本幕首领所在的总层号（标准模式实测：三幕首领分别在第 17 / 33 / 49 层；见 docs 第 8 节）
ACT_BOSS_FLOOR = {1: 17, 2: 33, 3: 49}
# 旧记录只有药水数 / 遗物数（没落 ID）时的单件近似价值（W_P 普通 5、罕见 7、稀有 10；W_R 罕见 / 事件 / 先古 10）
V1_POTION_FALLBACK = 6.0
V1_RELIC_FALLBACK = 10.0


def _value_tables():
    from .scoring import W_P, W_R
    return W_P, W_R


def potion_relic_values(res, catalog=None):
    """(pot_val, relic_val, 来源)。结果里有 potion_ids / relic_ids 且给了静态目录时按束搜索的 W_P / W_R 查稀有度；
    否则按件数 × 近似单价（同一决策点内作差，历史项基本消掉）。"""
    W_P, W_R = _value_tables()
    if catalog is not None and res.get("potion_ids") is not None and res.get("relic_ids") is not None:
        from .scoring import Cat
        cat = catalog if isinstance(catalog, Cat) else Cat(catalog)
        pots, rels = cat.potions, cat.relics
        pv = sum(W_P.get((pots.get(x) or {}).get("rarity"), 0) for x in res["potion_ids"] if x)
        rv = sum(W_R.get((rels.get(x) or {}).get("rarity"), 0) for x in res["relic_ids"] if x)
        return float(pv), float(rv), "ids"
    return V1_POTION_FALLBACK * (res.get("potions") or 0), V1_RELIC_FALLBACK * (res.get("relics") or 0), "count"


def terminal_score_v1(res, decision_floor, catalog=None, base=None):
    """连续终点分 R(a)；中止 / 失败返回 None。decision_floor：决策点所在层（记录的 floor）。
    base：决策点的状态摘要（记录的 state）。None（缺省，设计方原文）= 药水 / 遗物 / 金币项用终点绝对值；给了 = 换成
    「终点减决策点」的增量（--v1-values delta）。两种口径各有毛病，见文档 v1 节：设计方说这些项「同决策点作差自动消掉
    历史项」，但死亡一方没有这些项——绝对值口径下活下来的一方白得几十分，刀口翻转的权重被抬到 1.0；增量口径下
    花光金币 / 用掉药水的险胜可能低于死亡（87.5）。"""
    st = res.get("status")
    if st not in VALID:
        return None
    if st in ALIVE:
        hp_frac = max(0, res.get("hp") or 0) / max(1, res.get("maxHp") or 1)
        if st == "won" or (res.get("end_act") or 0) >= 3:
            return round(120.0 + 25.0 * hp_frac ** 0.7, 4)
        pv, rv, src = potion_relic_values(res, catalog)
        gold = res.get("gold") or 0
        if base is not None:
            # 相对决策点：减去决策点时的药水 / 遗物价值与金币（与终点同一口径：终点按 ID 查表时决策点也按 ID，否则都按件数）
            b = {"potion_ids": [x for x in base.get("potions") or [] if x], "relic_ids": list(base.get("relics") or [])}
            b["potions"], b["relics"] = len(b["potion_ids"]), len(b["relic_ids"])
            bpv, brv, _ = potion_relic_values(b, catalog if src == "ids" else None)
            pv, rv, gold = pv - bpv, rv - brv, gold - (base.get("gold") or 0)
        return round(100.0 + 45.0 * hp_frac ** 0.7 + 0.8 * pv + 0.6 * rv + 0.04 * gold, 4)
    death = res.get("death") or {}
    dfloor = death.get("floor") if death.get("floor") is not None else res.get("end_floor") or decision_floor
    dact = death.get("act") or res.get("end_act") or 1
    boss_floor = ACT_BOSS_FLOOR.get(dact, dfloor)
    progress = (dfloor - decision_floor) / max(1, boss_floor - decision_floor)
    progress = min(1.0, max(0.0, progress))
    at_boss = death.get("room_type") == "Boss"
    rem = res.get("boss_rem_hp_frac")
    if rem is None:
        rem = V1_BOSS_REM_DEFAULT
    return round(80.0 * progress + (15.0 * (1.0 - rem) if at_boss else 0.0), 4)


V1_VALUES = "absolute"       # 药水 / 遗物 / 金币项：absolute = 设计方原文的绝对值（缺省）；delta = 相对决策点的增量


def score_option(res, rec, score="v1", weights=None, catalog=None, values=None):
    if score == "v0":
        return terminal_score(res, weights)
    if score == "v1.1":
        return terminal_score_v11(res, rec.get("floor") or 0, catalog, rec.get("state") or {})
    values = values or V1_VALUES
    base = (rec.get("state") or {}) if values == "delta" else None
    return terminal_score_v1(res, rec.get("floor") or 0, catalog, base)


# ---------------------------------------------------------------- 打分 v1.1（设计方对判别实验的回答第 2 节）
# 资源项一律用相对决策点的增量 Δres，再经非对称有界映射 B_res：正增量封顶 +25，负增量 ×0.25 且封底 −4。
# 死亡最高 75 + 17 = 92，过首领最低 100 + 0 − 4 = 96、通关最低 108，所以活着过首领严格高于任何死亡。

V11_RES_CAP = 25.0
V11_RES_NEG_SCALE = 0.25
V11_RES_FLOOR = -4.0


def bounded_res(dres):
    """B_res：Δres ≥ 0 → min(25, Δres)；Δres < 0 → max(−4, 0.25·Δres)。"""
    if dres >= 0:
        return min(V11_RES_CAP, dres)
    return max(V11_RES_FLOOR, V11_RES_NEG_SCALE * dres)


def delta_res(res, base, catalog=None):
    """Δres = 0.8·Δpot_val + 0.6·Δrelic_val + 0.04·Δ金币（终点减决策点；决策点与终点同一口径：终点有 ID 时都按表，否则都按件数）。"""
    pv, rv, src = potion_relic_values(res, catalog)
    b = {"potion_ids": [x for x in (base or {}).get("potions") or [] if x], "relic_ids": list((base or {}).get("relics") or [])}
    b["potions"], b["relics"] = len(b["potion_ids"]), len(b["relic_ids"])
    bpv, brv, _ = potion_relic_values(b, catalog if src == "ids" else None)
    return 0.8 * (pv - bpv) + 0.6 * (rv - brv) + 0.04 * ((res.get("gold") or 0) - ((base or {}).get("gold") or 0))


def terminal_score_v11(res, decision_floor, catalog=None, base=None):
    """v1.1 终点分；中止 / 失败返回 None。base：决策点状态摘要（记录的 state）。"""
    st = res.get("status")
    if st not in VALID:
        return None
    if st in ALIVE:
        hp_frac = max(0, res.get("hp") or 0) / max(1, res.get("maxHp") or 1)
        if st == "won" or (res.get("end_act") or 0) >= 3:
            return round(108.0 + 35.0 * hp_frac ** 0.7, 4)
        return round(100.0 + 45.0 * hp_frac ** 0.7 + bounded_res(delta_res(res, base, catalog)), 4)
    death = res.get("death") or {}
    dfloor = death.get("floor") if death.get("floor") is not None else res.get("end_floor") or decision_floor
    dact = death.get("act") or res.get("end_act") or 1
    boss_floor = ACT_BOSS_FLOOR.get(dact, dfloor)
    progress = min(1.0, max(0.0, (dfloor - decision_floor) / max(1, boss_floor - decision_floor)))
    rem = res.get("boss_rem_hp_frac")
    if rem is None:
        rem = V1_BOSS_REM_DEFAULT
    return round(75.0 * progress + (17.0 * (1.0 - rem) if death.get("room_type") == "Boss" else 0.0), 4)


def pair_weight_v1(delta, robust_flip):
    """w(a, b) = min(1, Δ/25) · (0.6 + 0.4·I[稳健翻转 或 Δ ≥ 20])。"""
    return round(min(1.0, delta / V1_WEIGHT_SCALE) * (0.6 + 0.4 * (robust_flip or delta >= V1_ROBUST_DELTA)), 4)


def soft_target(scores, temperature=V1_TEMPERATURE):
    """各选项分数的 softmax(R / T)（与输入同序）。"""
    if not scores:
        return []
    m = max(scores)
    import math
    ex = [math.exp((x - m) / temperature) for x in scores]
    z = sum(ex)
    return [round(e / z, 6) for e in ex]


def list_weight_v1(scores):
    """W_s = min(1, (max R − median R) / 25)，全平 / 全死（分数全相同）时为 0。"""
    if len(scores) < 2:
        return 0.0
    return round(max(0.0, min(1.0, (max(scores) - statistics.median(scores)) / V1_WEIGHT_SCALE)), 4)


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


def judge_decision(rec, weights=None, margin=None, score=DEFAULT_SCORE, catalog=None):
    """给一条决策点记录补上每个选项的 score 与 divergence；返回成对样本（好的在前）。只比较不等价的代表选项。
    score = v0：旧打分（过首领 1000 分台阶），分化 = 胜负翻转或都活着且分差 ≥ margin（缺省 75）；
    score = v1：连续终点分 R(a)，分化 = 分差 ≥ margin（缺省 6），成对样本带权重 w，决策点带软分布目标与列表权重。"""
    if margin is None:
        margin = MARGIN if score == "v0" else V1_MARGIN
    opts = rec.get("options") or []
    for o in opts:
        o["score"] = score_option(o.get("result") or {}, rec, score, weights, catalog)
    reps = [o for o in opts if not o.get("equivalent_to") and o.get("score") is not None]
    pairs = []
    kinds = collections.Counter()
    for i in range(len(reps)):
        for j in range(i + 1, len(reps)):
            a, b = reps[i], reps[j]
            if score == "v0":
                g = pair_gap(a, b, margin)
            else:
                g = pair_gap_v1(a, b, margin)
            if g is None:
                continue
            hi, lo = (a, b) if (a["score"], -i) >= (b["score"], -j) else (b, a)
            kinds[g] += 1
            extra = {}
            if score != "v0":
                d = hi["score"] - lo["score"]
                robust = g == "outcome" and _hp_frac(hi["result"]) >= ROBUST_HP_FRAC
                extra = {"weight": pair_weight_v1(d, robust), "robust_flip": robust}
            pairs.append(dict(extra, **{"run": rec["run"], "policy": rec["policy"], "point_id": rec["point_id"], "kind": rec["kind"],
                          "act": rec["act"], "floor": rec["floor"], "gap": g,
                          "better": hi["key"], "worse": lo["key"], "score_better": hi["score"], "score_worse": lo["score"],
                          "delta": round(hi["score"] - lo["score"], 4),
                          "better_status": hi["result"]["status"], "worse_status": lo["result"]["status"],
                          "better_is_beam": hi.get("beam_choice"), "worse_is_beam": lo.get("beam_choice"),
                          "better_is_policy": hi.get("policy_choice"), "worse_is_policy": lo.get("policy_choice")}))
    statuses = sorted({o["result"]["status"] for o in reps})
    best = max(reps, key=lambda o: o["score"]) if reps else None
    robust = any(p["gap"] == "outcome" and _hp_frac(next(o for o in reps if o["key"] == p["better"])["result"]) >= ROBUST_HP_FRAC
                 for p in pairs)
    rec["divergence"] = {"any": bool(pairs), "outcome": kinds["outcome"] > 0, "outcome_robust": robust, "margin_only": bool(pairs) and kinds["outcome"] == 0,
                         "pairs": len(pairs), "valid_options": len(reps), "statuses": statuses,
                         "best": best["key"] if best else None,
                         "beam_choice_is_best": bool(best and any(o.get("beam_choice") and o["score"] >= best["score"] for o in reps)),
                         "policy_choice_is_best": bool(best and any(o.get("policy_choice") and o["score"] >= best["score"] for o in reps))}
    if score != "v0":
        sc = [o["score"] for o in reps]
        rec["target"] = {"keys": [o["key"] for o in reps], "scores": sc, "soft": soft_target(sc),
                         "temperature": V1_TEMPERATURE, "list_weight": list_weight_v1(sc)}
    return pairs


def pair_gap_v1(a, b, margin=V1_MARGIN):
    """v1：分差 ≥ margin 才算分化；类别 'outcome'（一个活着到终点一个没有）/ 'margin'（同为活或同为死、分差够大）。"""
    if a["result"]["status"] not in VALID or b["result"]["status"] not in VALID:
        return None
    if abs(a["score"] - b["score"]) < margin:
        return None
    la, lb = a["result"]["status"] in ALIVE, b["result"]["status"] in ALIVE
    return "outcome" if la != lb else "margin"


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


def _load_catalog(out_dir):
    p = os.path.join(out_dir, "catalog.json")
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)


def export(out_dir, weights=None, margin=None, score=DEFAULT_SCORE, export_name="export"):
    """从 decisions.raw.jsonl 重算：export/decisions.jsonl（排好序、不含耗时）、pairs.jsonl、timing.jsonl、summary.json。
    不重跑续跑：换打分版本 / 权重 / 阈值都只需重导。export_name 可另起子目录（不覆盖原导出）。"""
    if margin is None:
        margin = MARGIN if score == "v0" else V1_MARGIN
    catalog = _load_catalog(out_dir) if score != "v0" else None
    if catalog is not None:
        from .scoring import Cat
        catalog = Cat(catalog)
    raw = read_raw(os.path.join(out_dir, "decisions.raw.jsonl"))
    rows = sorted(raw.values(), key=lambda r: (r["run"], r["policy"], r["order"]))
    recs, timing, pairs = [], [], []
    for r in rows:
        r = json.loads(json.dumps(r))
        t = r.pop("timing", None) or {}
        timing.append(dict(t, run=r["run"], policy=r["policy"], point_id=r["point_id"], status=r["status"]))
        if r["status"] == "ok":
            pairs += judge_decision(r, weights, margin, score, catalog)
        recs.append(r)
    ed = os.path.join(out_dir, export_name)
    os.makedirs(ed, exist_ok=True)
    for name, data in (("decisions.jsonl", recs), ("pairs.jsonl", pairs), ("timing.jsonl", timing)):
        with open(os.path.join(ed, name), "w") as f:
            for x in data:
                f.write(json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    summ, tsum = summarize(recs, timing)
    summ["pairs"] = len(pairs)
    summ["pairs_by_gap"] = dict(collections.Counter(p["gap"] for p in pairs))
    summ["score"] = score
    summ["margin"] = margin
    if score == "v1":
        summ["v1_values"] = V1_VALUES
    if score == "v0":
        summ["weights"] = dict(SCORE_WEIGHTS, **(weights or {}))
    else:
        summ.update(v1_summary(recs, pairs))
    with open(os.path.join(ed, "summary.json"), "w") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1, sort_keys=True)
    with open(os.path.join(ed, "timing-summary.json"), "w") as f:
        json.dump(tsum, f, ensure_ascii=False, indent=1, sort_keys=True)
    return summ, tsum


def v1_summary(recs, pairs):
    """v1 专有的汇总：刀口 / 稳健翻转的权重分布、列表权重分布、价值来源。"""
    ok = [r for r in recs if r["status"] == "ok"]
    lw = [r["target"]["list_weight"] for r in ok if r.get("target")]
    ws = collections.defaultdict(list)
    for p in pairs:
        cls = "margin" if p["gap"] == "margin" else ("robust_flip" if p["robust_flip"] else "edge_flip")
        ws[cls].append(p["weight"])

    def dist(v):
        if not v:
            return {"n": 0}
        return {"n": len(v), "min": min(v), "median": round(statistics.median(v), 4), "mean": round(statistics.mean(v), 4),
                "max": max(v)}
    inv = gap = 0
    for r in ok:
        reps = [o for o in r["options"] if not o.get("equivalent_to") and o.get("score") is not None]
        for a in reps:
            for b in reps:
                if a["result"]["status"] in ALIVE and b["result"]["status"] == "dead":
                    inv += a["score"] <= b["score"]
                    gap += a["score"] - b["score"] < V1_MARGIN
    return {"v1": {"alive_not_above_dead": inv, "alive_dead_gap_below_margin": gap,
                   "pair_weight": {k: dist(v) for k, v in sorted(ws.items())}, "pair_weight_all": dist([p["weight"] for p in pairs]),
                   "list_weight": dist(lw), "list_weight_zero": sum(1 for x in lw if x == 0),
                   "list_weight_positive": sum(1 for x in lw if x > 0),
                   "boss_rem_hp_source": dict(collections.Counter(
                       ("observed" if (o["result"].get("boss_rem_hp_frac") is not None) else "default_0.5")
                       for r in ok for o in r["options"] if not o.get("equivalent_to")
                       and o["result"].get("status") == "dead" and (o["result"].get("death") or {}).get("room_type") == "Boss")),
                   "value_source": dict(collections.Counter(
                       ("ids" if o["result"].get("potion_ids") is not None else "count")
                       for r in ok for o in r["options"] if not o.get("equivalent_to") and o["result"].get("status") == "passed_boss")),
                   "act_boss_floor": ACT_BOSS_FLOOR, "temperature": V1_TEMPERATURE}}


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
        # v1 打分要的原始量：药水 / 遗物 ID（按束搜索 W_P / W_R 查价值）；死在首领战时首领的终局剩余生命比例（能读到才写）
        res["potion_ids"] = [x for x in p.get("potionSlots") or [] if x]
        res["relic_ids"] = [(r.get("id") if isinstance(r, dict) else r) for r in p.get("relics") or []]
        if status == "dead":
            rem, src = boss_remaining_hp(obs, last_log)
            res["boss_rem_hp_frac"], res["boss_rem_hp_source"] = rem, src
            res["obs_keys_at_death"] = sorted(obs.keys())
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
            ref = (self.cfg.ref or {}).get((run["key"], cand["point_id"]))
            if ref is not None:
                # 判别实验：沿用参照批次的选项集合（同样的选项、同样的次序），不按本策略重新截断
                keys = [o["key"] for o in ref.get("options") or []]
                rec["options_from_ref"] = True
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


def boss_remaining_hp(obs, log):
    """死亡时敌方剩余生命比例（只算首领战）。外壳的战斗日志与终局观测目前都不带敌方终局生命（读码：ShellCombat.cs 的
    kernel_terminal / at_combat_end 只有我方生命金币），所以通常返回 (None, None)，打分用缺省 0.5。
    若观测里将来出现 combat.enemies / enemies（带 hp、maxHp），就按全部敌人的剩余生命和 / 最大生命和计。"""
    if not log or log.get("encounter_class") != "boss":
        return None, None
    for src, holder in (("observation.combat", (obs.get("combat") or {})), ("observation", obs), ("combat_log", log)):
        ens = holder.get("enemies") if isinstance(holder, dict) else None
        if isinstance(ens, list) and ens and all(isinstance(e, dict) and "maxHp" in e for e in ens):
            mh = sum(max(0, e.get("maxHp") or 0) for e in ens)
            if mh > 0:
                return round(sum(max(0, e.get("hp") or 0) for e in ens) / mh, 4), src
    return None, None


class PointError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code = code
        self.msg = msg


class RunCfg:
    def __init__(self, points=POINTS_PER_RUN, max_options=MAX_OPTIONS, on_failure=None, ref=None):
        self.points = points
        self.max_options = max_options
        self.on_failure = on_failure or (lambda r: None)
        self.only_points = None  # 可选：{(局, 决策点编号)} 再缩小到这些点
        self.ref = ref          # {(局, 决策点编号): 参照批次的 ok 记录}；给了就只跑这些点、沿用它们的选项集合


def load_ref(ref_dir):
    """参照批次（如 v0-a）里 status == ok 的决策点：{(局, 决策点编号): 记录}（不分策略；同一点多策略取最后一条）。"""
    out = {}
    for (run, _pol, pid), r in read_raw(os.path.join(ref_dir, "decisions.raw.jsonl")).items():
        if r["status"] == "ok":
            out[(run, pid)] = r
    return out


def process_run(holder, run, policy, hcat, catalog_data, cfg, done, emit, stop):
    """一局：按抽样次序处理候选，直到有效点数达到 cfg.points（已处理过的点跳过、计入）。"""
    order = order_candidates(candidates(run), run["seed"], run["character"])
    if cfg.ref is not None:
        order = [c for c in order if (run["key"], c["point_id"]) in cfg.ref]
        if cfg.only_points is not None:
            order = [c for c in order if (run["key"], c["point_id"]) in cfg.only_points]
    rn = Runner(holder, run, policy, hcat, catalog_data, cfg)
    valid = attempts = 0
    for cand in order:
        if cfg.ref is None and (valid >= cfg.points or attempts >= cfg.points * MAX_ATTEMPT_FACTOR):
            break
        if stop():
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
              weights=None, margin=None, retry_failed=False, ref_dir=None, score=DEFAULT_SCORE):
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

    cfg = RunCfg(points, max_options, on_failure, load_ref(ref_dir) if ref_dir else None)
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
             "points": points, "ref": os.path.abspath(ref_dir) if ref_dir else None, "workers": workers, "max_options": max_options, "wall_s": round(time.time() - t0, 1),
             "guard_ok": g.ok, "guard": g.report, "stopped": stop.reason, "shell_restarts": sum(h.restarts for h in holders),
             "results": sorted(results, key=lambda r: (r["run"], r["policy"]))}
    with open(os.path.join(out, "batches.jsonl"), "a") as f:
        f.write(json.dumps(batch, ensure_ascii=False) + "\n")
    summ, tsum = export(out, weights, margin, score)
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
    r.add_argument("--margin", type=float, default=None, help="分化阈值（缺省 v0 为 75、v1 为 6）")
    r.add_argument("--score", choices=SCORE_VERSIONS, default=DEFAULT_SCORE)
    r.add_argument("--weights", default=None, help="JSON，覆盖 SCORE_WEIGHTS 的部分键")
    r.add_argument("--retry-failed", action="store_true", help="断点续跑时重做记为失败的点（缺省跳过）")
    r.add_argument("--points-from", default=None, help="参照批次目录：只跑它的有效决策点、沿用它的选项集合（判别实验）")
    e = sub.add_parser("export")
    e.add_argument("out")
    e.add_argument("--margin", type=float, default=None, help="分化阈值（缺省 v0 为 75、v1 为 6）")
    e.add_argument("--weights", default=None)
    e.add_argument("--score", choices=SCORE_VERSIONS, default=DEFAULT_SCORE, help="终点打分版本（缺省 v1）")
    e.add_argument("--v1-values", choices=("absolute", "delta"), default="absolute", help="v1 的药水 / 遗物 / 金币项口径")
    e.add_argument("--name", default="export", help="导出子目录名（缺省 export；另起名不覆盖原导出）")
    c = sub.add_parser("compare")
    c.add_argument("a")
    c.add_argument("b")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        seeds = set(a.seeds.split(",")) if a.seeds else None
        return run_batch(a.beam, a.out, a.points, tuple(a.policy.split(",")), a.workers, a.max_options, seeds,
                         json.loads(a.weights) if a.weights else None, a.margin, a.retry_failed, a.points_from, a.score)
    if a.cmd == "export":
        global V1_VALUES
        V1_VALUES = a.v1_values
        summ, tsum = export(a.out, json.loads(a.weights) if a.weights else None, a.margin, a.score, a.name)
        print(json.dumps({"summary": summ, "timing": tsum}, ensure_ascii=False, indent=1))
        return 0
    return compare(a.a, a.b)


if __name__ == "__main__":
    sys.exit(main())
