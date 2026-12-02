"""第三幕「幕初侦察」（Step 1：侦察保真度）。只用于离线试验（用到调试命令 debug_win_combat，尾记 debug_used）。

在 python/ 目录下（宿主用 LAPLACE_HOST_DLL 指向带 debug_win_combat 的构建）：

    python3 -m laplace.eval.act3_scout step1 --out ../target/act3-scout/step1 --runs <束搜索局目录...> [--shells 1]

流程（每条）：恢复第三幕起点快照（best_snapshots 里第一个 act == 3 的地图边界）→ 沿最优轨迹（best_trajectory.macro.jsonl）的第三幕原路线
重走到第 47 层地图边界（第 48 层首领前）：战斗一律 debug_win_combat（不打、血量药水不变），其余界面严格重放原动作；
每到一个界面就把侦察看到的内容与真实轨迹同一步的观测比较（战后奖励、选牌三选一、商店货架、宝箱遗物、事件身份），每层记一条。
重放不下去（侦察的界面或合法动作与原轨迹对不上）就在那一层记首次分歧并停止这一条。

分歧标签：rest_forced_diff（原轨迹的休息处动作侦察里不可选，改锻造）、thief_or_flee（原轨迹那场战斗有敌人逃跑 / 偷钱：战后金币不同）、
potion_slots（侦察不用药，药水槽满导致奖励界面多出丢药 / 少拿药水）、hp_gated（事件选项因血量不同而锁 / 解锁）、rng_cascade（之前已有分歧后的后续不一致）。
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
import time


def act3_start(run_dir):
    with gzip.open(os.path.join(run_dir, "best_snapshots.jsonl.gz"), "rt") as f:
        for l in f:
            s = json.loads(l)
            if s.get("act") == 3:
                return s
    return None


def macro_steps(run_dir):
    out = []
    with open(os.path.join(run_dir, "best_trajectory.macro.jsonl")) as f:
        for l in f:
            x = json.loads(l)
            if x.get("kind") == "step":
                out.append(x)
    return out


def _cards(scr):
    return sorted(f"{c.get('id')}+{c.get('upgrades') or 0}" for c in scr.get("cards") or [])


def _rewards(scr):
    out = []
    for r in scr.get("rewards") or []:
        k = r.get("kind")
        out.append(f"{k}:{r.get('relic') or r.get('potion') or r.get('amount') or ''}")
    return sorted(out)


def _shop(scr):
    out = []
    for e in scr.get("shop") or []:
        item = e.get("relic") or e.get("potion") or (e.get("card") or {}).get("id") or e.get("kind")
        out.append(f"{e.get('kind')}:{item}:{e.get('cost')}")
    return sorted(out)


def compare_screen(screen, real_obs, scout_obs):
    """同一界面类型的内容比较：返回 {字段: 是否一致} 与细节。"""
    a = real_obs.get("screen") or {}
    b = scout_obs.get("screen") or {}
    if screen == "card_reward":
        ca, cb = _cards(a), _cards(b)
        return {"cards_exact": ca == cb, "card_overlap": len(set(ca) & set(cb)) / max(1, len(set(ca) | set(cb)))}, {"real": ca, "scout": cb}
    if screen == "rewards":
        ra, rb = _rewards(a), _rewards(b)
        rel_a = [x for x in ra if x.startswith("relic:")]
        rel_b = [x for x in rb if x.startswith("relic:")]
        gold_a = [x for x in ra if x.startswith("gold:")]
        gold_b = [x for x in rb if x.startswith("gold:")]
        return {"rewards_exact": ra == rb, "relic": rel_a == rel_b, "gold_reward": gold_a == gold_b}, {"real": ra, "scout": rb}
    if screen in ("shop", "fake_merchant"):
        sa, sb = _shop(a), _shop(b)
        return {"shop_exact": sa == sb}, {"real": sa, "scout": sb}
    if screen == "treasure":
        return {"relic": sorted(a.get("relics") or []) == sorted(b.get("relics") or [])}, {"real": a.get("relics"), "scout": b.get("relics")}
    if screen == "event":
        return {"event": a.get("event") == b.get("event")}, {"real": a.get("event"), "scout": b.get("event")}
    return {}, {}


def scout_run(sh, run_dir, stop_floor=47):
    """一条整幕侦察。返回 (每层记录列表, 摘要)。"""
    snap = act3_start(run_dir)
    steps = macro_steps(run_dir)
    run = os.path.basename(run_dir)
    i0 = next(i for i, x in enumerate(steps) if x["screen"] == "map" and x.get("act") == 3 and x.get("floor") == snap["floor"])
    t0 = time.time()
    resp = sh.call("restore", data=snap["data"], run_id=f"scout-{run}", include_save=False)
    rows = []
    cur = None          # 当前这一层的记录
    diverged = None
    i = i0
    tf = time.time()

    def new_floor(x):
        return {"run": run, "floor": None, "room_type": None, "checks": {}, "details": {}, "diff_tags": [], "wall_ms": None,
                "gold_scout": None, "gold_real": None}

    while i < len(steps):
        x = steps[i]
        obs = resp.get("observation") or {}
        screen = resp.get("screen")
        if x["screen"] == "map" and screen == "rewards" and cur is not None \
                and "reward:proceed" in {a["key"] for a in resp.get("legal_actions") or []}:
            # 真实轨迹领完奖励自动回地图，侦察因药水槽满还剩一瓶药水没领：离开奖励界面
            cur["diff_tags"].append("potion_slots")
            resp = sh.call("step", action="reward:proceed")
            continue
        if x["screen"] == "map":
            # 一层结束（或起点）：记上一层，比较金币
            if cur is not None:
                cur["wall_ms"] = round((time.time() - tf) * 1000, 1)
                rows.append(cur)
            if x.get("floor") >= stop_floor and x.get("act") == 3:
                break
            if screen != "map":
                diverged = {"floor": x.get("floor"), "why": f"侦察停在 {screen}，原轨迹到了地图"}
                break
            cur = new_floor(x)
            tf = time.time()
            cur["gold_real"] = (x["observation"].get("player") or {}).get("gold")
            cur["gold_scout"] = (obs.get("player") or {}).get("gold")
            key = x["action"]
            pt = next((a.get("pointType") for a in x.get("legal_actions") or [] if a["key"] == key), None)
            cur["room_type"] = pt
            cur["floor"] = (x.get("floor") or 0) + 1
            if key not in {a["key"] for a in resp.get("legal_actions") or []}:
                diverged = {"floor": cur["floor"], "why": f"地图动作 {key} 侦察里不可选"}
                rows.append(cur)
                break
            resp = sh.call("step", action=key)
            i += 1
            continue
        if cur is None:
            i += 1
            continue
        # 同一界面：比较内容，然后重放
        if x["screen"] == "combat":
            if screen != "combat":
                diverged = {"floor": cur["floor"], "why": f"原轨迹开战，侦察在 {screen}"}
                break
            resp = sh.call("debug_win_combat")
            i += 1
            continue
        if screen != x["screen"]:
            # 侦察多出来的奖励界面（例如药水槽满要丢药）或少了一步：能跳过的跳过
            keys = [a["key"] for a in resp.get("legal_actions") or []]
            if screen == "rewards" and x["screen"] in ("map",):
                pass
            if x["screen"] == "rewards" and screen == "map":
                cur["diff_tags"].append("potion_slots")
                i += 1
                continue
            diverged = {"floor": cur["floor"], "why": f"界面不同：原 {x['screen']}，侦察 {screen}"}
            break
        chk, det = compare_screen(screen, x["observation"], obs)
        for k, v in chk.items():
            if k in cur["checks"] and isinstance(v, bool):
                cur["checks"][k] = cur["checks"][k] and v
            else:
                cur["checks"][k] = v
        if det:
            cur["details"].setdefault(screen, []).append(det)
        key = x["action"]
        legal = {a["key"] for a in resp.get("legal_actions") or []}
        potion_act = (key.startswith("reward:take") and ":potion" in key) or key.startswith("potion:discard") \
            or (screen in ("shop", "fake_merchant") and any(a["key"] == key and a.get("entryKind") == "potion"
                                                          for a in x.get("legal_actions") or []))
        if key not in legal and potion_act:
            # 侦察不用药，药水槽与真实不同：真实轨迹拿 / 丢 / 买药水的这一步侦察里做不了，跳过（药水不进一致率）
            cur["diff_tags"].append("potion_slots")
            i += 1
            continue
        if key not in legal:
            if screen == "rest_site":
                alt = next((k for k in legal if k.endswith(":SMITH")), None)
                if alt:
                    cur["diff_tags"].append("rest_forced_diff")
                    resp = sh.call("step", action=alt)
                    i += 1
                    continue
            if screen == "rewards" and key.startswith("reward:take") and any(k.startswith("potion:discard") for k in legal):
                cur["diff_tags"].append("potion_slots")
            if screen == "event":
                cur["diff_tags"].append("hp_gated")
            diverged = {"floor": cur["floor"], "why": f"{screen} 动作 {key} 侦察里不可选", "legal": sorted(legal)[:12]}
            break
        resp = sh.call("step", action=key)
        i += 1
    total = round(time.time() - t0, 3)
    if diverged and cur is not None and (not rows or rows[-1] is not cur):
        cur["wall_ms"] = round((time.time() - tf) * 1000, 1)
        rows.append(cur)
    return rows, {"run": run, "start_floor": snap["floor"], "floors": len(rows), "wall_s": total, "diverged": diverged}


def step1(out, run_dirs, shells=1):
    import concurrent.futures
    import threading
    from ..host_client import guard
    from ..host_client.client import Shell
    os.makedirs(out, exist_ok=True)
    lock = threading.Lock()
    queue = list(run_dirs)

    def worker(k):
        while True:
            with lock:
                if not queue:
                    return
                d = queue.pop(0)
            sh = Shell(os.path.join(out, f"shell-{k}.stderr.log"), logs_dir=os.path.join(out, "gamelogs"))
            try:
                rows, summ = scout_run(sh, d)
            except Exception as ex:
                rows, summ = [], {"run": os.path.basename(d), "error": f"{type(ex).__name__}: {ex}"[:300]}
            finally:
                sh.close()
            with lock:
                with open(os.path.join(out, "fidelity_steps.jsonl"), "a") as f:
                    for r in rows:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
                with open(os.path.join(out, "runs.jsonl"), "a") as f:
                    f.write(json.dumps(summ, ensure_ascii=False) + "\n")
                print(json.dumps(summ, ensure_ascii=False), flush=True)

    t0 = time.time()
    with guard.Guard(f"act3-scout step1 {out}") as g:
        with concurrent.futures.ThreadPoolExecutor(shells) as ex:
            list(ex.map(worker, range(shells)))
    rep = {"runs": len(run_dirs), "wall_s": round(time.time() - t0, 1), "guard_ok": g.ok, "guard": g.report}
    with open(os.path.join(out, f"batch-{int(t0)}.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    for line in g.report:
        print(line)
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description="第三幕侦察")
    ap.add_argument("cmd", choices=["step1", "step2"])
    ap.add_argument("--values", default=None, help="step2：牌值表（card_values.json）")
    ap.add_argument("--catalog", default=None, help="step2：静态目录 catalog.json（formatVersion 2）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--shells", type=int, default=1)
    a = ap.parse_args(argv)
    if a.cmd == "step1":
        step1(a.out, a.runs, a.shells)
    else:
        step2(a.out, a.runs, a.values, a.catalog, a.shells)




# ================================================================ Step 2：第三幕「可达上限」

W_R = {"Boss": 18, "Rare": 14, "Uncommon": 10, "Event": 10, "Ancient": 10, "Shop": 9, "Common": 7, "Starter": 0}   # scoring.W_R


def snapshot_at(run_dir, floor):
    with gzip.open(os.path.join(run_dir, "best_snapshots.jsonl.gz"), "rt") as f:
        for l in f:
            s = json.loads(l)
            if s.get("floor") == floor:
                return s
    return None


def act3_map(run_dir):
    st0 = next(x for x in macro_steps(run_dir) if x["screen"] == "map" and x.get("act") == 3)
    return st0["observation"]["map"], st0["observation"]


def real_route(run_dir):
    """第三幕实际走过的格子（按行）。"""
    out = []
    for x in macro_steps(run_dir):
        if x["screen"] == "map" and x.get("act") == 3 and x["action"].startswith("map:"):
            c, r = x["action"].split(":")[1].split(",")
            out.append((int(c), int(r)))
    return out


def best_route(mp, score, start=None):
    """在第三幕地图上找一条从第 1 行到最后一行的路线，使 score(房型序列) 最大（逐格动态规划，平局取列号小）。"""
    nodes = {(n["col"], n["row"]): n for n in mp["nodes"]}
    memo = {}

    def go(k):
        if k in memo:
            return memo[k]
        n = nodes[k]
        best = None
        for ch in sorted(n.get("children") or []):
            c, r = (int(v) for v in ch.split(","))
            if (c, r) not in nodes:
                continue
            sub = go((c, r))
            if best is None or score(sub[1]) > score(best[1]):
                best = sub
        res = ([k] + (best[0] if best else []), [n["type"]] + (best[1] if best else []))
        memo[k] = res
        return res

    if start is not None:     # 从当前格的子格出发
        starts = sorted(tuple(int(v) for v in ch.split(",")) for ch in nodes[tuple(start)].get("children") or [])
    else:
        mn = min(k[1] for k in nodes)
        starts = sorted(k for k in nodes if k[1] == mn)
    cands = [go(k) for k in starts if k in nodes]
    return max(cands, key=lambda t: (score(t[1]), [-c for c, _ in t[0]]))[0]


ROUTE_SCORES = {
    "elite_max": lambda types: (types.count("Elite"), types.count("Shop"), types.count("Treasure")),
    "shop_multi": lambda types: (types.count("Shop"), types.count("Elite"), types.count("Treasure")),
}


def card_ident_obs(c):
    return f"{c.get('id')}+{c.get('upgrades') or 0}"


class Scout:
    """沿给定路线侦察：战斗 debug_win_combat；卡牌奖励记三选一、按牌值表拿最好的一张（不影响奖励池）；商店 / 假商人记货架、不买就走；
    宝箱、战后遗物照拿；事件、休息处、选牌等其它界面交给 Balanced 启发式。"""

    def __init__(self, sh, catalog, values):
        from ..policies.heuristic import HeuristicPolicy
        self.sh = sh
        self.pol = HeuristicPolicy("Balanced", catalog, seed="scout")
        self.values = values

    def run(self, snap, route, max_steps=600):
        sh = self.sh
        resp = sh.call("restore", data=snap["data"], run_id="scout-step2", include_save=False)
        pool = {"card_rewards": [], "shops": [], "relics": [], "events": [], "gold_end": None, "route": route}
        seen_rel = set()
        k = 0
        steps = 0
        peek = lambda q: sh.call("peek", queries=q)
        trail = []
        while steps < max_steps:
            steps += 1
            screen = resp.get("screen")
            trail = (trail + [f"{screen}@{((resp.get('observation') or {}).get('run') or {}).get('floor')}"])[-12:]
            obs = resp.get("observation") or {}
            legal = resp.get("legal_actions") or []
            keys = [a["key"] for a in legal]
            gold = (obs.get("player") or {}).get("gold")
            if screen == "map":
                if k >= len(route) or ((obs.get("run") or {}).get("floor") or 0) >= 47:
                    pool["gold_end"] = gold
                    return pool
                c, r = route[k]
                key = f"map:{c},{r}"
                if key not in keys:
                    pool["error"] = f"路线格 {key} 不可走（{keys[:6]}）"
                    pool["gold_end"] = gold
                    return pool
                k += 1
                resp = sh.call("step", action=key)
                continue
            if screen in ("game_over", "aborted"):
                pool["error"] = f"侦察中整局结束：{screen}"
                return pool
            if screen == "combat":
                if ((obs.get("run") or {}).get("floor") or 0) >= 48:
                    pool["error"] = "侦察走进了首领房"
                    return pool
                resp = sh.call("debug_win_combat")
                continue
            scr = obs.get("screen") or {}
            if screen == "card_reward":
                cards = scr.get("cards") or []
                pool["card_rewards"].append({"floor": (obs.get("run") or {}).get("floor"), "cards": [card_ident_obs(c) for c in cards]})
                picks = [a for a in legal if a["kind"] == "card_reward_pick" and a["index"] < len(cards)]
                best = min(picks, key=lambda a: self.values.get(cards[a["index"]]["id"], 0.0)) if picks else None
                key = best["key"] if best else next((x for x in keys if x.startswith("card_reward:alt")), keys[0])
                resp = sh.call("step", action=key)
                continue
            if screen in ("shop", "fake_merchant"):
                if not pool["shops"] or pool["shops"][-1].get("floor") != (obs.get("run") or {}).get("floor"):
                    shelf = []
                    for a in legal:
                        if a["kind"] in ("shop_buy", "fake_merchant_buy"):
                            ent = next((e for e in scr.get("shop") or [] if e.get("entry") == a.get("entry")), {})
                            kind = a.get("entryKind") or ent.get("kind")
                            item = (ent.get("card") or {}).get("id") if kind == "card" else a.get("item")
                            shelf.append({"kind": kind, "item": item, "cost": a.get("cost")})
                    pool["shops"].append({"floor": (obs.get("run") or {}).get("floor"), "gold": gold, "shelf": shelf})
                resp = sh.call("step", action=next(x for x in keys if x.endswith(":leave")))
                continue
            if screen == "rewards":
                for a in legal:
                    if a["kind"] == "reward_take" and a.get("rewardKind") == "relic":
                        rw = (scr.get("rewards") or [])[a["index"]] if a["index"] < len(scr.get("rewards") or []) else {}
                        kk = ((obs.get("run") or {}).get("floor"), rw.get("relic"))
                        if kk not in seen_rel:
                            seen_rel.add(kk)
                            pool["relics"].append(rw.get("relic"))
            if screen == "treasure":
                for rl in scr.get("relics") or []:
                    kk = ((obs.get("run") or {}).get("floor"), rl)
                    if kk not in seen_rel:
                        seen_rel.add(kk)
                        pool["relics"].append(rl)
            if screen == "event":
                pool["events"].append(scr.get("event"))
            key = self.pol.act(resp, peek=peek)
            resp = sh.call("step", action=key)
        pool["error"] = f"步数超限：{trail}"
        return pool


def build_package(pool, values, catalog_relics, mode_bosses=None, thr=-0.02):
    """补强包：每个卡牌奖励拿牌值最好的一张（值 < thr 才拿）；商店按顺序、用当时的金币减已花的钱，先买遗物（遗物分 / 价格高的先），
    再买值 < thr 的牌（值低的先）；战后 / 宝箱遗物全拿。mode_bosses=None 用三首领均值，否则用这几个首领的单首领值平均。"""
    def val(cid):
        v = values.get(cid)
        if v is None:
            return 0.0
        if mode_bosses:
            xs = [v["by_boss"][b] for b in mode_bosses if b in v["by_boss"]]
            return sum(xs) / len(xs) if xs else v["mean3"]
        return v["mean3"]
    cards, relics, spent = [], list(r for r in pool["relics"] if r), 0
    for cr in pool["card_rewards"]:
        ids = [c.split("+")[0] for c in cr["cards"]]
        best = min(ids, key=val) if ids else None
        if best and val(best) < thr:
            cards.append(best)
    for sh in pool["shops"]:
        avail = (sh.get("gold") or 0) - spent
        rel = sorted([e for e in sh["shelf"] if e["kind"] == "relic"],
                     key=lambda e: -W_R.get((catalog_relics.get(e["item"]) or {}).get("rarity"), 0) / max(1, e["cost"] or 1))
        for e in rel:
            if (e["cost"] or 0) <= avail and W_R.get((catalog_relics.get(e["item"]) or {}).get("rarity"), 0) > 0:
                relics.append(e["item"]); avail -= e["cost"]; spent += e["cost"]
        cs = sorted([e for e in sh["shelf"] if e["kind"] == "card" and e["item"] and val(e["item"]) < thr], key=lambda e: val(e["item"]))
        for e in cs:
            if (e["cost"] or 0) <= avail:
                cards.append(e["item"]); avail -= e["cost"]; spent += e["cost"]
    return {"added_cards": cards, "added_relics": relics, "gold_spent": spent}


def settle_to_map(sh, resp, pol, max_steps=60):
    """把调试命令弹出的界面（遗物的选牌、奖励组等）用启发式走回地图。"""
    peek = lambda q: sh.call("peek", queries=q)
    for _ in range(max_steps):
        if resp.get("screen") == "map":
            return resp
        if resp.get("screen") == "combat":
            resp = sh.call("debug_win_combat")
            continue
        resp = sh.call("step", action=pol.act(resp, peek=peek))
    raise RuntimeError(f"走不回地图：{resp.get('screen')}")


def verify_arm(sh, snap, bosses, grants_cards=(), grants_relics=(), shuffles=(0, 1, 2), pol=None):
    """恢复快照 → 预装 → 对每种抽牌顺序：进第一场首领房求解；赢了不恢复快照，领完奖励回地图直接进第二场首领房。"""
    resp = sh.call("restore", data=snap["data"], run_id="verify-step2", include_save=False)
    for c in grants_cards:
        resp = sh.call("debug_grant_card", card=c)
        resp = settle_to_map(sh, resp, pol)
    for r in grants_relics:
        try:
            resp = sh.call("debug_grant_relic", relic=r)
        except Exception:
            continue
        resp = settle_to_map(sh, resp, pol)
    sh.call("snapshot", slot="v")
    p0 = (resp.get("observation") or {}).get("player") or {}
    out = []
    for s in shuffles:
        rec = {"shuffle": s, "start_hp": p0.get("hp"), "max_hp": p0.get("maxHp"), "deck": len(p0.get("deck") or [])}
        t0 = time.time()
        try:
            sh.call("restore", slot="v")
            for j, boss in enumerate(bosses[:2]):
                e = sh.call("debug_enter_room", room_type="Boss", encounter=boss, **({"shuffle_advance": s} if s and j == 0 else {}))
                peek = lambda q: sh.call("peek", queries=q)
                for _ in range(10):      # 开战时遗物弹出的选牌（如 GAMBLING_CHIP）交给启发式
                    if e.get("screen") == "combat":
                        break
                    e = sh.call("step", action=pol.act(e, peek=peek))
                hp_in = ((e.get("observation") or {}).get("player") or {}).get("hp")
                r = sh.call("solve_combat", preset="auto", extra={"policy": "act3-verify"})
                lg = r["combat_log"]
                won = bool(lg.get("live_won"))
                end = (lg.get("at_combat_end") or {}).get("hp") if won else 0
                rec[f"boss{j+1}"] = boss
                rec[f"boss{j+1}_won"] = won
                rec[f"boss{j+1}_hp_lost"] = (hp_in or 0) - (end or 0)
                rec[f"boss{j+1}_turns"] = lg.get("turns_played")
                rec[f"boss{j+1}_solver_ms"] = lg.get("solver_ms")
                rec["end_hp"] = end
                if not won or j == 1:
                    break
                settle_to_map(sh, r, pol)
        except Exception as ex:
            rec["error"] = f"{type(ex).__name__}: {ex}"[:300]
        rec["wall_s"] = round(time.time() - t0, 2)
        out.append(rec)
    try:
        sh.call("drop", slot="v")
    except Exception:
        pass
    return out


def act3_start_after_first_room(run_dir):
    """第三幕起点：第三幕第一格（先古之民事件）走完后的地图边界（调试命令要求本幕至少走过一格）。"""
    a = act3_start(run_dir)
    return snapshot_at(run_dir, a["floor"] + 1)


def step2_seed(sh, run_dir, values, catalog, log):
    from ..policies.heuristic import HeuristicPolicy
    run = os.path.basename(run_dir)
    s0 = act3_start_after_first_room(run_dir)
    s47 = snapshot_at(run_dir, 47)
    mp, obs_map = act3_map(run_dir)
    a3 = next((a for a in (obs_map.get("omniscient") or {}).get("acts") or [] if a.get("act") == 3), {})
    bosses = [b for b in (a3.get("boss"), a3.get("secondBoss")) if b]
    hp0 = None
    rr = real_route(run_dir)
    routes = {"base_path": rr[1:]}
    for name, sc in ROUTE_SCORES.items():
        r = best_route(mp, sc, start=rr[0])
        if r not in routes.values():
            routes[name] = r
    vals_mean = {c: v["mean3"] for c, v in values.items()}
    scout = Scout(sh, catalog, vals_mean)
    cat_rel = {r["id"]: r for r in catalog.get("relics", [])}
    pol = HeuristicPolicy("Balanced", catalog, seed="verify")
    pkgs = []
    for name, route in routes.items():
        t = time.time()
        pool = scout.run(s0, route)
        log("pools", {"run": run, "route_kind": name, "wall_s": round(time.time() - t, 2), **pool})
        for pk, mb in (("A", None), ("B", bosses)):
            p = build_package(pool, values, cat_rel, mb)
            key = (tuple(sorted(p["added_cards"])), tuple(sorted(p["added_relics"])))
            if any(key == (tuple(sorted(q["added_cards"])), tuple(sorted(q["added_relics"]))) for q in pkgs):
                continue
            p.update(run=run, route_kind=name, pkg_kind=pk, pkg_id=f"{run}:{name}:{pk}")
            pkgs.append(p)
    # 对照：甲 = 基线实际首领前（第 47 层）快照；乙 = 第三幕起点什么都不加
    resp47 = sh.call("restore", data=s47["data"], run_id="peek47", include_save=False)
    p47 = (resp47.get("observation") or {}).get("player") or {}
    resp0 = sh.call("restore", data=s0["data"], run_id="peek0", include_save=False)
    p00 = (resp0.get("observation") or {}).get("player") or {}
    hp_gap = max(0, (p00.get("hp") or 0) - (p47.get("hp") or 0))
    deck47 = collections.Counter(c["id"] for c in p47.get("deck") or [])
    rel47 = {r.get("id") for r in p47.get("relics") or []}
    deck0 = collections.Counter(c["id"] for c in p00.get("deck") or [])
    for p in pkgs:
        full = deck0 + collections.Counter(p["added_cards"])
        p["base_diff_cards"] = sorted((full - deck47).elements())
        p["base_missing_cards"] = sorted((deck47 - full).elements())
        p["base_diff_relics"] = sorted(set(p["added_relics"]) - rel47)
        p["hp_gap"] = hp_gap
        log("packages", p)
    arms = [("control_A", s47, (), ()), ("control_B", s0, (), ())] + [(p["pkg_id"], s0, p["added_cards"], p["added_relics"]) for p in pkgs]
    for arm, snap, gc, gr in arms:
        for rec in verify_arm(sh, snap, bosses, gc, gr, pol=pol):
            rec.update(run=run, pkg_id=arm, hp_gap=0 if arm == "control_A" else hp_gap)
            rec["two_wins"] = bool(rec.get("boss1_won") and rec.get("boss2_won"))
            rec["conservative_win"] = rec["two_wins"] and (rec.get("end_hp") or 0) > rec["hp_gap"]
            log("verify", rec)


def step2(out, run_dirs, values_path, catalog_path, shells=2):
    import collections as _c  # noqa: F401
    import concurrent.futures
    import threading
    from ..host_client import guard
    from ..host_client.client import Shell
    os.makedirs(out, exist_ok=True)
    values = json.load(open(values_path))["cards"]
    catalog = json.load(open(catalog_path))
    lock = threading.Lock()
    queue = list(run_dirs)
    done = set()
    vp = os.path.join(out, "verify.jsonl")
    if os.path.exists(os.path.join(out, "seeds_done.jsonl")):
        done = {json.loads(l)["run"] for l in open(os.path.join(out, "seeds_done.jsonl"))}
    queue = [d for d in queue if os.path.basename(d) not in done]

    def log(kind, obj):
        with lock:
            with open(os.path.join(out, f"{kind}.jsonl"), "a") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def worker(k):
        while True:
            with lock:
                if not queue:
                    return
                d = queue.pop(0)
            sh = Shell(os.path.join(out, f"shell-{k}.stderr.log"), logs_dir=os.path.join(out, "gamelogs"))
            t = time.time()
            try:
                step2_seed(sh, d, values, catalog, log)
                st_ = {"run": os.path.basename(d), "wall_s": round(time.time() - t, 1)}
            except Exception as ex:
                import traceback
                st_ = {"run": os.path.basename(d), "error": f"{type(ex).__name__}: {ex}"[:300], "trace": traceback.format_exc()[-1500:]}
            finally:
                sh.close()
            log("seeds_done" if "error" not in st_ else "seed_errors", st_)
            print(json.dumps({k: v for k, v in st_.items() if k != "trace"}, ensure_ascii=False), flush=True)

    t0 = time.time()
    with guard.Guard(f"act3-scout step2 {out}") as g:
        with concurrent.futures.ThreadPoolExecutor(shells) as ex:
            list(ex.map(worker, range(shells)))
    rep = {"runs": len(run_dirs), "wall_s": round(time.time() - t0, 1), "guard_ok": g.ok, "guard": g.report}
    with open(os.path.join(out, f"batch-{int(t0)}.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    for line in g.report:
        print(line)
    return rep


if __name__ == "__main__":
    main()
