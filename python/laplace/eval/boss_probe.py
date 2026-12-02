"""首领探针：同一个地图边界局面上分别加一张牌，直接让求解器打本幕首领，比较战损。只用于离线试验（用到调试命令，尾记 debug_used）。

在 python/ 目录下（宿主用 LAPLACE_HOST_DLL 指向带 debug_grant_card 的构建）：

    python3 -m laplace.eval.boss_probe --out ../target/boss-probe/<名字> --cards <牌表.json> --shells 3 \\
        --pos <局面目录>:<幕>:<类别> [...]   # 或 --plan plan.json
    python3 -m laplace.eval.boss_probe report --out ../target/boss-probe/<名字> [--fosk5 F] [--prior P]

局面 = 束搜索某局目录（best_snapshots.jsonl.gz）里某一层的快照：`act1mid` 取第一幕第 8 层前后的地图边界，`pre_boss` 取该幕首领房前最后一个
地图边界（第 16 / 32 / 47 层）。每个局面探哪些首领见 boss_targets（本幕、后面幕的实际首领；进第三幕首领前另加第三幕的另外几种首领作反事实对照）。
跨幕进首领房：debug_enter_room 可以在第一幕进第三幕首领的房间（局面的幕数不变），敌人数值按遭遇本身。

每个局面：restore(data) → 槽位 p0；对「不加牌」与牌表每张牌各做一次：restore p0 → [debug_grant_card X] → debug_enter_room Boss <首领>
→ solve_combat（preset=auto，与束搜索打首领一致；auto 对首领选 prod-boss）→ 记战斗日志的结果字段。血量、药水用局面当时的。

战损（统一量，越小越好）：打赢 = 掉血 / 开战最大生命；打不赢 = 1 + 战斗结束时敌方剩余血量比例。所以任何打赢 < 任何打不赢，
打不赢里敌人剩得越少越好。原始量（是否赢、掉血、敌方剩余比例、回合数、求解耗时）都留着。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import os
import threading
import time

FIELDS = ("live_won", "solver_claim", "solver_hp_lost", "end_enemy_hp_ratio", "turns_played", "solver_ms", "solver_termination",
          "solver_nodes", "preset", "live_outcome", "terminal_summary_ok")


def load_snapshots(run_dir):
    with gzip.open(os.path.join(run_dir, "best_snapshots.jsonl.gz"), "rt") as f:
        return [json.loads(l) for l in f]


def pick_positions(run_dir, kinds=("act1mid", "pre_boss1", "pre_boss2", "pre_boss3")):
    """一局目录 → [{kind, act, floor, depth, boss, data}]（快照只留引用，data 在跑时再读）。"""
    snaps = load_snapshots(run_dir)
    out = []
    by_floor = {s["floor"]: s for s in snaps}
    want = {"act1mid": [8, 7, 9, 6, 10], "pre_boss1": [16], "pre_boss2": [32], "pre_boss3": [47]}
    for k in kinds:
        s = next((by_floor[f] for f in want[k] if f in by_floor), None)
        if s is None:
            continue
        out.append({"kind": k, "act": s["act"], "floor": s["floor"], "depth": s["depth"], "branch_id": s["branch_id"],
                    "boss": (s.get("upcoming_boss") or [None])[0], "run_dir": run_dir})
    return out


def loss_of(rec):
    """统一战损：打赢 = 掉血 / 最大生命；打不赢 = 1 + 敌方剩余血量比例（取不到按 1）。"""
    if rec.get("error"):
        return None
    if rec.get("won"):
        return (rec.get("hp_lost") or 0) / max(1, rec.get("max_hp") or 1)
    r = rec.get("end_enemy_hp_ratio")
    return 1.0 + (1.0 if r is None else max(0.0, min(1.0, r)))


ACT3_BOSSES = ("AEONGLASS_BOSS", "QUEEN_BOSS", "TEST_SUBJECT_BOSS")


def boss_targets(pos, obs):
    """这个局面要探的首领：[(遭遇, 属于第几幕, 关系)]。关系：current（本幕）/ future（后面幕的实际首领）/ counterfactual（第三幕另外两种）。
    第一幕中段与进第一幕首领前：三幕实际首领都探（第三幕两场都探）；进第二幕首领前：第二、三幕；进第三幕首领前：本局第三幕首领 + 另外几种第三幕首领。"""
    acts = (obs.get("omniscient") or {}).get("acts") or []
    real = []
    for a in acts:
        for k in ("boss", "secondBoss"):
            if a.get(k):
                real.append((a[k], a.get("act")))
    cur = pos["act"]
    out = [(b, ac, "current" if ac == cur else "future") for b, ac in real if ac >= cur]
    if cur == 3:
        have = {b for b, _, _ in out}
        out += [(b, 3, "counterfactual") for b in ACT3_BOSSES if b not in have]
    return out


def probe_position(sh, pos, cards, repeat=(), log=None):
    """一个局面上探所有候选 × 所有目标首领。返回 (记录列表, 墙钟, 局面观测)。repeat：再探一遍的候选（核对逐字相同）。"""
    snap = next(s for s in load_snapshots(pos["run_dir"]) if s["depth"] == pos["depth"] and s["branch_id"] == pos["branch_id"])
    t0 = time.time()
    r = sh.call("restore", data=snap["data"], run_id=f"probe-{os.path.basename(pos['run_dir'])}-{pos['kind']}", include_save=False)
    if r.get("screen") != "map":
        raise RuntimeError(f"快照恢复后不在地图界面：{r.get('screen')}")
    obs0 = r["observation"]
    targets = boss_targets(pos, obs0)
    pos["targets"] = targets
    sh.call("snapshot", slot="p0")
    recs = []
    for i, card in enumerate([None] + list(cards) + list(repeat)):
        base = {"pos": pos["kind"], "run": os.path.basename(pos["run_dir"]), "act": pos["act"], "floor": pos["floor"],
                "card": card, "repeat": i > len(cards)}
        try:
            sh.call("restore", slot="p0")
            if card:
                g = sh.call("debug_grant_card", card=card)
                if g.get("screen") != "map":
                    raise RuntimeError(f"加牌后不在地图界面：{g.get('screen')}（这张牌可能触发了决策）")
            sh.call("snapshot", slot="c")
            grant_err = None
        except Exception as ex:
            grant_err = f"{type(ex).__name__}: {ex}"[:300]
        for boss, bact, rel in targets:
            rec = dict(base, boss=boss, boss_act=bact, relation=rel)
            t1 = time.time()
            try:
                if grant_err:
                    raise RuntimeError(grant_err)
                sh.call("restore", slot="c")
                e = sh.call("debug_enter_room", room_type="Boss", encounter=boss)
                if e.get("screen") != "combat":
                    raise RuntimeError(f"进首领房后不是战斗界面：{e.get('screen')}")
                p = (e["observation"].get("player") or {})
                rec.update(hp0=p.get("hp"), max_hp=p.get("maxHp"), deck_size=len(p.get("deck") or []))
                s = sh.call("solve_combat", preset="auto", extra={"policy": "boss-probe"})
                lg = s["combat_log"]
                for k in FIELDS + ("end_enemy_hp", "end_enemy_max_hp", "start_enemy_max_hp"):
                    rec[k] = lg.get(k)
                end = lg.get("at_combat_end") or {}
                rec["won"] = bool(lg.get("live_won"))
                rec["hp_end"] = end.get("hp") if rec["won"] else 0
                rec["hp_lost"] = (rec["hp0"] or 0) - (rec["hp_end"] or 0)
            except Exception as ex:  # 一个候选出错不拖垮整个局面
                rec["error"] = f"{type(ex).__name__}: {ex}"[:300]
            rec["wall_s"] = round(time.time() - t1, 3)
            rec["loss"] = loss_of(rec)
            recs.append(rec)
            if log:
                log(rec)
    for slot in ("p0", "c"):
        try:
            sh.call("drop", slot=slot)
        except Exception:
            pass
    return recs, round(time.time() - t0, 1), obs0


def run(out, positions, cards, shells=3, repeat=()):
    from ..host_client import guard
    from ..host_client.client import Shell
    os.makedirs(out, exist_ok=True)
    lock = threading.Lock()
    res_path = os.path.join(out, "probes.jsonl")
    done = set()
    if os.path.exists(res_path):
        for l in open(res_path):
            x = json.loads(l)
            done.add((x["run"], x["pos"]))
    todo = [p for p in positions if (os.path.basename(p["run_dir"]), p["kind"]) not in done]

    def log(rec):
        with lock:
            with open(res_path, "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    queue = list(todo)
    pos_log = os.path.join(out, "positions.jsonl")

    def worker(i):
        sh = None
        try:
            while True:
                with lock:
                    if not queue:
                        return
                    pos = queue.pop(0)
                if sh is None:
                    sh = Shell(os.path.join(out, f"shell-{i}.stderr.log"), logs_dir=os.path.join(out, "gamelogs"))
                t = time.time()
                try:
                    _, wall, obs0 = probe_position(sh, pos, cards, repeat, log)
                    info = {k: pos[k] for k in ("kind", "act", "floor", "branch_id", "targets")}
                    info.update(run=os.path.basename(pos["run_dir"]), wall_s=wall, hp=(obs0.get("player") or {}).get("hp"),
                                max_hp=(obs0.get("player") or {}).get("maxHp"), deck=len((obs0.get("player") or {}).get("deck") or []))
                except Exception as ex:
                    info = {"kind": pos["kind"], "run": os.path.basename(pos["run_dir"]), "error": f"{type(ex).__name__}: {ex}"[:300],
                            "wall_s": round(time.time() - t, 1)}
                    try:
                        sh.close()
                    except Exception:
                        pass
                    sh = None
                with lock:
                    with open(pos_log, "a") as f:
                        f.write(json.dumps(info, ensure_ascii=False) + "\n")
                    print(json.dumps(info, ensure_ascii=False), flush=True)
                if sh is not None:      # 每个局面后换新外壳（长驻外壳内存会涨）
                    sh.close()
                    sh = None
        finally:
            if sh is not None:
                sh.close()

    t0 = time.time()
    with guard.Guard(f"boss-probe {out}") as g:
        with concurrent.futures.ThreadPoolExecutor(shells) as ex:
            list(ex.map(worker, range(shells)))
    summ = {"positions": len(positions), "ran": len(todo), "wall_s": round(time.time() - t0, 1), "guard_ok": g.ok, "guard": g.report}
    with open(os.path.join(out, f"batch-{int(t0)}.json"), "w") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: summ[k] for k in ("positions", "ran", "wall_s", "guard_ok")}, ensure_ascii=False))
    for line in g.report:
        print(line)
    return summ


def main(argv=None):
    ap = argparse.ArgumentParser(description="首领探针")
    ap.add_argument("--out", required=True)
    ap.add_argument("--cards", required=True, help="牌表 json（fosk5 格式，取 cards 的键）")
    ap.add_argument("--runs", nargs="+", required=True, help="束搜索局目录（含 best_snapshots.jsonl.gz）")
    ap.add_argument("--kinds", default="act1mid,pre_boss1,pre_boss2,pre_boss3")
    ap.add_argument("--shells", type=int, default=3)
    ap.add_argument("--limit-cards", type=int, default=0)
    ap.add_argument("--repeat", default="", help="逗号分隔：这些候选在每个局面里再探一遍（核对逐字相同）")
    a = ap.parse_args(argv)
    cards = list(json.load(open(a.cards))["cards"])
    if a.limit_cards:
        cards = cards[: a.limit_cards]
    kinds = tuple(a.kinds.split(","))
    positions = [p for d in a.runs for p in pick_positions(d, kinds)]
    run(a.out, positions, cards, a.shells, tuple(x for x in a.repeat.split(",") if x))


if __name__ == "__main__":
    main()
