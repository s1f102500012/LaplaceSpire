"""先古之民选项预告自检：观测 omniscient.acts[i].ancientOptions 与实际进到那个事件界面时的选项一致、同种子不同路线一致、不改动局面。

- 每局记下每一幕先古之民的两份预告：开局第一份观测里的、进房前最后一份观测里的；进房后与事件界面的选项（textKey 顺序）逐项比较。
- 同一颗种子走两条路线（route 0 = 简单策略；route 1 = 地图上改走列号最大的那一格，其余照简单策略），两条路线的预告与实际互相比较。
- 每隔若干步做一次「指纹 → observe → 指纹」：生成预告（会碰到局内随机数流）之后整份存档必须逐字相同。

python3 -m laplace.checks.ancient_options --out DIR [--seeds S1,S2] [--character DEFECT] [--mode Dread] [--max-steps 1500]
"""
import argparse
import json
import os

from ..host_client import guard
from ..host_client.client import Shell
from ..policies.simple import SimplePolicy
from .common import done, fp


class RoutePolicy(SimplePolicy):
    def __init__(self, route):
        super().__init__()
        self.route = route

    def act(self, resp):
        if self.route == 1 and resp["screen"] == "map":
            ms = [a for a in resp["legal_actions"] if a["kind"] == "map"]
            if ms:
                return max(ms, key=lambda a: (a.get("col") or 0))["key"]
        return super().act(resp)


def opt_keys(ao):
    if not isinstance(ao, dict) or "options" not in ao:
        return None
    return [o.get("textKey") for o in ao["options"]]


def play(sh, ch, seed, mode, route, max_steps, fp_every):
    pol = RoutePolicy(route)
    resp = sh.call("reset", character=ch, seed=seed, ascension=10, game_mode=mode, include_save=False)
    first, last, actual, errors = {}, {}, {}, []
    fp_checks = fp_bad = 0
    steps = 0
    prev_obs = None
    while not done(resp) and steps < max_steps:
        obs = resp["observation"]
        acts = (obs.get("omniscient") or {}).get("acts") or []
        a = int((obs.get("run") or {}).get("act") or 1)
        for i, ac in enumerate(acts):
            ao = ac.get("ancientOptions")
            if isinstance(ao, dict) and ao.get("error"):
                errors.append(f"act{i + 1}: {ao['error']}")
            k = opt_keys(ao)
            if k is not None and i + 1 not in first:
                first[i + 1] = k
        scr = obs.get("screen") or {}
        cur_anc = acts[a - 1].get("ancient") if 0 < a <= len(acts) else None
        if resp["screen"] == "event" and cur_anc and scr.get("event") == cur_anc and a not in actual:
            actual[a] = [o.get("textKey") for o in scr.get("options") or []]
            if prev_obs is not None:
                pa = ((prev_obs.get("omniscient") or {}).get("acts") or [{}] * a)[a - 1]
                last[a] = opt_keys(pa.get("ancientOptions"))
            else:
                last[a] = opt_keys(acts[a - 1].get("ancientOptions"))
        if fp_every and steps % fp_every == 0:
            f0 = fp(sh)
            sh.call("observe")
            f1 = fp(sh)
            fp_checks += 1
            fp_bad += f0 != f1
        prev_obs = obs
        if resp["screen"] == "combat":
            resp = sh.call("solve_combat", preset="auto")
        else:
            resp = sh.call("step", action=pol.act(resp))
        steps += 1
    run = (resp.get("observation") or {}).get("run") or {}
    return {"seed": seed, "route": route, "floor": run.get("floor"), "act": run.get("act"), "steps": steps,
            "first": first, "last": last, "actual": actual, "errors": errors[:5], "fp_checks": fp_checks, "fp_bad": fp_bad}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="ANC-1,ANC-2,ANC-3")
    ap.add_argument("--character", default="DEFECT")
    ap.add_argument("--mode", default="Dread")
    ap.add_argument("--max-steps", type=int, default=1500)
    ap.add_argument("--fp-every", type=int, default=40)
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    rows = []
    with guard.Guard("ancient_options") as g:
        with Shell(os.path.join(out, "shell.stderr.log")) as sh:
            for seed in a.seeds.split(","):
                for route in (0, 1):
                    r = play(sh, a.character, seed, a.mode, route, a.max_steps, a.fp_every)
                    rows.append(r)
                    print(json.dumps(r, ensure_ascii=False), flush=True)
    n_act = n_first = n_last = 0
    for r in rows:
        for act, k in r["actual"].items():
            n_act += 1
            n_first += r["first"].get(act) == k
            n_last += r["last"].get(act) == k
    # 同种子两条路线：同一幕的实际选项（两条都到了的）与开局预告是否相同
    cross = cross_eq = pred_cross = pred_cross_eq = 0
    by_seed = {}
    for r in rows:
        by_seed.setdefault(r["seed"], []).append(r)
    for rs in by_seed.values():
        if len(rs) != 2:
            continue
        for act in set(rs[0]["actual"]) & set(rs[1]["actual"]):
            cross += 1
            cross_eq += rs[0]["actual"][act] == rs[1]["actual"][act]
        for act in set(rs[0]["first"]) & set(rs[1]["first"]):
            pred_cross += 1
            pred_cross_eq += rs[0]["first"][act] == rs[1]["first"][act]
    summ = {"games": len(rows), "ancient_rooms": n_act, "first_obs_equal": n_first, "last_obs_equal": n_last,
            "cross_route_actual": cross, "cross_route_actual_equal": cross_eq,
            "cross_route_first_pred": pred_cross, "cross_route_first_pred_equal": pred_cross_eq,
            "fp_checks": sum(r["fp_checks"] for r in rows), "fp_bad": sum(r["fp_bad"] for r in rows),
            "errors": sum(len(r["errors"]) for r in rows), "guard_ok": g.ok}
    json.dump({"summary": summ, "rows": rows, "guard": g.report}, open(os.path.join(out, "ancient-options.json"), "w"),
              ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False))
    return 0 if g.ok and summ["fp_bad"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
