"""束搜索选路的侦察加分（--scout-route W，缺省 0 = 关）。

在地图决策点（束里某个节点的候选下一格多于本层要展开的格数时），对每个候选格取经过它到本幕首领前的若干条路线（每格最多 per_cand 条、
总数最多 max_routes 条；路线来自 eval/scout_audit 的枚举：多打精英 / 多进商店 / 多走问号 / 多篝火各一条，再按列号补），逐条侦察：
战斗 debug_win_combat 强制判胜，其余界面交给 Balanced 启发式（与摸底相同，保证路线之间可比）。

一条路线的分 = Σ 每次选牌奖励里最高 card_val（含经验先验与 --card-bonus 补丁）超过门槛 thr 的部分 − λ × 期望战损
（按幕 × 遭遇类别的平均掉血表，search/data/act_damage_table.json）。候选格的分取经过它的路线里最好的一条；乘 W 加到原来的路线分上，
重排候选，再取前 map_cap 个展开。精英数不单独奖励。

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


def route_score(floors, act, cat, thr, lam):
    from .scoring import card_val
    dmg = damage_table().get(act, damage_table()[3])
    gain = 0.0
    for fl in floors:
        for cr in fl.get("card_rewards") or []:
            best = max((card_val({"id": c["id"], "upgrades": c.get("up") or 0, "rarity": c.get("rarity"), "type": c.get("type")}, cat)
                        for c in cr), default=0.0)
            gain += max(0.0, best - thr)
    loss = sum(dmg.get(enc_class(fl.get("encounter")), 0.0) for fl in floors if fl.get("encounter"))
    return gain - lam * loss, gain, loss


def scout_node(sh, data, options, cat, catalog, thr=4.3, lam=0.05, per_cand=3, max_routes=10):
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
            best = None
            for r in routes:
                pol = HeuristicPolicy("Balanced", catalog, seed="scout")
                floors, end = _scout(sh, pol, {"data": data}, r)
                n += 1
                if end.get("error"):
                    continue
                s, g, l = route_score(floors, act, cat, thr, lam)
                if best is None or s > best:
                    best = s
            key = f"{c[0]},{c[1]}"
            bonus[key] = round(best, 4) if best is not None else 0.0
        return {"bonus": bonus, "routes": n, "ms": round((time.time() - t0) * 1000)}
    except Exception as ex:
        return {"bonus": {}, "routes": 0, "ms": round((time.time() - t0) * 1000), "error": f"{type(ex).__name__}: {ex}"[:300]}


def rerank(options, bonus, w):
    """原来的候选 [(键, 坐标, 房型, 分)] 按 分 + w × 侦察分 重排（同分保持原次序）。"""
    idx = {o[1]: i for i, o in enumerate(options)}
    return sorted(options, key=lambda o: (-(o[3] + w * bonus.get(o[1], 0.0)), idx[o[1]]))
