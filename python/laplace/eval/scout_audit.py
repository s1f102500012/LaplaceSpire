"""未来信息摸底：同一幕里不同路线能拿到的东西差多少、实际走的路线排第几。只用于离线试验（战斗用 debug_win_combat 强制判胜）。

在 python/ 目录下：

    python3 -m laplace.eval.scout_audit scout --out ../target/scout-audit --seeds ../target/scout-audit/seeds.json [--shells 2]

每颗种子的每一幕：从本幕起点快照（best_snapshots 里第一个该幕的地图边界）出发，枚举到本幕首领前的路线骨架（实际路线必含，另取多打精英、
多进商店、多走问号、多篝火各一条，再随机补到 10 条左右），每条用侦察走完：战斗 debug_win_combat；其余界面一律交给 Balanced 启发式
（束搜索非分叉界面的默认动作策略，保证路线之间可比）。逐层记录实际房型、遭遇、选牌奖励三张牌、拿到的遗物、商店货架与价格、事件与选项、
金币、篝火动作。输出 routes.jsonl（每条路线一行，含逐层 floors 列表）。
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import time

from .act3_scout import macro_steps

ROUTE_KINDS = {
    "elite_max": lambda t: (t.count("Elite"), t.count("Shop")),
    "shop_max": lambda t: (t.count("Shop"), t.count("Elite")),
    "unknown_max": lambda t: (t.count("Unknown"), t.count("Elite")),
    "rest_max": lambda t: (t.count("RestSite"), t.count("Elite")),
}


def act_start_snapshot(run_dir, act):
    with gzip.open(os.path.join(run_dir, "best_snapshots.jsonl.gz"), "rt") as f:
        for l in f:
            s = json.loads(l)
            if s.get("act") == act:
                return s
    return None


def act_map_and_route(steps, act):
    """本幕地图（本幕第一个地图界面的观测）与实际走过的格子。"""
    first = next((x for x in steps if x["screen"] == "map" and x.get("act") == act), None)
    if first is None:
        return None, None, []
    route = []
    for x in steps:
        if x["screen"] == "map" and x.get("act") == act and x["action"].startswith("map:"):
            c, r = x["action"].split(":")[1].split(",")
            route.append((int(c), int(r)))
    return first["observation"]["map"], first["observation"], route


def enumerate_paths(mp, start=None, cap=20000):
    nodes = {(n["col"], n["row"]): n for n in mp["nodes"]}
    out = []

    def kids(k):
        return [tuple(int(v) for v in ch.split(",")) for ch in sorted(nodes[k].get("children") or [])
                if tuple(int(v) for v in ch.split(",")) in nodes]

    if start is not None and tuple(start) in nodes:
        starts = kids(tuple(start))
        prefix = []
    else:
        mn = min(k[1] for k in nodes)
        starts = sorted(k for k in nodes if k[1] == mn)
        prefix = []
    stack = [(s, [s]) for s in reversed(starts)]
    while stack and len(out) < cap:
        k, path = stack.pop()
        ks = kids(k)
        if not ks:
            out.append(prefix + path)
            continue
        for c in reversed(ks):
            stack.append((c, path + [c]))
    return out, nodes


def pick_routes(mp, actual, n=10, seed=0):
    mp = dict(mp, nodes=[x for x in mp["nodes"] if x.get("type") != "Boss"])   # 只走到首领前
    paths, nodes = enumerate_paths(mp)
    actual = [c for c in actual if tuple(c) in nodes]
    types = lambda p: [nodes[k]["type"] for k in p]
    chosen = {"actual": [tuple(x) for x in actual]}
    for name, sc in ROUTE_KINDS.items():
        best = max(paths, key=lambda p: (sc(types(p)), [-c for c, _ in p]))
        if best not in chosen.values():
            chosen[name] = best
    rng = random.Random(seed)
    rest = [p for p in paths if p not in chosen.values()]
    rng.shuffle(rest)
    i = 0
    while len(chosen) < n and i < len(rest):
        chosen[f"random{i}"] = rest[i]
        i += 1
    return chosen, len(paths), {k: types(p) for k, p in chosen.items()}


def card_obs(c):
    return {"id": c.get("id"), "up": c.get("upgrades") or 0, "rarity": c.get("rarity"), "type": c.get("type")}


def scout_route(sh, pol, snap, route, max_steps=900):
    """沿路线侦察一幕，返回逐层记录。"""
    resp = sh.call("restore", data=snap["data"], run_id="scout-audit", include_save=False)
    peek = lambda q: sh.call("peek", queries=q)
    floors, cur = [], None
    k = 0
    steps = 0
    last_relics = None
    while steps < max_steps:
        steps += 1
        screen = resp.get("screen")
        obs = resp.get("observation") or {}
        p = obs.get("player") or {}
        run = obs.get("run") or {}
        legal = resp.get("legal_actions") or []
        keys = [a["key"] for a in legal]
        if screen == "map":
            relics = [r.get("id") for r in p.get("relics") or []]
            if cur is not None:
                cur["relics_gained"] = [r for r in relics if r not in (last_relics or [])]
                cur["gold_after"] = p.get("gold")
                cur["hp_after"] = p.get("hp")
                floors.append(cur)
            last_relics = relics
            if k >= len(route):
                return floors, {"gold_end": p.get("gold"), "deck_end": len(p.get("deck") or []), "relics_end": relics}
            c, r = route[k]
            key = f"map:{c},{r}"
            if key not in keys:
                return floors, {"error": f"路线格 {key} 不可走", "gold_end": p.get("gold")}
            node_type = next((a.get("pointType") for a in legal if a["key"] == key), None)
            cur = {"coord": [c, r], "node_type": node_type, "floor": (run.get("floor") or 0) + 1, "gold_before": p.get("gold"),
                   "room_type": None, "encounter": None, "card_rewards": [], "shops": [], "treasure": [], "events": [], "rest": [],
                   "relic_rewards": []}
            k += 1
            resp = sh.call("step", action=key)
            continue
        if screen in ("game_over", "aborted"):
            return floors, {"error": f"整局结束：{screen}"}
        scr = obs.get("screen") or {}
        if cur is not None and cur["room_type"] is None:
            cur["room_type"] = run.get("roomType")
        if screen == "combat":
            if cur is not None and cur["encounter"] is None:
                cur["encounter"] = scr.get("encounter")
            resp = sh.call("debug_win_combat")
            continue
        if cur is not None:
            if screen == "card_reward":
                cur["card_rewards"].append([card_obs(c) for c in scr.get("cards") or []])
            elif screen in ("shop", "fake_merchant") and not cur["shops"]:
                shelf = []
                for e in scr.get("shop") or []:
                    item = e.get("relic") or e.get("potion") or (e.get("card") or {}).get("id") or e.get("kind")
                    shelf.append({"kind": e.get("kind"), "item": item, "cost": e.get("cost"), "stocked": e.get("stocked", True)})
                cur["shops"].append({"screen": screen, "gold": p.get("gold"), "shelf": shelf})
            elif screen == "treasure" and not cur["treasure"]:
                cur["treasure"] = list(scr.get("relics") or [])
            elif screen == "rewards":
                for rw in scr.get("rewards") or []:
                    if rw.get("kind") == "relic" and rw.get("relic") not in cur["relic_rewards"]:
                        cur["relic_rewards"].append(rw.get("relic"))
        key = pol.act(resp, peek=peek)
        if cur is not None:
            if screen == "event":
                cur["events"].append({"event": scr.get("event"), "choice": key})
            elif screen == "rest_site" and key.startswith("rest:") and key != "rest:leave":
                cur["rest"].append(key.split(":")[-1])
        resp = sh.call("step", action=key)
    return floors, {"error": "步数超限"}


def audit_seed(sh, run_dir, catalog, log, n_routes=10):
    from ..policies.heuristic import HeuristicPolicy
    steps = macro_steps(run_dir)
    run = os.path.basename(run_dir)
    for act in (1, 2, 3):
        snap = act_start_snapshot(run_dir, act)
        mp, obs0, actual = act_map_and_route(steps, act)
        if snap is None or mp is None or not actual:
            log("errors", {"run": run, "act": act, "error": "没有本幕起点快照或地图"})
            continue
        # 起点快照在本幕第一格之后（第一幕：涅奥事件之后）时，实际路线去掉已走的格子
        t0 = time.time()
        resp0 = sh.call("restore", data=snap["data"], run_id="scout-audit-peek", include_save=False)
        here = ((resp0.get("observation") or {}).get("map") or {}).get("current")
        done_coords = [tuple(int(v) for v in here.split(","))] if here else []
        act_actual = [c for c in actual if c not in done_coords] if done_coords else actual
        chosen, n_paths, types = pick_routes(mp if not here else _submap(mp, here), act_actual, n_routes, seed=int(run[-3:]) * 10 + act)
        t_enum = time.time() - t0
        for name, route in chosen.items():
            pol = HeuristicPolicy("Balanced", catalog, seed=run)
            t1 = time.time()
            try:
                floors, end = scout_route(sh, pol, snap, route)
            except Exception as ex:
                floors, end = [], {"error": f"{type(ex).__name__}: {ex}"[:300]}
            log("routes", {"run": run, "act": act, "route_kind": name, "route": route, "types": types[name], "n_paths": n_paths,
                           "wall_s": round(time.time() - t1, 3), "enum_s": round(t_enum, 3), "floors": floors, **end})


def _submap(mp, here):
    """起点已经在本幕某一格上时，只保留从这一格可达的部分（枚举从它的子格开始）。"""
    nodes = {f"{n['col']},{n['row']}": n for n in mp["nodes"]}
    keep, stack = set(), [here]
    while stack:
        k = stack.pop()
        for ch in (nodes.get(k) or {}).get("children") or []:
            if ch in nodes and ch not in keep:
                keep.add(ch)
                stack.append(ch)
    return dict(mp, nodes=[n for k, n in nodes.items() if k in keep])


def main(argv=None):
    import concurrent.futures
    import threading
    from ..host_client import guard
    from ..host_client.client import Shell
    ap = argparse.ArgumentParser(description="未来信息摸底")
    ap.add_argument("cmd", choices=["scout"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", required=True)
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--shells", type=int, default=2)
    ap.add_argument("--routes", type=int, default=10)
    a = ap.parse_args(argv)
    sel = json.load(open(a.seeds))
    runs = [(g, d) for g in ("won", "lost") for d in sel[g]]
    catalog = json.load(open(a.catalog))
    os.makedirs(a.out, exist_ok=True)
    lock = threading.Lock()
    done = set()
    sp = os.path.join(a.out, "seeds_done.jsonl")
    if os.path.exists(sp):
        done = {json.loads(l)["run"] for l in open(sp)}
    queue = [x for x in runs if os.path.basename(x[1]) not in done]

    def log(kind, obj):
        with lock:
            with open(os.path.join(a.out, f"{kind}.jsonl"), "a") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def worker(i):
        while True:
            with lock:
                if not queue:
                    return
                g, d = queue.pop(0)
            sh = Shell(os.path.join(a.out, f"shell-{i}.stderr.log"), logs_dir=os.path.join(a.out, "gamelogs"))
            t = time.time()
            try:
                audit_seed(sh, d, catalog, lambda k, o: log(k, dict(o, group=g)), a.routes)
                st = {"run": os.path.basename(d), "group": g, "wall_s": round(time.time() - t, 1)}
            except Exception as ex:
                st = {"run": os.path.basename(d), "group": g, "error": f"{type(ex).__name__}: {ex}"[:300]}
            finally:
                sh.close()
            log("seeds_done" if "error" not in st else "seed_errors", st)
            print(json.dumps(st, ensure_ascii=False), flush=True)

    t0 = time.time()
    with guard.Guard(f"scout-audit {a.out}") as g:
        with concurrent.futures.ThreadPoolExecutor(a.shells) as ex:
            list(ex.map(worker, range(a.shells)))
    rep = {"seeds": len(runs), "wall_s": round(time.time() - t0, 1), "guard_ok": g.ok, "guard": g.report}
    with open(os.path.join(a.out, f"batch-{int(t0)}.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    for line in g.report:
        print(line)


if __name__ == "__main__":
    main()
