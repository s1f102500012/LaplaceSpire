"""规格第 8 节 4 个不确定项的最小实验（都经 guard 保护层运行）。

python3 -m laplace.search.probes --out ../target/macro-beam/probes [--only 1,2,3,4]

1. 没 reset 过的进程载入导出的快照后 solve_combat 是否照常返回完整战斗日志（与导出方进程的同一场逐项对比）。
2. include_save 开 / 关时每步往返的字节数；player.saved 的体积。
3. 同种子不同策略的整局里，换幕时的层号（离开房间次数）是否对齐。
4. solve_combat 的响应里有没有可回放的路线（return_route）；cached_route 命中 / 拒绝的行为。
结果打印成 JSON，并写到 OUT/probes.json。
"""
import argparse
import json
import os
import statistics
import time

from ..host_client.client import Shell
from ..host_client import guard
from ..policies.heuristic import HeuristicPolicy

CH, SEED = "IRONCLAD", "PROBE-1"


def catalog_of(sh, out):
    path = os.path.join(out, "catalog.json")
    if not os.path.exists(path):
        sh.call("catalog", out=path)
    with open(path) as f:
        return json.load(f)


def drive(sh, resp, pol, until, solve_kw=None, limit=400):
    """用策略走，直到 until(resp) 为真；战斗用 solve_combat。返回 (resp, 战斗日志列表)。"""
    logs = []
    for _ in range(limit):
        if until(resp) or resp["screen"] in ("game_over", "aborted"):
            return resp, logs
        if resp["screen"] == "combat":
            resp = sh.call("solve_combat", preset="auto", **(solve_kw or {}))
            logs.append(resp["combat_log"])
        else:
            key = pol.act(resp, peek=lambda q: sh.call("peek", queries=q))
            resp = sh.call("step", action=key)
    raise RuntimeError("走太多步")


def to_map(resp):
    return resp["screen"] == "map"


def first_monster(sh, resp):
    r = sh.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])
    nodes = r["results"][0]["nodes"]
    for n in nodes:
        if n.get("roomType") == "Monster":
            return n
    return None


COMPARE = ("live_outcome", "live_won", "kernel_outcome", "terminal_summary_ok", "at_combat_end", "afterPostCombat", "encounter",
           "solver_claim", "solver_hp_lost", "mismatch", "potions_used", "start")


def probe1_4(out, cat):
    res = {}
    with Shell(os.path.join(out, "p1-a.stderr.log")) as a:
        pol = HeuristicPolicy("Balanced", cat, seed=SEED)
        r = a.call("reset", character=CH, seed=SEED, ascension=10, game_mode="Standard", include_save=False)
        r, _ = drive(a, r, pol, to_map)
        snap = a.call("snapshot", slot="m0", export=True)
        data = snap["data"]
        res["snapshot_export_bytes"] = a.last_resp_bytes
        # 进第一个普通战斗格（peek 看房型）
        r2 = a.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])
        mons = [n for n in r2["results"][0]["nodes"] if n.get("roomType") == "Monster"]
        others = [n for n in r2["results"][0]["nodes"] if n.get("roomType") != "Monster"]
        assert mons, r2
        coord = mons[0]["coord"]
        r = a.call("step", action=f"map:{coord}")
        assert r["screen"] == "combat", r["screen"]
        obs_combat = r["observation"]
        la = a.call("solve_combat", preset="auto", return_route=True)
        log_a = la["combat_log"]
        res["4_route_in_response_without_flag"] = "见 3 号：不加 return_route 时 combat_log 没有 route"
        res["4_route_returned"] = bool(log_a.get("route"))
        res["4_route_segments"] = len((log_a.get("route") or {}).get("segments") or [])
        res["4_route_bytes"] = len(json.dumps(log_a.get("route")))
        # 同进程恢复后不带 return_route：combat_log 里没有 route
        a.call("restore", slot="m0")
        r = a.call("step", action=f"map:{coord}")
        lb = a.call("solve_combat", preset="auto")
        res["4_no_flag_has_route"] = "route" in lb["combat_log"]
        res["4_actions_key_in_log"] = [k for k in lb["combat_log"] if "action" in k]
        # 第二场战斗的路线，给 3 号做「误用」用：走到下一场战斗
        a.call("restore", slot="m0")
        r = a.call("step", action=f"map:{coord}")
        a.call("solve_combat", preset="auto")
        r = a.call("observe")
    with Shell(os.path.join(out, "p1-b.stderr.log")) as b:
        # 1 号：新进程不 reset，直接载入导出的快照
        r = b.call("restore", data=data)
        res["1_restore_screen"] = r["screen"]
        r = b.call("step", action=f"map:{coord}")
        res["1_obs_equal_at_combat"] = {k: r["observation"].get(k) == obs_combat.get(k) for k in ("run", "player", "map", "rng", "screen")}
        t0 = time.time()
        lb = b.call("solve_combat", preset="auto", return_route=True)["combat_log"]
        res["1_solve_wall_s"] = round(time.time() - t0, 3)
        res["1_log_keys_missing_vs_a"] = sorted(set(log_a) - set(lb))
        res["1_fields_equal"] = {k: log_a.get(k) == lb.get(k) for k in COMPARE}
        res["1_route_equal"] = log_a.get("route") == lb.get("route")
        res["1_combat_id"] = [log_a.get("combat_id"), lb.get("combat_id")]
        # 4 号：cached_route 命中
        b.call("restore", data=data)
        b.call("step", action=f"map:{coord}")
        t0 = time.time()
        lc = b.call("solve_combat", preset="auto", cached_route=log_a["route"], return_route=True)["combat_log"]
        res["4_cached_wall_s"] = round(time.time() - t0, 3)
        res["4_cached_status"] = lc.get("cached_route")
        res["4_cached_fields_equal"] = {k: log_a.get(k) == lc.get(k) for k in COMPARE}
        res["4_cached_t"] = lc.get("t")
        res["4_cached_abort"] = lc.get("abort")
        res["4_cached_segments"] = lc.get("segments")
        res["4_uncached_t"] = log_a.get("t")
        # 误用：把这场的路线拿到另一场战斗（换一个不同的根：先打一场再进下一场）
        b.call("restore", data=data)
        b.call("step", action=f"map:{coord}")
        b.call("solve_combat", preset="auto")
        pol = HeuristicPolicy("Balanced", cat, seed=SEED)
        r = b.call("observe")
        r = b.call("legal_actions") | {"observation": r["observation"]}
        r, _ = drive(b, r, pol, to_map)
        # 找下一场战斗
        nxt = None
        for _ in range(6):
            pk = b.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])["results"][0]["nodes"]
            m = [n for n in pk if n.get("roomType") in ("Monster", "Elite")]
            if m:
                nxt = m[0]["coord"]
                break
            r = b.call("step", action=f"map:{pk[0]['coord']}")
            r, _ = drive(b, r, pol, to_map)
        assert nxt
        b.call("snapshot", slot="m1")
        b.call("step", action=f"map:{nxt}")
        lw = b.call("solve_combat", preset="auto", cached_route=log_a["route"])["combat_log"]
        b.call("restore", slot="m1")
        b.call("step", action=f"map:{nxt}")
        ln = b.call("solve_combat", preset="auto")["combat_log"]
        res["4_misuse_status"] = lw.get("cached_route")
        res["4_misuse_same_as_uncached"] = {k: lw.get(k) == ln.get(k) for k in COMPARE}
        # 策略指纹不同（换档位）也拒绝
        b.call("restore", data=data)
        b.call("step", action=f"map:{coord}")
        lp = b.call("solve_combat", preset="prod", cached_route=log_a["route"])["combat_log"]
        res["4_policy_mismatch_status"] = lp.get("cached_route")
        st = b.call("stats")
        res["lib"] = (st.get("handle") or {})
    return res


def probe2(out, cat):
    """每步往返字节：include_save 开 / 关各走一局到第一幕首领前（同一串动作）。"""
    res = {}
    for inc in (False, True):
        with Shell(os.path.join(out, f"p2-{inc}.stderr.log")) as sh:
            pol = HeuristicPolicy("Balanced", cat, seed=SEED)
            r = sh.call("reset", character=CH, seed=SEED, ascension=10, game_mode="Standard", include_save=inc)
            sizes, ms, saved = [], [], []
            n = 0
            t0 = time.time()
            while r["screen"] not in ("game_over", "aborted") and (r["observation"]["run"]["act"] == 1) and n < 400:
                if r["screen"] == "combat":
                    r = sh.call("solve_combat", preset="auto")
                else:
                    key = pol.act(r, peek=lambda q: sh.call("peek", queries=q))
                    tt = time.time()
                    r = sh.call("step", action=key)
                    ms.append((time.time() - tt) * 1000)
                    sizes.append(sh.last_resp_bytes)
                    saved.append(len(json.dumps(r["observation"]["player"]["saved"])))
                n += 1
            res[f"include_save={inc}"] = {
                "steps": len(sizes), "resp_bytes_median": int(statistics.median(sizes)), "resp_bytes_max": max(sizes),
                "player_saved_bytes_median": int(statistics.median(saved)),
                "step_roundtrip_ms_median": round(statistics.median(ms), 2), "wall_s": round(time.time() - t0, 1),
            }
            if not inc:
                snap = sh.call("snapshot", slot="x", export=True) if r["screen"] == "map" else None
                if snap:
                    res["snapshot_export_resp_bytes"] = sh.last_resp_bytes
    return res


def probe3(out, cat, seeds=("PROBE-1", "PROBE-2"), pols=("Balanced", "GreedyElite", "ThinDeck")):
    """每局记下每次站到地图界面时的 (层号, 幕, 本幕层)；比较同种子不同策略在每幕第一次出现的层号。"""
    res = {}
    with Shell(os.path.join(out, "p3.stderr.log")) as sh:
        for seed in seeds:
            per = {}
            for pn in pols:
                pol = HeuristicPolicy(pn, cat, seed=seed)
                r = sh.call("reset", character=CH, seed=seed, ascension=10, game_mode="Standard", include_save=False)
                depth = -1
                trace = []
                last_map = None
                n = 0
                while r["screen"] not in ("game_over", "aborted") and n < 3000:
                    if r["screen"] == "map":
                        o = r["observation"]
                        if last_map is None or o["step"] != last_map:
                            depth += 1
                            trace.append((depth, o["run"]["act"], o["run"]["actFloor"], o["run"]["floor"], o["map"].get("current")))
                            last_map = o["step"]
                    if r["screen"] == "combat":
                        r = sh.call("solve_combat", preset="auto")
                    else:
                        key = pol.act(r, peek=lambda q: sh.call("peek", queries=q))
                        r = sh.call("step", action=key)
                    n += 1
                end = r["observation"].get("end") or {}
                per[pn] = {"trace": trace, "end": {k: end.get(k) for k in ("victory", "act", "floor")}}
            # 对齐检查：同一层号上幕与本幕层是否相同
            mis = []
            for d in range(max(len(v["trace"]) for v in per.values())):
                vals = {pn: tuple(v["trace"][d][1:3]) for pn, v in per.items() if d < len(v["trace"])}
                if len(set(vals.values())) > 1:
                    mis.append((d, vals))
            res[seed] = {"aligned_mismatch": mis[:10], "n_mismatch": len(mis),
                         "per_policy": {pn: {"depths": len(v["trace"]), "end": v["end"],
                                             "act_first_depth": {a: next((t[0] for t in v["trace"] if t[1] == a), None) for a in (1, 2, 3)},
                                             "floor_minus_depth": sorted({t[3] - t[0] for t in v["trace"]})}
                                        for pn, v in per.items()}}
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="1,2,3")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    only = set(a.only.split(","))
    res = {}
    with guard.Guard(f"probes {out}") as g:
        with Shell(os.path.join(out, "cat.stderr.log")) as sh:
            cat = catalog_of(sh, out)
        if "1" in only or "4" in only:
            res["p1_4"] = probe1_4(out, cat)
        if "2" in only:
            res["p2"] = probe2(out, cat)
        if "3" in only:
            res["p3"] = probe3(out, cat)
    res["guard_ok"] = g.ok
    with open(os.path.join(out, "probes.json"), "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if g.ok else 99


if __name__ == "__main__":
    raise SystemExit(main())
