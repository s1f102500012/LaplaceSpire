"""漏杀率诊断（--probe-floors，缺省关；只在开关打开时才被 import）。

在指定层把本层排序前的全部活着的候选（幸存的、按分淘汰的、去重淘汰的；战死 / 中止的不要）各自从该节点让策略头
tau=0 续打到局末：不分叉、不重试，走的是束宽 1、--no-fork、不开门控的同一条路径（expand_task + RoomCfg(max_room_children=1,
card_reward_fork=False, policy_gate=None)，策略状态从候选节点深拷贝），即与第 0 趟策略单趟逐步相同的打法。

探测层的取法（ProbePicker）：对每个探测层号 F，取「层号（本层幸存者的 floor）≥ F、与第一次 ≥ F 的那一层同一幕、且本层
至少有一个按分或去重淘汰的候选」的第一个束层；这一幕走完还没遇到就放弃（不跨幕顺延）。几个 F 落到同一层时只探测一次、
两个标签都记。纯「≥ F 的第一个束层」常常是 4 个候选全留（没有淘汰，量不到漏杀），所以加了「有淘汰」这一条。

续打与主束搜索隔离：
- 候选节点的快照 / 策略状态只读（expand_task 每条分支都深拷贝策略状态）；
- 同战缓存：每条续打从本层主缓存的一份副本起步、只往自己的副本里写，主缓存不变；
- 续打的真解场数单独记（leak_probes.jsonl 每条的 probe_solves、summary.json 的 leak_probe），不计入 used / --max-combats；
- 外壳复用主束搜索的进程池（不多开外壳），在层与层之间同步跑完再继续主循环。
"""
from __future__ import annotations

import os
import time

from .cache import CombatCache
from .expand import RoomCfg, expand_task
from .scoring import state_summary


def parse_floors(s):
    """'8,24,40' → [8, 24, 40]（去重、升序）；空 / None → None。"""
    if not s:
        return None
    out = sorted({int(x) for x in str(s).split(",") if x.strip()})
    if not out or min(out) < 1:
        raise ValueError("--probe-floors 要是正整数列表，如 8,24,40")
    return out


class ProbePicker:
    """探测层的选择状态机（纯逻辑，单元测试覆盖）。step(floor, act, n_pruned) 返回本层要记的探测标签（F 列表，空 = 不探测）。"""

    def __init__(self, floors):
        self.pending = list(floors)
        self.act_of = {}          # F → 第一次到达 ≥ F 那一层的幕
        self.done = {}            # F → 结果：探测到的层号 / "skipped"

    def step(self, floor, act, n_pruned):
        tags = []
        if floor is None:
            return tags
        for f in list(self.pending):
            if floor < f:
                continue
            if f not in self.act_of:
                self.act_of[f] = act
            if act != self.act_of[f]:
                self.done[f] = "skipped"
                self.pending.remove(f)
                continue
            if n_pruned > 0:
                tags.append(f)
                self.done[f] = floor
                self.pending.remove(f)
        return tags


def probe_room_cfg(cfg, game_mode):
    """续打用的 RoomCfg：与 --beam 1 --no-fork --policy-actor（不开门控）的第 0 趟相同。"""
    return RoomCfg(max_room_children=1, card_reward_fork=False, event_cap=2, preset=cfg.preset, game_mode=game_mode,
                   rest_heal_below=cfg.rest_heal_below, card_fork_top=cfg.card_fork_top, enchant_bonus=cfg.enchant_bonus,
                   card_fork_keep_skip=cfg.card_fork_keep_skip, shop_mode=cfg.shop_mode,
                   rest_heal_mid=cfg.rest_heal_mid, rest_heal_preboss=cfg.rest_heal_preboss,
                   policy_prior=cfg.policy_prior, policy_topk=cfg.policy_topk,
                   policy_actor=cfg.policy_actor, policy_gate=None, policy_kmax=cfg.policy_kmax,
                   policy_gate_act3=cfg.policy_gate_act3, policy_gate_ratio=cfg.policy_gate_ratio)


def rollout_to_end(sh, start, seed, cache_d, cat, hcat, rcfg, run_tag, repro, max_depth):
    """从一个停在地图界面的候选节点续打到局末（每层走地图候选第一名 = 策略最大，房内不分叉）。
    start：{data, actor, map_options, depth, obs}。返回结局 dict（不含快照等大字段）。"""
    t0 = time.time()
    cache = CombatCache()
    cache.d = dict(cache_d)
    data, actor, mopts, depth = start["data"], start["actor"], start["map_options"], start["depth"]
    last_obs = start.get("obs")
    solves = hits = rooms = 0
    status, reason = "map", None
    while True:
        if not mopts:
            status, reason = "aborted", "no_map_options"
            break
        if depth >= max_depth:
            status, reason = "depth_limit", None
            break
        depth += 1
        t = {"idx": 0, "depth": depth, "kind": "room", "seed": seed, "data": data, "map_key": mopts[0][0],
             "map_room_type": mopts[0][2], "run_id": f"{run_tag}-d{depth}", "repro_dir": repro, "actor": actor}
        r = expand_task(sh, t, cache.snapshot(), cat, hcat, rcfg)
        cache.merge([r], depth)
        solves += r.get("solves", 0)
        hits += r.get("hits", 0)
        rooms += 1
        lf = r["leaves"][0]
        status, reason = lf.get("status"), lf.get("reason")
        if lf.get("obs"):
            last_obs = lf["obs"]
        if status != "map":
            break
        data, actor, mopts = lf["data"], lf["actor"], lf["map_options"]
    st = state_summary(last_obs) if last_obs else {}
    end = (last_obs or {}).get("end") or {}
    out = {"status": status, "won": status == "won", "act": st.get("act"), "floor": st.get("floor"), "hp": st.get("hp"),
           "depth": depth, "rooms": rooms, "probe_solves": solves, "probe_cache_hits": hits,
           "death_room_type": end.get("deathRoomType"), "death_encounter": end.get("deathEncounter"),
           "death_event": end.get("deathEvent"), "wall_s": round(time.time() - t0, 2)}
    if reason:
        out["reason"] = str(reason)[:300]
    return out


def candidate_rec(n, keep, cutoff_mix):
    """一个候选的去留与分数分量。keep：survivor / beam_cut / dedup。"""
    ri = n.rank_info or {}
    avg = (n.cum_logp or 0.0) / n.n_pol if n.n_pol else 0.0
    r = {"branch_id": n.branch_id, "parent_id": n.parent_id, "keep": keep, "niche": n.niche if keep == "survivor" else None,
         "prune_reason": n.prune_reason, "dedup_winner_id": n.dup_of,
         "mix": ri.get("mix"), "mix_rank": ri.get("mix_rank"), "z_value": ri.get("z_value"), "z_total": ri.get("z_total"),
         "z_logp": ri.get("z_logp"),
         "value": None if n.value is None else round(n.value, 6),
         # v_full：排序用的 V；没有时（只剩一格可走，策略不接手）用另算的单动作价值头输出
         "value_single": None if n.value_single is None else round(n.value_single, 6),
         "v_full": round(n.value, 6) if n.value is not None else (None if n.value_single is None else round(n.value_single, 6)),
         "s_total": round((n.scores or {}).get("total", 0.0), 4),
         "avg_logp": round(avg, 6), "cum_logp": round(n.cum_logp or 0.0, 6), "n_pol": n.n_pol or 0,
         "hp": (n.state_after or {}).get("hp"), "map_room_type": n.map_room_type}
    if keep == "beam_cut" and cutoff_mix is not None and ri.get("mix") is not None:
        # 混合分不低于入选线却被截掉 = 同父上限挡下的
        r["cut_by_parent_cap"] = ri["mix"] >= cutoff_mix
    return r


def run_probes(pool, seed, character, depth, floor, act, tags, survivors, cut, dpruned, cache_d, cat, hcat, rcfg, out,
               run_tag, max_depth):
    """对本层全部活着的候选并发续打（任务按候选次序编号，结果与完成先后无关）。返回要写进 leak_probes.jsonl 的行与统计。"""
    mixes = [n.rank_info["mix"] for n in survivors if n.niche == "mix" and n.rank_info]
    cutoff = min(mixes) if mixes else None
    cands = [(n, "survivor") for n in survivors] + [(n, "beam_cut") for n in cut] + [(n, "dedup") for n in dpruned]
    cands = sorted(cands, key=lambda t: t[0].order)
    repro = os.path.join(out, "probe-repro")
    tasks = [{"idx": i, "start": {"data": n.data, "actor": n.actor, "map_options": n.map_options, "depth": n.depth, "obs": n.obs},
              "tag": f"{run_tag}-probe-{n.branch_id}"} for i, (n, _) in enumerate(cands)]
    t0 = time.time()
    res = pool.run(tasks, lambda sh, t: rollout_to_end(sh, t["start"], seed, cache_d, cat, hcat, rcfg, t["tag"], repro, max_depth))
    rows = []
    solves = 0
    for (n, keep), r in zip(cands, res):
        if r.get("error"):
            r = {"status": "probe_error", "won": False, "error": r["error"][:300], "probe_solves": 0}
        solves += r.get("probe_solves", 0)
        rows.append({"seed": seed, "character": character, "depth": depth, "floor": floor, "act": act, "probe_tags": tags,
                     "n_candidates": len(cands), "b_kept": len(survivors), **candidate_rec(n, keep, cutoff), "rollout": r})
    return rows, {"depth": depth, "floor": floor, "act": act, "tags": tags, "candidates": len(cands), "solves": solves,
                  "wall_s": round(time.time() - t0, 1)}
