"""整局束搜索 v0 的主循环（规格第 2、4、5 节）：按层同步推进、确定性归并、预算降级、输出。

- 束节点停在地图界面（导出的快照 data + 观测）；层号 = 离开房间的次数（第 8 节第 3 项实测与地图行对齐）。
- 每层：每个束节点取前 map_cap 个地图候选 → 任务 (父次序, 地图次序)，分给 W 个外壳进程并发展开；
  结果按任务编号归并（与完成先后无关）；同战缓存在层末按任务编号写回。
- 去重 → 四项评分 → 小生境配额截断到 B_cur；按层写 layers.jsonl。
- 有分支通关：本层收完后取 S_total 最高的通关分支结束；束空了：取最深、S_total 最高的终局分支。
- 结束后在一个外壳进程里从 reset 起照最终分支的动作键重走一遍（战斗全部走 cached_route），让外壳写出标准格式的
  局外轨迹与战斗日志（best_trajectory.*），并核对重走到的终局与搜索时一致。
"""
import json
import os
import queue
import shutil
import threading
import time
import traceback

from ..host_client.client import Shell, ShellError
from ..policies.heuristic import Catalog
from .cache import CombatCache
from .expand import CARD_FORK_TOP, REST_HEAL_BELOW, SHOP_MODE, SHOP_MODES, RoomCfg, expand_task
from .scoring import (DECK_COEF, ENCHANT_BONUS, RELIC_COEF, SURV_COEF, Cat, apply_valuation_knobs, dedup_key, deduplicate, key_text, node_scores, quotas_for, rank_diagnostics, rounded,
                      select_by_niches, state_summary)

MAX_DEPTH = 70
MAX_COMBATS = {4: 140, 6: 220}
MAP_CAP = {4: 2, 6: 3}


# ---------------------------------------------------------------- 预算与降级（纯函数，单元测试覆盖）

def degrade_stage(used, max_combats, prev=0):
    """按 used / max_combats 在层边界触发：≥70% → 1，≥85% → 2，≥100% → 3；只升不降。"""
    f = used / max_combats if max_combats else 0.0
    s = 3 if f >= 1.0 else 2 if f >= 0.85 else 1 if f >= 0.70 else 0
    return max(prev, s)


def layer_plan(beam_width, stage, spec_exact=True):
    """返回本层的 (B_cur, 地图分叉上限, 是否允许 card_reward 分叉, 房内叶子上限)。"""
    b_cur = beam_width if stage < 2 else (max(2, beam_width // 2) if stage == 2 else 1)
    map_cap = MAP_CAP.get(beam_width, 3 if beam_width >= 6 else 2)
    if stage >= 1:
        map_cap = min(map_cap, 2)
    if stage >= 3:
        map_cap = 1
    return b_cur, map_cap, stage < 1, (1 if stage >= 3 else 3)


# ---------------------------------------------------------------- 外壳进程池

class ShellPool:
    """W 个线程，每个线程独占一个长驻外壳进程。run(tasks, fn) 返回按任务下标排好的结果；与完成先后无关。
    外壳进程退出（RuntimeError）时换一个新进程把这个任务重做一次。必须在 guard.Guard 里创建与使用。"""

    def __init__(self, workers, out):
        self.workers = workers
        self.out = out
        self.shells = [None] * workers
        self.restarts = 0

    def _shell(self, i):
        if self.shells[i] is None or self.shells[i].proc.poll() is not None:
            self.shells[i] = Shell(os.path.join(self.out, f"shell-{i}.stderr.log"), logs_dir=os.path.join(self.out, "gamelogs"))
        return self.shells[i]

    def restart(self, i):
        try:
            if self.shells[i] is not None:
                self.shells[i].close()
        except Exception:
            pass
        self.shells[i] = None
        self.restarts += 1

    def run(self, tasks, fn):
        results = [None] * len(tasks)
        q = queue.Queue()
        for i in range(len(tasks)):
            q.put(i)

        def loop(w):
            while True:
                try:
                    i = q.get_nowait()
                except queue.Empty:
                    return
                for attempt in range(2):
                    try:
                        results[i] = fn(self._shell(w), tasks[i])
                        break
                    except Exception as e:
                        self.restart(w)
                        if attempt == 1:
                            results[i] = {"idx": i, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-2000:]}
        n = min(self.workers, len(tasks))
        ths = [threading.Thread(target=loop, args=(w,), daemon=True) for w in range(n)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        return results

    def recycle(self):
        """关掉全部外壳；下一次取用时各自起新进程（定期换新，长驻外壳的内存会涨）。不计入 restarts。"""
        self.close()
        self.recycles = getattr(self, "recycles", 0) + 1

    def close(self):
        for i, s in enumerate(self.shells):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
            self.shells[i] = None


# ---------------------------------------------------------------- 束节点

class Node:
    __slots__ = ("branch_id", "parent", "parent_id", "depth", "order", "status", "reason", "obs", "data", "map_options",
                 "map_action", "map_room_type", "actions", "combats", "forks", "scores", "dedup", "niche", "prune_reason",
                 "dup_of", "state_before", "state_after", "rank_in_layer", "niche_ranks", "beam_cutoff_score", "tel")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    def rec(self):
        end = (self.obs or {}).get("end") or {}
        r = {
            "branch_id": self.branch_id, "parent_id": self.parent_id, "depth": self.depth,
            "map_action": self.map_action, "map_room_type": self.map_room_type,
            "room_actions": self.actions, "combat_ids": [c["cid"] for c in self.combats or []],
            "dedup_key": key_text(self.dedup) if self.dedup is not None else None,
            "niche": self.niche, "prune_reason": self.prune_reason,
            "scores": rounded(self.scores) if self.scores else None,
            "state_before": self.state_before, "state_after": self.state_after,
            "room_decisions": self.forks,
            "rank_in_layer": self.rank_in_layer, "niche_ranks": self.niche_ranks,
        }
        if self.dup_of:
            r["dedup_winner_id"] = self.dup_of
        if self.prune_reason == "beam_cut":
            r["beam_cutoff_score"] = self.beam_cutoff_score
        if self.status in ("dead", "won", "aborted"):
            r["death_info"] = {"status": self.status, "reason": self.reason, "act": end.get("act"), "floor": end.get("floor"),
                               "room": end.get("room"), "room_type": end.get("deathRoomType"),
                               "encounter": end.get("deathEncounter"), "event": end.get("deathEvent")}
        return r


# ---------------------------------------------------------------- 一颗种子

KNOB_DEFAULTS = {"rest_heal_below": REST_HEAL_BELOW, "relic_coef": RELIC_COEF, "deck_coef": DECK_COEF,
                 "surv_coef": SURV_COEF, "dedup_by_total": False, "card_fork_top": CARD_FORK_TOP,
                 "enchant_bonus": ENCHANT_BONUS, "card_fork_keep_skip": False,
                 "oracle": None, "oracle_mode": "lin", "oracle_blend": 1.0,
                 "card_prior": None, "card_prior_weight": 1.0, "relic_prior": None, "relic_prior_weight": 1.0,
                 "rarity_fix": False, "stage2_keep_scale": False, "shop_mode": SHOP_MODE,
                 "card_bonus": None, "card_bonus_weight": 1.0,
                 "scout_route": 0.0, "scout_thr": 3.5, "scout_lambda": 0.02, "scout_per_cand": 3, "scout_max_routes": 10,
                 "scout_cap": 2.0, "scout_agg": "blend", "scout_gamma": 0.85,
                 "rest_heal_mid": None, "rest_heal_preboss": None, "scout_lock_width": False, "scout_loss_gamma": None,
                 "policy_prior": None, "policy_topk": 2}


class BeamConfig:
    def __init__(self, beam_width=4, max_combats=None, preset="auto", workers=3, spec_exact=True, max_depth=MAX_DEPTH,
                 rest_heal_below=REST_HEAL_BELOW, relic_coef=RELIC_COEF, deck_coef=DECK_COEF,
                 surv_coef=SURV_COEF, dedup_by_total=False, card_fork_top=CARD_FORK_TOP, enchant_bonus=ENCHANT_BONUS,
                 card_fork_keep_skip=False, oracle=None, oracle_mode="lin", oracle_blend=1.0, card_prior=None,
                 card_prior_weight=1.0, relic_prior=None, relic_prior_weight=1.0, rarity_fix=False, stage2_keep_scale=False,
                 shop_mode=SHOP_MODE, card_bonus=None, card_bonus_weight=1.0, scout_route=0.0, scout_thr=3.5,
                 scout_lambda=0.02, scout_per_cand=3, scout_max_routes=10, scout_cap=2.0, scout_agg="blend", scout_gamma=0.85,
                 rest_heal_mid=None, rest_heal_preboss=None, scout_lock_width=False, scout_loss_gamma=None,
                 policy_prior=None, policy_topk=2):
        self.beam_width = beam_width
        self.max_combats = max_combats or MAX_COMBATS.get(beam_width, 140 if beam_width <= 4 else 220)
        self.preset = preset
        self.workers = workers
        self.spec_exact = spec_exact
        self.max_depth = max_depth
        self.rest_heal_below = rest_heal_below
        self.relic_coef = relic_coef
        self.deck_coef = deck_coef
        self.surv_coef = surv_coef
        self.dedup_by_total = dedup_by_total
        self.card_fork_top = card_fork_top
        self.enchant_bonus = enchant_bonus
        self.card_fork_keep_skip = card_fork_keep_skip
        # 局外估值头排序（search/oracle.py）：oracle 是导出文件路径，缺省 None = 关
        self.oracle = oracle
        self.oracle_mode = oracle_mode
        self.oracle_blend = oracle_blend
        self.card_prior = card_prior
        self.card_prior_weight = card_prior_weight
        self.relic_prior = relic_prior
        self.relic_prior_weight = relic_prior_weight
        self.rarity_fix = rarity_fix
        self.stage2_keep_scale = stage2_keep_scale
        if shop_mode not in SHOP_MODES:
            raise ValueError(f"shop_mode 只能是 {SHOP_MODES}")
        self.shop_mode = shop_mode
        self.card_bonus = card_bonus                # --card-bonus：{牌: 加分} 文件
        self.card_bonus_weight = card_bonus_weight
        self.scout_route = scout_route              # --scout-route W：选路侦察加分的权重（0 = 关）
        self.scout_thr = scout_thr
        self.scout_lambda = scout_lambda
        self.scout_per_cand = scout_per_cand
        self.scout_max_routes = scout_max_routes
        self.scout_cap = scout_cap
        self.scout_agg = scout_agg
        self.scout_gamma = scout_gamma
        self.rest_heal_mid = rest_heal_mid          # --rest-heal-mid / --rest-heal-preboss：分档的休息血线
        self.rest_heal_preboss = rest_heal_preboss
        self.scout_lock_width = scout_lock_width    # --scout-lock-width：侦察只换格、不多展开，保留房型去重
        self.scout_loss_gamma = scout_loss_gamma    # --scout-loss-gamma：战损按步数衰减（缺省 None = 不衰减）
        self.policy_prior = policy_prior            # --policy-prior：策略头导出前缀（缺省 None = 关），见 search/policy_prior.py
        self.policy_topk = policy_topk

    def knobs(self):
        """取了非缺省值的估值开关（写进 summary.json；全取缺省时为空，摘要与改动前逐字相同）。"""
        out = {k: getattr(self, k) for k, d in KNOB_DEFAULTS.items() if getattr(self, k) != d}
        # 先验权重只在给了先验文件时有意义
        if not self.card_prior:
            out.pop("card_prior_weight", None)
        if not self.relic_prior:
            out.pop("relic_prior_weight", None)
        if not self.card_bonus:
            out.pop("card_bonus_weight", None)
        if not self.policy_prior:
            out.pop("policy_topk", None)
        if not self.scout_route:
            for k in ("scout_thr", "scout_lambda", "scout_per_cand", "scout_max_routes", "scout_cap", "scout_agg", "scout_gamma",
                      "scout_lock_width", "scout_loss_gamma"):
                out.pop(k, None)
        return out


def _write_jsonl(path, rows):
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def run_seed(pool, catalog_data, character, seed, game_mode, ascension, cfg, out_root):
    t0 = time.time()
    cat = apply_valuation_knobs(Cat(catalog_data), cfg.rarity_fix, cfg.card_prior, cfg.card_prior_weight,
                                cfg.relic_prior, cfg.relic_prior_weight, cfg.card_bonus, cfg.card_bonus_weight)
    scout_stats = {"nodes": 0, "routes": 0, "changes": 0, "errors": 0}
    scout_ms = 0
    hcat = Catalog(catalog_data)
    out = os.path.join(out_root, game_mode, character, seed)
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(out)
    layers_path = os.path.join(out, "layers.jsonl")
    combats_path = os.path.join(out, "combats.jsonl")
    repro = os.path.join(out, "repro")
    run_tag = f"{character}-{seed}-{game_mode}-A{ascension}-beam{cfg.beam_width}"
    B = cfg.beam_width
    cache = CombatCache()
    used = hits = rejected = 0
    stage = 0
    degrade_events = []
    layer_wall = []
    task_errors = []
    combat_stats = {"true": 0, "ok": 0, "mismatch": 0, "aborted": 0}
    best_terminal = None      # (排序键, 节点)
    oracle = None
    if cfg.oracle:
        from .oracle import BeamOracle, extend_tel
        oracle = BeamOracle(cfg.oracle, cfg.oracle_mode, cfg.oracle_blend, catalog_data)
    prior = None
    if cfg.policy_prior:
        # --policy-prior：模型全进程只加载一次（各外壳线程共用），每颗种子重置计数
        from .oracle import extend_tel  # noqa: F811  节点 tel 的累计口径与 --oracle 相同
        from .policy_prior import get_prior
        prior = get_prior(cfg.policy_prior, catalog_data)
        prior.reset_stats()
    winner = None
    order_counter = [0]

    def make_children(depth, tasks, results):
        kids = []
        for t, res in zip(tasks, results):
            if res.get("error"):
                task_errors.append({"depth": depth, "task": t["idx"], "error": res["error"]})
                kids.append(Node(branch_id=f"{depth}-{t['idx']}-err", parent=t.get("parent"),
                                 parent_id=t["parent"].branch_id if t.get("parent") else None, depth=depth, order=order_counter[0],
                                 status="aborted", reason=res["error"][:300], obs=None, actions=[], combats=[], forks=[],
                                 map_action=t.get("map_key"), map_room_type=t.get("map_room_type"),
                                 state_before=t.get("state_before")))
                order_counter[0] += 1
                continue
            for lf in res["leaves"]:
                bid = f"{depth}-{t['idx']}-{lf['leaf']}"
                n = Node(branch_id=bid, parent=t.get("parent"), parent_id=t["parent"].branch_id if t.get("parent") else None,
                         depth=depth, order=order_counter[0], status=lf.get("status"), reason=lf.get("reason"), obs=lf.get("obs"),
                         data=lf.get("data"), map_options=lf.get("map_options"), map_action=t.get("map_key"),
                         map_room_type=t.get("map_room_type"), actions=lf["actions"], combats=lf["combats"], forks=lf.get("room_decisions"),
                         state_before=t.get("state_before"))
                order_counter[0] += 1
                if oracle is not None or cfg.policy_prior:
                    n.tel = extend_tel(getattr(t.get("parent"), "tel", None), lf["combats"])
                if n.obs:
                    n.scores = node_scores(n.obs, cat, cfg.relic_coef, cfg.deck_coef, cfg.surv_coef, cfg.enchant_bonus)
                    n.state_after = state_summary(n.obs)
                    if n.status == "map":
                        n.dedup = dedup_key(n.obs)
                kids.append(n)
                # 本局全部真解的战斗日志（附分支与层号）
                rows = []
                for c in lf["combats"]:
                    if c["true_solve"] and c["log"]:
                        log = c["log"]
                        combat_stats["true"] += 1
                        combat_stats["ok"] += bool(log.get("terminal_summary_ok"))
                        combat_stats["mismatch"] += bool(log.get("mismatch"))
                        combat_stats["aborted"] += bool(log.get("abort"))
                        log["host_combat_id"] = log.get("combat_id")
                        log["combat_id"] = c["cid"]
                        log["branch_id"] = bid
                        log["depth"] = depth
                        rows.append(log)
                        c["log"] = None
                _write_jsonl(combats_path, rows)
        return kids

    def finish_layer(depth, kids, b_cur, extra):
        nonlocal winner, best_terminal
        alive = [k for k in kids if k.status == "map"]
        wins = [k for k in kids if k.status == "won"]
        ends = [k for k in kids if k.status in ("dead", "aborted")]
        for k in ends:
            k.prune_reason = "died" if k.status == "dead" else "aborted"
        for k in ends + wins:
            sc = k.scores["total"] if k.scores else -1e9
            key = (k.depth, sc, -k.order)
            if best_terminal is None or key > best_terminal[0]:
                best_terminal = (key, k)
        if oracle is not None:
            oracle.rescore([k for k in alive if k.scores])
        deduped, dpruned = deduplicate(alive, cfg.dedup_by_total)
        q = quotas_for(B, b_cur, game_mode, stage, cfg.stage2_keep_scale)
        survivors, cut = select_by_niches(deduped, b_cur, q)
        rank_diagnostics(deduped, survivors)
        for w in wins:
            w.niche = "won"
        pruned = sorted(dpruned + cut + ends, key=lambda n: n.order)
        ref = (survivors or wins or ends or [None])[0]
        rec = {"depth": depth, "act": (ref.state_after or {}).get("act") if ref else None,
               "floor": (ref.state_after or {}).get("floor") if ref else None,
               "raw_count": len(kids), "dedup_count": len(deduped), "b_cur": b_cur, "quotas": q, "stage": stage,
               "survivors": [n.rec() for n in survivors], "won": [n.rec() for n in sorted(wins, key=lambda n: n.order)],
               "pruned": [n.rec() for n in pruned]}
        rec.update(extra)
        _write_jsonl(layers_path, [rec])
        if wins:
            winner = max(wins, key=lambda n: ((n.scores or {}).get("total", -1e9), -n.order))
        # 释放不再需要的大字段（幸存者留着快照：既给下一层用，也给最终分支沿途的 best_snapshots 用）
        for n in pruned + wins:
            n.data = None
        return survivors

    # ---- 第 0 层：开局先古之民展开 ----
    rcfg = RoomCfg(max_room_children=3, card_reward_fork=True, event_cap=3, preset=cfg.preset, game_mode=game_mode,
                   rest_heal_below=cfg.rest_heal_below,
                   card_fork_top=cfg.card_fork_top, enchant_bonus=cfg.enchant_bonus,
                   card_fork_keep_skip=cfg.card_fork_keep_skip, shop_mode=cfg.shop_mode,
                   rest_heal_mid=cfg.rest_heal_mid, rest_heal_preboss=cfg.rest_heal_preboss,
                   policy_prior=cfg.policy_prior, policy_topk=cfg.policy_topk)
    root_task = {"idx": 0, "depth": 0, "kind": "root", "seed": seed, "run_id": f"{run_tag}-d0",
                 "reset": {"character": character, "seed": seed, "ascension": ascension, "game_mode": game_mode},
                 "repro_dir": repro, "parent": None, "state_before": None}
    lt = time.time()
    cache_ro = cache.snapshot()
    res = pool.run([root_task], lambda sh, t: expand_task(sh, t, cache_ro, cat, hcat, rcfg))
    cache.merge(res, 0)
    for r in res:
        used += r.get("solves", 0)
        hits += r.get("hits", 0)
        rejected += r.get("rejected", 0)
    kids = make_children(0, [root_task], res)
    beam = finish_layer(0, kids, B, {"tasks": 1})
    layer_wall.append(round(time.time() - lt, 3))
    depth = 0
    while beam and winner is None and depth < cfg.max_depth:
        depth += 1
        new_stage = degrade_stage(used, cfg.max_combats, stage)
        if new_stage != stage:
            degrade_events.append({"depth": depth, "stage": new_stage, "used": used})
            stage = new_stage
        b_cur, map_cap, crf, mrc = layer_plan(B, stage, cfg.spec_exact)
        rcfg = RoomCfg(max_room_children=mrc, card_reward_fork=crf, event_cap=2, preset=cfg.preset, game_mode=game_mode,
                   rest_heal_below=cfg.rest_heal_below,
                   card_fork_top=cfg.card_fork_top, enchant_bonus=cfg.enchant_bonus,
                   card_fork_keep_skip=cfg.card_fork_keep_skip, shop_mode=cfg.shop_mode,
                   rest_heal_mid=cfg.rest_heal_mid, rest_heal_preboss=cfg.rest_heal_preboss,
                   policy_prior=cfg.policy_prior, policy_topk=cfg.policy_topk)
        if cfg.scout_route:
            # --scout-route：候选下一格多于要展开的格数时，侦察各候选格的路线、按侦察分重排（见 search/scout_route.py）
            from .scout_route import lock_width, rerank, scout_node
            from ..policies.heuristic import PARAMS, route_scores
            def _cands(n):
                # 侦察时候选取本节点地图界面所有可走的下一格（rank_map_options 只留房型不同的至多 3 格），基础分同 rank_map_options
                trav = ((n.obs or {}).get("screen") or {}).get("travelable") or []
                coords = [f"{t['col']},{t['row']}" for t in trav]
                if len(coords) <= map_cap:
                    return None
                sc = route_scores(n.obs, coords, PARAMS["Balanced"])
                if cfg.policy_prior and n.map_options and n.map_options[0][1] in sc:
                    # 两者都开时先策略再侦察：策略选的第一名基础分抬到最高分 + 0.5，侦察加分再在这个次序上调整
                    sc[n.map_options[0][1]] = max(sc.values()) + 0.5
                known = {o[1]: o[2] for o in (n.map_options or [])}
                ttype = {f"{t['col']},{t['row']}": t.get("type") for t in trav}
                return [(f"map:{c}", c, known.get(c, ttype.get(c)), round(sc[c], 4)) for c in coords]
            need = [(n, c) for n in beam for c in [_cands(n)] if c]
            if need:
                ts = time.time()
                sres = pool.run([{"idx": i} for i in range(len(need))],
                                lambda sh, t: scout_node(sh, need[t["idx"]][0].data, need[t["idx"]][1], cat, catalog_data,
                                                         cfg.scout_thr, cfg.scout_lambda, cfg.scout_per_cand, cfg.scout_max_routes,
                                                         cfg.scout_cap, cfg.scout_agg, cfg.scout_gamma, cfg.scout_loss_gamma))
                scout_ms += round((time.time() - ts) * 1000)
                for (n, cands), r in zip(need, sres):
                    r = r or {}
                    scout_stats["nodes"] += 1
                    scout_stats["routes"] += r.get("routes", 0)
                    bonus = r.get("bonus") or {}
                    failed = bool(r.get("error")) or "bonus" not in r
                    new = rerank(cands, bonus, cfg.scout_route) if not failed else list(n.map_options or [])
                    if cfg.scout_lock_width and not failed:
                        new = lock_width(new, len((n.map_options or [])[:map_cap]))
                    changed = {o[1] for o in new[:map_cap]} != {o[1] for o in (n.map_options or [])[:map_cap]}
                    scout_stats["changes"] += int(changed)
                    scout_stats["errors"] += int(failed)
                    _write_jsonl(os.path.join(out, "scout.jsonl"), [{
                        "depth": depth, "branch_id": n.branch_id, "candidates": [o[1] for o in cands],
                        "before": [o[1] for o in (n.map_options or [])[:map_cap]], "bonus": bonus, "routes": r.get("routes", 0),
                        "after": [o[1] for o in new[:map_cap]], "changed": changed,
                        **({"error": r.get("error") or r.get("trace", "")[:300]} if failed else {})}])
                    n.map_options = new
        tasks = []
        for parent_rank, node in enumerate(beam):
            for act_rank, (key, coord, rtype, score) in enumerate((node.map_options or [])[:map_cap]):
                tasks.append({"idx": len(tasks), "depth": depth, "kind": "room", "seed": seed, "data": node.data,
                              "map_key": key, "map_room_type": rtype, "run_id": f"{run_tag}-d{depth}-t{len(tasks)}",
                              "repro_dir": repro, "parent": node, "parent_rank": parent_rank, "act_rank": act_rank,
                              "state_before": node.state_after,
                              **({"tel_base": getattr(node, "tel", None) or []} if cfg.policy_prior else {})})
        if not tasks:
            break
        lt = time.time()
        cache_ro = cache.snapshot()
        res = pool.run(tasks, lambda sh, t: expand_task(sh, t, cache_ro, cat, hcat, rcfg))
        cache.merge(res, depth)
        lsolves = lhits = 0
        for r in res:
            lsolves += r.get("solves", 0)
            lhits += r.get("hits", 0)
            rejected += r.get("rejected", 0)
        used += lsolves
        hits += lhits
        kids = make_children(depth, tasks, res)
        for n in beam:
            n.obs = None
        beam = finish_layer(depth, kids, b_cur, {"tasks": len(tasks), "map_cap": map_cap, "card_reward_fork": crf,
                                                 "max_room_children": mrc, "solves": lsolves, "cache_hits": lhits,
                                                 "solves_cum": used})
        layer_wall.append(round(time.time() - lt, 3))

    final = winner or (best_terminal[1] if best_terminal else None)
    if final is None and beam:
        final = max(beam, key=lambda n: (n.scores["total"], -n.order))
    search_ms = round((time.time() - t0) * 1000)

    # ---- 沿最终分支重走，写标准格式的局外轨迹 ----
    traj = trajectory_replay(pool, final, character, seed, game_mode, ascension, cfg, out, run_tag) if final else {"ok": False}

    st = (final.state_after or {}) if final else {}
    end = ((final.obs or {}).get("end") or {}) if final else {}
    summary = {
        "seed": seed, "character": character, "game_mode": game_mode, "ascension": ascension, "beam_width": B,
        "max_combats": cfg.max_combats, "spec_exact": cfg.spec_exact,
        "won": bool(winner), "best_act": st.get("act"), "best_floor": st.get("floor"), "best_hp": st.get("hp"),
        "depth_reached": final.depth if final else None, "final_status": final.status if final else None,
        "final_reason": final.reason if final else None,
        "death": {"room_type": end.get("deathRoomType"), "encounter": end.get("deathEncounter"), "event": end.get("deathEvent")},
        "total_combats_solved": used, "cache_hits": hits, "cache_rejected": rejected,
        "degrade_stage": stage, "degrade_events": degrade_events,
        "winner_branch_id": winner.branch_id if winner else None, "final_branch_id": final.branch_id if final else None,
        "combats_true": combat_stats["true"], "terminal_summary_ok": combat_stats["ok"], "mismatch_combats": combat_stats["mismatch"],
        "combat_aborts": combat_stats["aborted"], "task_errors": task_errors,
        "trajectory_replay": {k: v for k, v in traj.items() if k not in ("ms",)},
        "timing": {"wall_ms": round((time.time() - t0) * 1000), "search_ms": search_ms, "layer_wall_s": layer_wall,
                   "replay_ms": traj.get("ms"), "workers": cfg.workers, "shell_restarts": pool.restarts},
    }
    if cfg.knobs():
        summary["knobs"] = cfg.knobs()
    if cfg.scout_route:
        summary["scout"] = scout_stats
        summary["timing"]["scout_ms"] = scout_ms
    if prior is not None:
        summary["policy_prior"] = prior.stats()
        summary["timing"]["policy_prior_ms"] = round(prior.ms)
    if oracle is not None:
        st_o = oracle.stats()
        summary["timing"]["oracle_infer_ms"] = st_o.pop("infer_ms")  # 耗时放进 timing，摘要其余部分保持确定性
        summary["oracle"] = st_o
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    write_best_snapshots(final, out)
    return summary


def write_best_snapshots(final, out):
    """最终分支（通关或最深）沿途每层地图处的导出快照，gzip 压缩、每行一层：之后能 restore(data) 从任意一层起跑。"""
    import gzip
    if final is None:
        return 0
    n = 0
    with gzip.open(os.path.join(out, "best_snapshots.jsonl.gz"), "wt", encoding="utf-8") as f:
        for node in chain_of(final):
            if node.data is None:
                continue
            st = node.state_after or {}
            f.write(json.dumps({"depth": node.depth, "branch_id": node.branch_id, "act": st.get("act"), "floor": st.get("floor"),
                                "dominion": st.get("dominion"), "upcoming_boss": st.get("upcoming_boss"), "data": node.data},
                               ensure_ascii=False, separators=(",", ":")) + "\n")
            n += 1
    return n


def chain_of(node):
    ch = []
    while node is not None:
        ch.append(node)
        node = node.parent
    return list(reversed(ch))


def trajectory_replay(pool, final, character, seed, game_mode, ascension, cfg, out, run_tag):
    """从 reset 起照最终分支的动作键重走（战斗走 cached_route），外壳写出 <run_id>.macro.jsonl / .combat.jsonl，
    改名为 best_trajectory.*；核对重走后的状态摘要与搜索时一致。"""
    chain = chain_of(final)
    tdir = os.path.join(out, "traj-host")
    run_id = f"{run_tag}-best"

    def fn(sh, _):
        t0 = time.time()
        r = sh.call("reset", character=character, seed=seed, ascension=ascension, game_mode=game_mode, include_save=False,
                    run_id=run_id, log_dir=tdir)
        used = solved = 0
        for n in chain:
            routes = [c["route"] for c in n.combats or []]
            k = 0
            for key in n.actions:
                if key == "combat:solve":
                    kw = {"preset": cfg.preset, "extra": {"policy": "macro-beam-v0", "branch": n.branch_id}}
                    if k < len(routes) and routes[k]:
                        kw["cached_route"] = routes[k]
                    r = sh.call("solve_combat", **kw)
                    k += 1
                    if r["combat_log"].get("cached_route") == "used":
                        used += 1
                    else:
                        solved += 1
                else:
                    r = sh.call("step", action=key, extra={"policy": "macro-beam-v0", "branch": n.branch_id})
        got = state_summary(r["observation"])
        want = final.state_after
        # 改名之前先让外壳写尾记并关掉日志文件（否则外壳的日志流还开着，之后的记录会写进改名后的文件）；
        # 旧外壳没有 close_logs 命令，报 unknown_command 时照旧
        sh.call("close_logs", check=False)
        return {"ok": got == want, "screen": r["screen"], "cached_used": used, "resolved": solved,
                "diff": None if got == want else {k: [want.get(k), got.get(k)] for k in got if got.get(k) != (want or {}).get(k)},
                "ms": round((time.time() - t0) * 1000)}

    res = pool.run([None], fn)[0]
    for suf in ("macro", "combat"):
        src = os.path.join(tdir, f"{run_id}.{suf}.jsonl")
        if os.path.exists(src):
            os.replace(src, os.path.join(out, f"best_trajectory.{suf}.jsonl"))
    return res
