"""有限偏离重试：策略首选路线没通关时，按「偏离首选的步数」分层，换次选（或第 3 选）重打，直到通关或预算用完。

    python -m laplace.rl.policy_retry --ckpt <检查点目录> --seed-prefix DRX-DEFECT- --range 1-3 \\
        --max-routes 6 --max-dev 1 --out <输出目录>

小冒烟（先验外壳、检查点、快照恢复都通）：--range 101-102 --max-routes 3 --procs 2 --verify fork

做法（每颗种子）：
- 第 0 趟：局外决策全取策略首选（tau=0），记下每个策略步的候选（规范化键）、打分概率、所选、层数。
- 第 1 层：「只在某一步换成第 r 选（r = 2..--top-k），其余全走首选」。候选按排序方式取：
  prob（缺省）= 被换上的那个选择的概率从高到低；gap = 首选概率减被换上的概率从小到大。
- 第 d+1 层：在第 d 层已打过且没过的路线上再偏离一步，新偏离点必须在该路线最后一个偏离点之后
  （之前的步与父路线逐字相同，没必要再换）。多步偏离的排序分：prob = 各偏离被换上概率之积；gap = 各偏离概率差之和。
- 层与层严格先后：第 d 层的候选全部打完（或被 --max-per-depth 截住）才进第 d+1 层。找到通关路线就停。

续打方式（--fork）：
- snapshot（缺省）：外壳只允许在「离开房间之后的地图界面」取整局快照（tools/laplace-host/ShellSnapshot.cs），
  所以每条路线经过地图界面时在外壳里存一个快照槽位，同时深拷贝 Python 端的策略状态（战斗遥测、启发式底座的跳过记录、
  防打转计数、已走的策略步）。偏离第 k 步的路线从「父路线上策略步序号 ≤ k 的最后一个地图快照」恢复续打；
  第 k 步在房间里（卡牌奖励、事件、商店、休息处）时，会从进房前的地图重打这一个房间（战斗照样由求解器重解）。
  k 之前没有地图快照（如开局 Neow 事件）时从头开打。
- replay：每条路线都从头 reset，按记录的偏离计划走（偏离点之外取首选）。

两种方式都会核对「偏离点之前的策略步」与父路线逐字相同（候选键与所选），不同就记 prefix_mismatch。

策略输入 v4 的检查点（打分函数 wants_peek）：PEEK_SCREENS 里的策略步在打分之前照 rl/rollout.play_game(peek=True) 取一次外壳预看
（search/policy_actor.attach_peek，判定相同），与训练 / 评测口径一致；--no-peek 关掉。v3 及更早的检查点不取，行为不变。

只管策略头（policy.npz）的六类局外界面；其余界面走启发式底座，战斗走 solve_combat preset auto，与 laplace/rl/rollout.py 相同。
LHO- 前缀种子一律拒绝。宿主一律在 guard.Guard 的存档保护里跑；游戏本体在跑时不起宿主。
"""
from __future__ import annotations

import argparse
import copy
import heapq
import json
import math
import os
import sys
import time

MAX_PROCS = 128             # 每进程一个外壳、按种子并行；实际上限还取本机 CPU 数（main 里核对）
RANK_MODES = ("prob", "gap")
BUDGETS = (1, 2, 5, 10, 20, 40)


# ---------------------------------------------------------------- 纯逻辑（单元测试覆盖，不需要宿主）

def reject_holdout(seeds):
    """LHO- 前缀（留出集）直接拒绝：抛 HoldoutError。"""
    from ..data import holdout
    holdout.check(seeds, "policy_retry 种子")
    return list(seeds)


def expand_seeds(seeds=None, prefix=None, rng=None):
    """--seeds a,b,c 或 --seed-prefix P --range 1-3（三位补零：P001..P003）。"""
    out = []
    if seeds:
        out += [s.strip() for s in seeds.split(",") if s.strip()]
    if prefix:
        if not rng:
            raise ValueError("--seed-prefix 要配 --range（如 1-3）")
        lo, _, hi = rng.partition("-")
        lo, hi = int(lo), int(hi or lo)
        out += [f"{prefix}{i:03d}" for i in range(lo, hi + 1)]
    if not out:
        raise ValueError("没有种子：给 --seeds 或 --seed-prefix + --range")
    seen = set()
    return [s for s in out if not (s in seen or seen.add(s))]


def ranked_order(probs):
    """概率从高到低的下标次序；同概率取下标小的在前（与 tempered(tau=0) 取最大的规则一致）。"""
    return sorted(range(len(probs)), key=lambda i: (-probs[i], i))


def dev_info(step, rank):
    """第 rank 选（0 = 首选）在这一步上的信息；rank 超出候选数时返回 None。"""
    probs = step["probs"]
    order = ranked_order(probs)
    if rank >= len(order):
        return None
    top, sub = order[0], order[rank]
    return {"step": step["i"], "rank": rank, "floor": step.get("floor"), "screen": step.get("screen"),
            "key_from": step["keys"][top], "key_to": step["keys"][sub], "p_from": probs[top], "p_to": probs[sub]}


def route_score(devs, mode):
    """排序分（越小越先打）。prob：-(各偏离被换上的概率之积)；gap：各偏离（首选概率 - 被换上概率）之和。"""
    if mode == "prob":
        return -math.prod(d["p_to"] for d in devs)
    if mode == "gap":
        return sum(d["p_from"] - d["p_to"] for d in devs)
    raise ValueError(f"排序方式只能是 {RANK_MODES}")


def child_candidates(parent_devs, traj_steps, top_k, mode):
    """在一条路线（偏离列表 parent_devs、该路线实际走出的策略步 traj_steps）上再偏离一步的全部候选。
    新偏离点必须在 parent_devs 最后一个偏离点之后；每步考虑第 2..top_k 选。返回 [(排序分, 偏离列表)]，已排好序。"""
    last = parent_devs[-1]["step"] if parent_devs else -1
    out = []
    for st in traj_steps:
        if st["i"] <= last:
            continue
        for r in range(1, top_k):
            d = dev_info(st, r)
            if d is None:
                break
            devs = list(parent_devs) + [d]
            out.append((route_score(devs, mode), devs))
    out.sort(key=lambda x: (x[0], [(d["step"], d["rank"]) for d in x[1]]))
    return out


def plan_of(devs):
    """偏离列表 → {策略步序号: 名次}。"""
    return {d["step"]: d["rank"] for d in devs}


class Scheduler:
    """分层调度：第 0 趟 → 第 1 层（偏离 1 步）→ 第 2 层 …。纯逻辑，宿主端只管按 next() 打、打完 report()。

    max_routes：每颗种子最多路线数（含第 0 趟）；max_dev：最多偏离几步；top_k：每步最多考虑到第几选；
    max_per_depth：每层最多打几条（None = 不限；不限时第 1 层的候选通常就能吃光预算）。"""

    def __init__(self, max_routes, max_dev, top_k=2, mode="prob", max_per_depth=None):
        if mode not in RANK_MODES:
            raise ValueError(f"排序方式只能是 {RANK_MODES}")
        if top_k < 2:
            raise ValueError("--top-k 至少 2（只看首选就没有可换的）")
        self.max_routes, self.max_dev, self.top_k, self.mode = max_routes, max_dev, top_k, mode
        self.max_per_depth = max_per_depth
        self.routes = []             # 已发出的路线 {id, depth, parent, devs, score}
        self.pending = {}            # 深度 → [(排序分, 序号, 父路线, 偏离列表)] 的堆
        self.depth = 0
        self.played_at = {}          # 深度 → 已发出条数
        self.done = False            # 通关后停
        self.seen = set()
        self._seq = 0
        self.truncated = {}          # 深度 → 因预算 / 每层上限没打的候选数（结束时统计）

    def next(self):
        """下一条要打的路线（dict），没有了返回 None。"""
        if self.done or len(self.routes) >= self.max_routes:
            return None
        if not self.routes:
            return self._emit(0, None, [], 0.0)
        while self.depth <= self.max_dev:
            if self.depth == 0:
                self.depth = 1
                continue
            # 上一层（本层候选的父路线）没全部 report 之前，本层的候选还不齐：先等
            if any(r["depth"] < self.depth and not r.get("reported") for r in self.routes):
                return None
            heap = self.pending.get(self.depth) or []
            cap = self.max_per_depth
            if heap and (cap is None or self.played_at.get(self.depth, 0) < cap):
                score, _, parent, devs = heapq.heappop(heap)
                return self._emit(self.depth, parent, devs, score)
            # 本层打完（或到每层上限）：下一层的候选要等本层所有路线 report 之后才齐
            if any(r["depth"] <= self.depth and not r.get("reported") for r in self.routes):
                return None
            self.depth += 1
        return None

    def _emit(self, depth, parent, devs, score):
        r = {"id": len(self.routes), "depth": depth, "parent": parent, "devs": devs, "score": score}
        self.routes.append(r)
        self.played_at[depth] = self.played_at.get(depth, 0) + 1
        return r

    def report(self, route_id, steps, won):
        """路线打完：steps 是它实际走出的策略步（第 0 趟的记录格式）；没通关且还能再偏离就把子候选压进下一层。"""
        r = self.routes[route_id]
        r["reported"] = True
        if won:
            self.done = True
            return
        if r["depth"] >= self.max_dev:
            return
        heap = self.pending.setdefault(r["depth"] + 1, [])
        for score, devs in child_candidates(r["devs"], steps, self.top_k, self.mode):
            key = tuple((d["step"], d["rank"]) for d in devs)
            if key in self.seen:
                continue
            self.seen.add(key)
            self._seq += 1
            heapq.heappush(heap, (score, self._seq, route_id, devs))

    def leftover(self):
        """没打到的候选数（按深度）。"""
        return {d: len(h) for d, h in sorted(self.pending.items()) if h}


def summarize(results, max_dev):
    """每颗种子结果 → 汇总：第 0 趟通关数、加 1..max_dev 步偏离后的累计通关数、平均试了几条、总用时。"""
    n = len(results)
    ok = [r for r in results if not r.get("error")]
    out = {"seeds": n, "seed_errors": n - len(ok)}
    for d in range(max_dev + 1):
        out[f"won_dev_le_{d}"] = sum(1 for r in ok if r.get("won_depth") is not None and r["won_depth"] <= d)
    out["won_total"] = sum(1 for r in ok if r.get("won_depth") is not None)
    # 按预算：前 b 条路线内（含第 0 趟）通关的种子数。路线号从 0 连续编，通关路线号 + 1 = 用掉的条数
    out["won_within_routes"] = {str(b): sum(1 for r in ok if r.get("won_route") is not None and r["won_route"] + 1 <= b)
                                for b in BUDGETS}
    out["avg_routes"] = round(sum(len(r.get("routes") or []) for r in ok) / max(len(ok), 1), 2)
    out["total_wall_s"] = round(sum(r.get("wall_s") or 0 for r in results), 1)
    out["route_wall_s"] = round(sum(x.get("wall_s") or 0 for r in ok for x in r.get("routes") or []), 1)
    routes = [x for r in results for x in r.get("routes") or []]
    out["route_errors"] = sum(1 for x in routes if x.get("error"))
    out["prefix_mismatches"] = sum(1 for x in routes if x.get("prefix_mismatch"))
    out["restore_fallbacks"] = sum(1 for x in routes if (x.get("start") or {}).get("fallback"))
    out["restore_from_disk"] = sum(1 for x in routes if (x.get("start") or {}).get("via") == "data")
    out["seed_error_list"] = [{"seed": r["seed"], "routes": len(r.get("routes") or []), "error": r["error"]}
                              for r in results if r.get("error")]
    return out


# ---------------------------------------------------------------- 宿主端

class ForcingScorer:
    """包住策略打分函数：记每个策略步（候选、概率、所选、层数），并按计划把第 i 步改成第 r 选。
    返回给 NeuralPolicy 的分布：不改的步原样（tau=0 时它取最大，与首选一致）；改的步给独热，让它取被换上的那个。
    expect：父路线的策略步（核对偏离点之前是否逐字相同）；check_below：只核对序号小于它的步。"""

    def __init__(self, inner):
        self.inner = inner
        self.wants_tel = getattr(inner, "wants_tel", False)
        self.wants_peek = getattr(inner, "wants_peek", False)
        # 做药水取舍的检查点（potion_swap 且 potion_bc）：照样声明，NeuralPolicy 才把奖励界面的药水决策交给策略头（与 rollout 相同），
        # 否则会退回底座的稀有度规则，重试的第 0 条与 tau=0 单趟不是同一个策略
        self.potion_decisions = bool(getattr(inner, "potion_decisions", False))
        self.plan = {}
        self.n = 0
        self.steps = []
        self.expect = None
        self.check_below = -1
        self.mismatch = None
        self._ctx = {}

    def __call__(self, obs, screen, keys, fields, tel=None, peek=None):
        kw = {}
        if self.wants_tel:
            kw["tel"] = tel
        if self.wants_peek:
            kw["peek"] = peek
        probs = self.inner(obs, screen, keys, fields, **kw)
        if probs is None:
            return None
        probs = [float(x) for x in probs]
        i = self.n
        self.n += 1
        order = ranked_order(probs)
        rank = self.plan.get(i, 0)
        if rank >= len(order):
            rank = len(order) - 1
        chosen = order[rank]
        run = (obs.get("run") or {})
        st = {"i": i, "floor": run.get("floor"), "act": run.get("act"), "screen": screen, "keys": list(keys),
              "probs": probs, "chosen": chosen, "rank": rank}
        self.steps.append(st)
        if self.expect is not None and i < self.check_below and self.mismatch is None:
            e = self.expect[i] if i < len(self.expect) else None
            if e is None or e["keys"] != st["keys"] or e["chosen"] != chosen:
                self.mismatch = {"step": i, "floor": st["floor"], "screen": screen,
                                 "expected": None if e is None else {"keys": e["keys"], "chosen": e["chosen"]},
                                 "got": {"keys": st["keys"], "chosen": chosen}}
        if rank == 0:
            return probs
        return [1.0 if j == chosen else 0.0 for j in range(len(probs))]


class RunState:
    """一条路线在某个时刻的 Python 端全部状态（可深拷贝，打分函数与目录共享不拷）。"""

    def __init__(self, pol, scorer):
        self.pol = pol
        self.scorer = scorer
        self.max_floor = 0
        self.max_act = 1
        self.steps = 0
        self.combats = 0
        self.actions = []

    def clone(self, shared):
        memo = {id(o): o for o in shared}
        return copy.deepcopy(self, memo)


def _shared_objs(pol, inner):
    objs = [inner, pol.base.cat]
    if pol.base.empirical is not None:
        objs.append(pol.base.empirical)
    return objs


class SeedRunner:
    """一颗种子的路线执行。快照双份保存：外壳进程里的槽位（快）+ 导出数据落盘（snap_dir/<槽位>.json.gz）。
    外壳的 reset 会清空全部槽位（ShellProgram.cs 的 reset 分支 _slots.Clear()），外壳换新时槽位也全丢；
    这时按槽位恢复报 no_such_slot，改用盘上的导出数据恢复（restore data=…，并以同名槽位重新登记）。
    两样都失败时这条路线退回从头重放（start.fallback 记原因），不连累整颗种子。"""

    def __init__(self, sh, seed, prefix, catalog, inner, a, snap_dir=None):
        self.sh, self.seed, self.prefix, self.catalog, self.inner, self.a = sh, seed, prefix, catalog, inner, a
        self.run_id = f"DEFECT-{seed}-{a.mode}-A{a.asc}-retry"
        self.snaps = {}          # 路线号 → {策略步序号 n: (槽位, RunState)}（n = 取快照时已走的策略步数）
        self.slots = []
        self.snap_dir = snap_dir
        self.snap_bytes = 0
        self.reimports = 0

    def _snap_path(self, slot):
        return os.path.join(self.snap_dir, f"{slot}.json.gz")

    def take_snapshot(self, slot):
        """在外壳里取快照；有 snap_dir 时同时导出落盘。不在可取快照的点时抛 ShellError。"""
        import gzip
        r = self.sh.call("snapshot", slot=slot, export=self.snap_dir is not None)
        self.slots.append(slot)
        if self.snap_dir is not None:
            os.makedirs(self.snap_dir, exist_ok=True)
            p = self._snap_path(slot)
            with gzip.open(p + ".tmp", "wt", encoding="utf-8") as f:
                json.dump(r["data"], f, separators=(",", ":"))
            os.replace(p + ".tmp", p)
            self.snap_bytes += os.path.getsize(p)

    def restore_snapshot(self, slot):
        """按槽位恢复；槽位没了（no_such_slot）就用盘上的导出数据恢复。返回 (resp, 方式 slot|data)。失败抛异常。"""
        import gzip
        from ..host_client.client import ShellError
        try:
            return self.sh.call("restore", slot=slot, run_id=self.run_id, include_save=False), "slot"
        except ShellError as e:
            if e.code != "no_such_slot" or self.snap_dir is None or not os.path.exists(self._snap_path(slot)):
                raise
        with gzip.open(self._snap_path(slot), "rt", encoding="utf-8") as f:
            data = json.load(f)
        resp = self.sh.call("restore", data=data, slot=slot, run_id=self.run_id, include_save=False)
        self.reimports += 1
        return resp, "data"

    def reset_game(self):
        return self.sh.call("reset", character="DEFECT", seed=self.seed, ascension=self.a.asc, game_mode=self.a.mode,
                            include_save=False, run_id=self.run_id)

    def fresh_state(self):
        from ..policies.neural import NeuralPolicy
        scorer = ForcingScorer(self.inner)
        pol = NeuralPolicy(f"Neural:{self.prefix}@tau=0", self.catalog, seed=self.seed, scorer=scorer)
        return RunState(pol, scorer)

    def start(self, route, parents_steps):
        """返回 (resp, RunState, 起点描述)。"""
        a = self.a
        k = route["devs"][-1]["step"] if route["devs"] else None
        src = None
        if a.fork == "snapshot" and k is not None and route["parent"] is not None:
            table = self.snaps.get(route["parent"]) or {}
            ok = [n for n in table if n <= k]
            if ok:
                src = max(ok)
        start = None
        if src is not None:
            slot, st0 = self.snaps[route["parent"]][src]
            try:
                resp, how = self.restore_snapshot(slot)
                st = st0.clone(_shared_objs(st0.pol, self.inner))
                start = {"kind": "fork", "n_done": src, "floor": (resp["observation"].get("run") or {}).get("floor"),
                         "slot": slot, "via": how}
            except Exception as e:
                if type(e).__name__ == "ShellDied":
                    raise
                fallback = f"restore_failed {slot}: {e!r}"[:300]
        if start is None:
            st = self.fresh_state()
            resp = self.reset_game()
            start = {"kind": "reset", "n_done": 0, "floor": 0}
            if src is not None:
                start["fallback"] = fallback
        # 子路线继承父路线 n ≤ k 的快照（这些点之前的选择与父路线相同；从头重放的路线也一样）
        if a.max_dev > route["depth"]:
            par = (self.snaps.get(route["parent"]) or {}) if k is not None else {}
            self.snaps[route["id"]] = {n: v for n, v in par.items() if n <= k}
        st.scorer.plan = plan_of(route["devs"])
        st.scorer.expect = parents_steps
        st.scorer.check_below = k if k is not None else -1
        st.scorer.mismatch = None
        return resp, st, start

    def play(self, route, parents_steps, keep_snaps=True, check_below=None):
        """打一条路线到底。返回路线记录（含 steps 与完整选择序列）。"""
        from ..host_client.client import ShellError
        t0 = time.time()
        resp, st, start = self.start(route, parents_steps)
        if check_below is not None:
            st.scorer.check_below = check_below
        k = route["devs"][-1]["step"] if route["devs"] else -1
        take = keep_snaps and self.a.fork == "snapshot" and route["depth"] < self.a.max_dev
        err = None
        steps0 = st.steps
        pol, sh = st.pol, self.sh
        peek_on = self.peek_on()
        pk_stats = {}
        from ..search.policy_actor import attach_peek
        while st.steps - steps0 < self.a.max_steps:
            screen = resp["screen"]
            if screen in ("game_over", "aborted") or resp.get("aborted"):
                break
            run = (resp.get("observation") or {}).get("run") or {}
            st.max_floor = max(st.max_floor, int(run.get("floor") or 0))
            st.max_act = max(st.max_act, int(run.get("act") or 1))
            try:
                if screen == "combat":
                    r = sh.call("solve_combat", preset="auto", extra={"policy": "retry"})
                    st.combats += 1
                    pol.observe_combat(r["combat_log"])
                    st.actions.append("<solve_combat>")
                else:
                    if not resp.get("legal_actions"):
                        err = f"no_legal_actions:{screen}"
                        break
                    n = st.scorer.n
                    if take and screen == "map" and n > k and n not in self.snaps[route["id"]]:
                        try:
                            slot = f"r{route['id']}n{n}"
                            self.take_snapshot(slot)
                            self.snaps[route["id"]][n] = (slot, st.clone(_shared_objs(pol, self.inner)))
                        except ShellError:
                            pass         # 不在可取快照的点（如还没离开房间）：跳过
                    if peek_on:
                        attach_peek(sh, resp, self.inner, pk_stats)     # 策略输入 v4：与 rl/rollout.play_game(peek=True) 同一判定
                    key = pol.act(resp)
                    st.actions.append(key)
                    r = sh.call("step", action=key, extra={"policy": "retry"})
            except ShellError as e:
                err = f"{e.code}: {e.message}"
                break
            resp = r
            st.steps += 1
        o = resp.get("observation") or {}
        run, end = o.get("run") or {}, o.get("end") or {}
        st.max_floor = max(st.max_floor, int(run.get("floor") or 0))
        st.max_act = max(st.max_act, int(run.get("act") or 1))
        won = bool(end.get("victory"))
        steps = st.scorer.steps
        return {"id": route["id"], "depth": route["depth"], "parent": route["parent"], "devs": route["devs"],
                "score": route["score"], "start": start, "won": won, "max_floor": st.max_floor, "max_act": st.max_act,
                "floor": run.get("floor"), "death": end.get("deathEncounter") or end.get("deathEvent"),
                "policy_steps": len(steps), "combats": st.combats, "prefix_mismatch": st.scorer.mismatch, "error": err,
                "aborted": resp.get("aborted") or end.get("abortReason"), "wall_s": round(time.time() - t0, 2),
                **({"peek_n": pk_stats.get("n", 0), "peek_err": pk_stats.get("err", 0),
                    "peek_err_codes": pk_stats.get("err_codes") or {}} if peek_on else {}),
                "_steps": steps, "_actions": st.actions}

    def peek_on(self):
        """策略要外壳预看（v4 检查点，打分函数 wants_peek）且没给 --no-peek 时取预看；v3 及更早的检查点行为不变。"""
        return bool(getattr(self.inner, "wants_peek", False)) and not getattr(self.a, "no_peek", False)

    def drop_all(self):
        for s in self.slots:
            try:
                self.sh.call("drop", slot=s)
            except Exception:
                pass
        self.slots, self.snaps = [], {}
        if self.snap_dir is not None:
            import shutil
            shutil.rmtree(self.snap_dir, ignore_errors=True)


def _public(rec):
    return {k: v for k, v in rec.items() if not k.startswith("_")}


def _steps_brief(steps):
    return [{"i": s["i"], "floor": s["floor"], "act": s["act"], "screen": s["screen"], "keys": s["keys"],
             "probs": [round(p, 6) for p in s["probs"]],
             "chosen": s["chosen"]} for s in steps]


def verify_continuation(runner, r0, how):
    """确定性核对：how=fork 从第 0 趟中间的地图快照恢复、全取首选续打；how=replay 从头重打第 0 趟。
    逐步比对策略步（候选键、所选、概率）与结局。"""
    table = runner.snaps.get(0) or {}
    if how == "fork":
        if not table:
            return {"how": how, "skipped": "no_snapshot"}
        ns = sorted(table)
        n_mid = ns[len(ns) // 2]
        fake = {"id": -1, "depth": 0, "parent": 0, "devs": [{"step": n_mid, "rank": 0, "p_to": 1, "p_from": 1}], "score": 0}
    else:
        fake = {"id": -1, "depth": 0, "parent": None, "devs": [], "score": 0}
    saved_fork = runner.a.fork
    if how == "replay":
        runner.a.fork = "replay"
    try:
        rec = runner.play(fake, r0["_steps"], keep_snaps=False, check_below=10 ** 9)
    finally:
        runner.a.fork = saved_fork
    a_steps, b_steps = r0["_steps"], rec["_steps"]
    first_diff = None
    for i in range(max(len(a_steps), len(b_steps))):
        x = a_steps[i] if i < len(a_steps) else None
        y = b_steps[i] if i < len(b_steps) else None
        if x is None or y is None or x["keys"] != y["keys"] or x["chosen"] != y["chosen"] or x["probs"] != y["probs"]:
            first_diff = {"step": i, "floor_a": x and x["floor"], "floor_b": y and y["floor"]}
            break
    return {"how": how, "start": rec["start"], "steps_a": len(a_steps), "steps_b": len(b_steps), "first_diff": first_diff,
            "same_result": (rec["won"], rec["max_floor"]) == (r0["won"], r0["max_floor"]), "won_b": rec["won"],
            "max_floor_b": rec["max_floor"], "wall_s": rec["wall_s"], "prefix_mismatch": rec["prefix_mismatch"]}


_SCORER = {}


def run_seed(args):
    """一颗种子（子进程里跑）：起外壳 → 分层打路线 → 写 <out>/seeds/<种子>.json。"""
    seed, a = args
    from ..host_client.client import ShellDied
    from ..host_client.runner import _close_quietly, _new_shell, load_catalog
    from ..models.policy_np import load_policy
    t0 = time.time()
    prefix = os.path.join(a.ckpt, "policy")
    out_p = os.path.join(a.out, "seeds", f"{seed}.json")
    res = {"seed": seed, "checkpoint": os.path.basename(os.path.normpath(a.ckpt)), "mode": a.mode, "fork": a.fork,
           "params": {"max_routes": a.max_routes, "max_dev": a.max_dev, "top_k": a.top_k, "rank": a.rank,
                      "max_per_depth": a.max_per_depth, "no_peek": bool(getattr(a, "no_peek", False))},
           "route0": None, "routes": [], "won_route": None, "won_depth": None, "winning_choices": None, "error": None}
    sh = None

    def flush():
        res["wall_s"] = round(time.time() - t0, 2)
        os.makedirs(os.path.dirname(out_p), exist_ok=True)
        with open(out_p + ".tmp", "w") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        os.replace(out_p + ".tmp", out_p)

    try:
        sh = _new_shell(os.path.join(a.scratch, seed), 0)
        catalog = load_catalog(sh, a.scratch, a.catalog)
        inner = _SCORER.get(prefix)
        if inner is None:
            _SCORER.clear()
            inner = _SCORER[prefix] = load_policy(prefix, catalog=catalog)
        runner = SeedRunner(sh, seed, prefix, catalog, inner, a,
                            snap_dir=os.path.join(a.scratch, seed, "snaps") if a.fork == "snapshot" else None)
        sched = Scheduler(a.max_routes, a.max_dev, a.top_k, a.rank, a.max_per_depth)
        recs = {}
        while True:
            route = sched.next()
            if route is None:
                break
            parent_steps = recs[route["parent"]]["_steps"] if route["parent"] is not None else None
            for attempt in range(3):
                try:
                    rec = runner.play(route, parent_steps)
                    break
                except ShellDied as e:
                    # 外壳进程没了：换一个新外壳重打这条路线（槽位全丢，靠盘上的导出数据恢复）
                    res["shell_restarts"] = res.get("shell_restarts", 0) + 1
                    print(json.dumps({"seed": seed, "route": route["id"], "shell_died": repr(e)[:200]}, ensure_ascii=False),
                          flush=True)
                    _close_quietly(sh)
                    if attempt == 2:
                        raise
                    sh = runner.sh = _new_shell(os.path.join(a.scratch, seed), attempt + 1)
            recs[route["id"]] = rec
            res["routes"].append(_public(rec))
            if route["id"] == 0:
                res["route0"] = {"won": rec["won"], "max_floor": rec["max_floor"], "steps": _steps_brief(rec["_steps"])}
                if a.verify != "none" and not rec["won"]:
                    res["verify"] = [verify_continuation(runner, rec, h) for h in
                                     (("fork", "replay") if a.verify == "both" else (a.verify,))]
            print(json.dumps({"seed": seed, "route": rec["id"], "depth": rec["depth"],
                              "devs": [(d["step"], d["rank"], d["floor"], d["screen"]) for d in rec["devs"]],
                              "start": rec["start"], "won": rec["won"], "max_floor": rec["max_floor"],
                              "wall_s": rec["wall_s"], "prefix_mismatch": bool(rec["prefix_mismatch"]),
                              "error": rec["error"]}, ensure_ascii=False), flush=True)
            if rec["error"] or rec["aborted"]:
                sched.report(route["id"], [], False)        # 出错的路线不再往下展开
            else:
                sched.report(route["id"], rec["_steps"], rec["won"])
            if rec["won"]:
                res["won_route"], res["won_depth"] = rec["id"], rec["depth"]
                res["winning_choices"] = {"policy_steps": [{"i": s["i"], "floor": s["floor"], "screen": s["screen"],
                                                            "key": s["keys"][s["chosen"]], "rank": s["rank"]}
                                                           for s in rec["_steps"]],
                                          "actions": rec["_actions"]}
            flush()
        res["leftover_candidates"] = sched.leftover()
        res["snap_bytes"], res["snap_reimports"] = runner.snap_bytes, runner.reimports
        runner.drop_all()
    except Exception as e:      # 记到这颗种子上，不连累别的种子；逐条输出里单独打一行
        import traceback
        res["error"] = repr(e)[:400]
        res["error_trace"] = traceback.format_exc()[-2000:]
        print(json.dumps({"seed": seed, "seed_error": res["error"], "routes_done": len(res["routes"])}, ensure_ascii=False),
              flush=True)
    finally:
        _close_quietly(sh)
    flush()
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ckpt", required=True, help="检查点目录（含 policy.npz / policy.json；只读）")
    ap.add_argument("--seeds", default=None, help="逗号分隔的种子")
    ap.add_argument("--seed-prefix", default=None, help="种子前缀，如 DRX-DEFECT-")
    ap.add_argument("--range", default=None, help="配 --seed-prefix 的编号范围，如 1-3")
    ap.add_argument("--max-routes", type=int, default=20, help="每颗种子最多路线数（含第 0 趟）")
    ap.add_argument("--max-dev", type=int, default=2, help="最多偏离几步")
    ap.add_argument("--top-k", type=int, default=2, help="每步最多考虑到第几选（2 = 只换次选；3 = 次选与第 3 选）")
    ap.add_argument("--rank", choices=RANK_MODES, default="prob",
                    help="prob：被换上的选择概率从高到低（多步取乘积）；gap：首选与被换上的概率差从小到大（多步取和）")
    ap.add_argument("--max-per-depth", type=int, default=None, help="每层最多打几条（缺省不限）")
    ap.add_argument("--procs", type=int, default=3, help=f"并发种子数（每个一个外壳；≤ {MAX_PROCS} 且 ≤ 本机 CPU 数）")
    ap.add_argument("--fork", choices=("snapshot", "replay"), default="snapshot")
    ap.add_argument("--verify", choices=("none", "fork", "replay", "both"), default="none",
                    help="第 0 趟没过时额外打一遍做确定性核对（fork：中间地图快照续打；replay：从头重打）")
    ap.add_argument("--mode", default="Dread")
    ap.add_argument("--asc", type=int, default=10)
    ap.add_argument("--max-steps", type=int, default=4000)
    ap.add_argument("--no-peek", action="store_true",
                    help="v4 检查点也不取外壳预看（缺省：打分函数要预看时照 rl/rollout 的 peek=True 在 PEEK_SCREENS 的策略步取）")
    ap.add_argument("--catalog", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--scratch", default=None, help="外壳日志与目录缓存（缺省 <out>/scratch）")
    a = ap.parse_args(argv)
    cap = min(MAX_PROCS, os.cpu_count() or 1)
    if not 1 <= a.procs <= cap:
        raise SystemExit(f"--procs 要在 1..{cap}（≤ {MAX_PROCS} 且 ≤ 本机 CPU 数）")
    if a.max_routes < 1 or a.max_dev < 0:
        raise SystemExit("--max-routes ≥ 1，--max-dev ≥ 0")
    if a.top_k < 2:
        raise SystemExit("--top-k 至少 2")
    seeds = reject_holdout(expand_seeds(a.seeds, a.seed_prefix, a.range))
    a.ckpt = os.path.abspath(a.ckpt)
    a.out = os.path.abspath(a.out)
    a.scratch = os.path.abspath(a.scratch or os.path.join(a.out, "scratch"))
    a.catalog = os.path.abspath(a.catalog) if a.catalog else None
    if not os.path.exists(os.path.join(a.ckpt, "policy.npz")):
        raise SystemExit(f"{a.ckpt} 里没有 policy.npz")
    os.makedirs(a.scratch, exist_ok=True)

    import multiprocessing as mp

    from ..host_client import guard
    t0 = time.time()
    procs = min(a.procs, len(seeds))
    with guard.Guard(f"policy-retry {a.out}") as g:
        if procs == 1:
            results = [run_seed((s, a)) for s in seeds]
        else:
            with mp.get_context("spawn").Pool(procs) as pool:
                results = list(pool.imap_unordered(run_seed, [(s, a) for s in seeds]))
    results.sort(key=lambda r: r["seed"])
    summ = summarize(results, a.max_dev)
    summ.update(elapsed_s=round(time.time() - t0, 1), guard_ok=g.ok, checkpoint=os.path.basename(a.ckpt),
                per_seed=[{"seed": r["seed"], "routes": len(r["routes"]), "won_route": r["won_route"],
                           "won_depth": r["won_depth"], "route0_max_floor": (r["route0"] or {}).get("max_floor"),
                           "best_floor": max([x["max_floor"] for x in r["routes"]] or [0]),
                           "wall_s": r.get("wall_s"), "error": r["error"]} for r in results])
    with open(os.path.join(a.out, "summary.json"), "w") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in summ.items() if k != "per_seed"}, ensure_ascii=False))
    for r in results:
        if r.get("error"):
            print(f"种子级错误 {r['seed']}（打了 {len(r['routes'])} 条）：{r['error']}", file=sys.stderr)
    if not g.ok:
        print("存档比对有差异：\n" + "\n".join(g.report), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
