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
    ap.add_argument("cmd", choices=["step1"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--shells", type=int, default=1)
    a = ap.parse_args(argv)
    step1(a.out, a.runs, a.shells)


if __name__ == "__main__":
    main()
