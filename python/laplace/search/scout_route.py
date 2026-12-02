"""束搜索选路的侦察加分（--scout-route W，缺省 0 = 关）。

在地图决策点（束里某个节点的候选下一格多于本层要展开的格数时），对每个候选格取经过它到本幕首领前的若干条路线（每格最多 per_cand 条、
总数最多 max_routes 条；路线来自 eval/scout_audit 的枚举：多打精英 / 多进商店 / 多走问号 / 多篝火各一条，再按列号补），逐条侦察：
战斗 debug_win_combat 强制判胜，其余界面交给 Balanced 启发式（与摸底相同，保证路线之间可比）。

一条路线的分 = Σ_k gamma^k × min(cap, 第 k 层选牌奖励里最高 card_val（含经验先验与 --card-bonus 补丁）超过门槛 thr 的部分)
− λ × 期望战损（按幕 × 遭遇类别的平均掉血表，search/data/act_damage_table.json；战损不衰减）。候选格的分按 agg 合并经过它的几条路线
（max / mean / blend = 0.5 最好 + 0.5 平均）；乘 W 加到原来的路线分上，重排候选，再取前 map_cap 个展开。精英数不单独奖励。
缺省 thr 3.5、cap 2.0、λ 0.02、blend、gamma 0.85；第一版的行为用 --scout-thr 4.3 --scout-lambda 0.05 --scout-agg max --scout-gamma 1 --scout-cap 0 复现。

确定性：侦察用固定种子的 Balanced、路线按固定规则选，同一快照重跑逐字相同。侦察失败（异常、路线走不通）就这个节点不加分并记日志。
调试命令的痕迹：侦察在恢复出来的快照上进行；正式的分支每次都从自己的快照恢复，外壳的 RunSnapshot 记着「取快照时是否用过调试命令」，
恢复时一并还原（正式快照里没有用过），所以侦察不会把正式轨迹的尾记标成 debug_used，也不改快照数据（为假时不写这个字段）。
"""
from __future__ import annotations

import json
import os
import time

_DMG = None


def damage_table():
    global _DMG
    if _DMG is None:
        with open(os.path.join(os.path.dirname(__file__), "data", "act_damage_table.json")) as f:
            _DMG = {int(a): v for a, v in json.load(f)["table"].items()}
    return _DMG


def enc_class(enc):
    e = enc or ""
    return "elite" if e.endswith("_ELITE") else "weak" if e.endswith("_WEAK") else "normal"


def routes_for_candidates(mp, here, cand_coords, per_cand=3, max_routes=10):
    """{候选格: [路线（格子列表，从候选格开始，到首领前）]}。"""
    from ..eval.scout_audit import ROUTE_KINDS, enumerate_paths, _submap
    m = dict(mp, nodes=[x for x in mp["nodes"] if x.get("type") != "Boss"])
    sub = _submap(m, here) if here else m
    paths, nodes = enumerate_paths(sub)
    types = lambda p: [nodes[k]["type"] for k in p]
    per = max(1, min(per_cand, max_routes // max(1, len(cand_coords))))
    out = {}
    for c in cand_coords:
        ps = [p for p in paths if p and p[0] == c]
        chosen = []
        for sc in ROUTE_KINDS.values():
            if ps:
                b = max(ps, key=lambda p: (sc(types(p)), [-x for x, _ in p]))
                if b not in chosen:
                    chosen.append(b)
        for p in ps:
            if p not in chosen:
                chosen.append(p)
        out[c] = chosen[:per]
    return out


def route_score(floors, act, cat, thr, lam, cap=None, gamma=1.0, loss_gamma=None):
    """路线分 = Σ_k gamma^k × min(cap, max(0, 第 k 层选牌奖励里最高 card_val − thr)) − lam × 期望战损（战损不衰减）。
    k 是这一层离当前格的步数减一（候选格本身 k = 0）；cap ≤ 0 或 None = 不封顶。"""
    from .scoring import card_val
    dmg = damage_table().get(act, damage_table()[3])
    gain = 0.0
    for k, fl in enumerate(floors):
        for cr in fl.get("card_rewards") or []:
            best = max((card_val({"id": c["id"], "upgrades": c.get("up") or 0, "rarity": c.get("rarity"), "type": c.get("type")}, cat)
                        for c in cr), default=0.0)
            x = max(0.0, best - thr)
            if cap is not None and cap > 0:
                x = min(cap, x)
            gain += (gamma ** k) * x
    # --scout-loss-gamma：给了就让战损也按 loss_gamma^k 衰减（缺省 None = 不衰减）
    loss = sum(((loss_gamma ** k) if loss_gamma is not None else 1.0) * dmg.get(enc_class(fl.get("encounter")), 0.0)
               for k, fl in enumerate(floors) if fl.get("encounter"))
    return gain - lam * loss, gain, loss


def aggregate(scores, agg="blend"):
    """经过同一候选格的几条路线的分怎么合：max = 最好一条；mean = 平均；blend = 0.5 × 最好 + 0.5 × 平均。"""
    if not scores:
        return None
    if agg == "max":
        return max(scores)
    if agg == "mean":
        return sum(scores) / len(scores)
    return 0.5 * max(scores) + 0.5 * sum(scores) / len(scores)


def scout_node(sh, data, options, cat, catalog, thr=3.5, lam=0.02, per_cand=3, max_routes=10, cap=2.0, agg="blend", gamma=0.85,
               loss_gamma=None):
    """一个束节点：恢复它的快照，侦察各候选格的路线。返回 {"bonus": {坐标串: 分}, "routes": n, "ms": 耗时, "error"?}。"""
    from ..eval.scout_audit import scout_route as _scout
    from ..policies.heuristic import HeuristicPolicy
    t0 = time.time()
    try:
        resp = sh.call("restore", data=data, run_id="scout-route", include_save=False)
        obs = resp.get("observation") or {}
        mp = obs.get("map") or {}
        here = mp.get("current")
        act = (obs.get("run") or {}).get("act") or 1
        cands = [tuple(int(v) for v in o[1].split(",")) for o in options]
        rs = routes_for_candidates(mp, here, cands, per_cand, max_routes)
        bonus, n, detail = {}, 0, {}
        for c, routes in rs.items():
            scores = []
            for r in routes:
                pol = HeuristicPolicy("Balanced", catalog, seed="scout")
                floors, end = _scout(sh, pol, {"data": data}, r)
                n += 1
                if end.get("error"):
                    continue
                scores.append(route_score(floors, act, cat, thr, lam, cap, gamma, loss_gamma)[0])
            best = aggregate(scores, agg)
            key = f"{c[0]},{c[1]}"
            bonus[key] = round(best, 4) if best is not None else 0.0
        return {"bonus": bonus, "routes": n, "ms": round((time.time() - t0) * 1000)}
    except Exception as ex:
        return {"bonus": {}, "routes": 0, "ms": round((time.time() - t0) * 1000), "error": f"{type(ex).__name__}: {ex}"[:300]}


def lock_width(new, width, limit=3):
    """--scout-lock-width：侦察重排后的全量次序 new（[(键, 坐标, 房型, 分)]）先按 rank_map_options 的同一套房型去重规则
    （scoring.diverse_pick）取至多 limit 格，再截断到原来要展开的格数 width——侦察只能换格，不多展开，也不破坏房型去重。"""
    from .scoring import diverse_pick
    by = {o[1]: o for o in new}
    keep = diverse_pick([o[1] for o in new], {o[1]: o[2] for o in new}, limit)
    return [by[c] for c in keep][:width]


def rerank(options, bonus, w):
    """原来的候选 [(键, 坐标, 房型, 分)] 按 分 + w × 侦察分 重排（同分保持原次序）。"""
    idx = {o[1]: i for i, o in enumerate(options)}
    return sorted(options, key=lambda o: (-(o[3] + w * bonus.get(o[1], 0.0)), idx[o[1]]))
