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
    # pre_boss3 = 第 48 层首领前（第 47 层地图边界）；pre_boss3b = 第 48 层首领打完、第 49 层首领前（第 48 层地图边界）；
    # act1future = 进第一幕首领前的局面去打后面幕的首领（只做少量，量输局读数的偏差）
    want = {"act1mid": [8, 7, 9, 6, 10], "pre_boss1": [16], "pre_boss2": [32], "pre_boss3": [47], "pre_boss3b": [48],
            "act1future": [16]}
    for k in kinds:
        s = next((by_floor[f] for f in want[k] if f in by_floor), None)
        if s is None:
            continue
        out.append({"kind": k, "act": s["act"], "floor": s["floor"], "depth": s["depth"], "branch_id": s["branch_id"],
                    "boss": (s.get("upcoming_boss") or [None])[0], "run_dir": run_dir})
    return out


TEST_SUBJECT_PHASES = (111, 212, 313)


def enemy_left_ratio(rec):
    """敌方剩余血量比例（0~1）。TEST_SUBJECT_BOSS 的 end_enemy_hp_ratio 只除以第一阶段的 111（进后面阶段后会大于 1），
    这里按三阶段总血量（111 + 212 + 313）折算：按 end_enemy_max_hp 判断打到第几阶段，没打到的阶段按满血算。其余首领用原字段。"""
    r = rec.get("end_enemy_hp_ratio")
    if rec.get("boss") == "TEST_SUBJECT_BOSS" and rec.get("end_enemy_max_hp") in TEST_SUBJECT_PHASES:
        i = TEST_SUBJECT_PHASES.index(rec["end_enemy_max_hp"])
        left = (rec.get("end_enemy_hp") or 0) + sum(TEST_SUBJECT_PHASES[i + 1:])
        return left / sum(TEST_SUBJECT_PHASES)
    return None if r is None else max(0.0, min(1.0, r))


def loss_of(rec):
    """统一战损：打赢 = 掉血 / 最大生命；打不赢 = 1 + 敌方剩余血量比例（折算后，取不到按 1）。
    注意：打不赢时求解器的比较函数先比持久生命 / 成长、再比多活回合，敌方血量是靠后的平局项——输局读数更接近「能拖几回合」，不当牌的强度。"""
    if rec.get("error"):
        return None
    if rec.get("won"):
        return (rec.get("hp_lost") or 0) / max(1, rec.get("max_hp") or 1)
    r = enemy_left_ratio(rec)
    return 1.0 + (1.0 if r is None else r)


ACT3_BOSSES = ("AEONGLASS_BOSS", "QUEEN_BOSS", "TEST_SUBJECT_BOSS")


def boss_targets(pos, obs):
    """这个局面要探的首领：[(遭遇, 属于第几幕, 关系)]。关系：current（接下来要打的这一场）/ future（后面的实际首领）/ counterfactual（第三幕另外几种）。
    pre_boss1 / pre_boss2：只打本幕实际首领；pre_boss3 / pre_boss3b：三种第三幕首领都打；act1future、act1mid：该局第二、三幕的实际首领（act1mid 另加本幕）。"""
    acts = (obs.get("omniscient") or {}).get("acts") or []
    real = []
    for a in acts:
        for k in ("boss", "secondBoss"):
            if a.get(k):
                real.append((a[k], a.get("act"), k))
    kind = pos["kind"]
    if kind in ("pre_boss1", "pre_boss2"):
        return [(b, ac, "current") for b, ac, k in real if ac == pos["act"] and k == "boss"]
    if kind in ("pre_boss3", "pre_boss3b"):
        nxt = "boss" if kind == "pre_boss3" else "secondBoss"
        out = []
        for b in ACT3_BOSSES:
            ks = [k for bb, ac, k in real if ac == 3 and bb == b]
            out.append((b, 3, "current" if nxt in ks else "future" if ks and kind == "pre_boss3" else "counterfactual"))
        return out
    if kind == "act1future":
        return [(b, ac, "future") for b, ac, k in real if ac > 1]
    return [(b, ac, "current" if ac == pos["act"] else "future") for b, ac, k in real if ac >= pos["act"]]


def probe_position(sh, pos, cards, repeat=(), log=None, noise_cards=(), noise_orders=(), done=frozenset(), mode="probe", orders=(0,)):
    """一个局面上探所有候选 × 所有目标首领。返回 (记录列表, 墙钟, 局面观测)。repeat：再探一遍的候选（核对逐字相同）。"""
    snap = pos if pos.get("data") else next(s for s in load_snapshots(pos["run_dir"]) if s["depth"] == pos["depth"] and s["branch_id"] == pos["branch_id"])
    t0 = time.time()
    r = sh.call("restore", data=snap["data"], run_id=f"probe-{os.path.basename(pos['run_dir'])}-{pos['kind']}", include_save=False)
    if r.get("screen") != "map":
        raise RuntimeError(f"快照恢复后不在地图界面：{r.get('screen')}")
    obs0 = r["observation"]
    targets = boss_targets(pos, obs0)
    if pos.get("only_boss"):        # 放量时按 (局面, 首领) 切工作单元，负载更匀
        targets = [t for t in targets if t[0] == pos["only_boss"]]
    pos["targets"] = targets
    sh.call("snapshot", slot="p0")
    recs = []
    if mode == "screen":            # 筛局面：只打「不加牌」
        jobs = [(None, 0, False)]
    elif mode == "table":           # 离线表：「不加牌」一次 + 每张牌 × 每种抽牌顺序
        jobs = [(None, 0, False)] + [(c, k, False) for c in cards for k in orders]
    else:
        jobs = [(c, 0, False) for c in [None] + list(cards)] + [(c, 0, True) for c in repeat]
        if pos["kind"] in ("pre_boss3", "pre_boss3b"):
            jobs += [(c, k, False) for c in [None] + list(noise_cards) for k in noise_orders]
    run = os.path.basename(pos["run_dir"])
    for card, shuffle, is_rep in jobs:
        base = {"pos": pos["kind"], "run": run, "act": pos["act"], "floor": pos["floor"],
                "card": card, "repeat": is_rep, "shuffle": shuffle}
        todo_b = [t for t in targets if (run, pos["kind"], t[0], card, shuffle, is_rep) not in done]
        if not todo_b:
            continue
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
        for boss, bact, rel in todo_b:
            rec = dict(base, boss=boss, boss_act=bact, relation=rel)
            t1 = time.time()
            try:
                if grant_err:
                    raise RuntimeError(grant_err)
                sh.call("restore", slot="c")
                e = sh.call("debug_enter_room", room_type="Boss", encounter=boss, **({"shuffle_advance": shuffle} if shuffle else {}))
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
            rec["enemy_left"] = enemy_left_ratio(rec) if not rec.get("error") and not rec.get("won") else (0.0 if rec.get("won") else None)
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


def run(out, positions, cards, shells=3, repeat=(), noise_cards=(), noise_orders=(), mode="probe", orders=(0,)):
    from ..host_client import guard
    from ..host_client.client import Shell
    os.makedirs(out, exist_ok=True)
    lock = threading.Lock()
    res_path = os.path.join(out, "probes.jsonl")
    done, pos_done = set(), set()
    if os.path.exists(res_path):
        for l in open(res_path):
            x = json.loads(l)
            if not x.get("error"):
                done.add((x["run"], x["pos"], x["boss"], x["card"], x.get("shuffle", 0), bool(x.get("repeat"))))
    pos_log0 = os.path.join(out, "positions.jsonl")
    if os.path.exists(pos_log0):
        for l in open(pos_log0):
            x = json.loads(l)
            if not x.get("error"):
                pos_done.add((x["run"], x["kind"], x.get("only_boss")))
    todo = [p for p in positions if (os.path.basename(p["run_dir"]), p["kind"], p.get("only_boss")) not in pos_done]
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
                    _, wall, obs0 = probe_position(sh, pos, cards, repeat, log, noise_cards, noise_orders, frozenset(done), mode, orders)
                    info = {k: pos[k] for k in ("kind", "act", "floor", "branch_id", "targets")}
                    if pos.get("only_boss"):
                        info["only_boss"] = pos["only_boss"]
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


def prep_positions(run_dirs, out, kinds=("pre_boss3", "pre_boss3b"), source=""):
    """把若干束搜索局目录里指定类别的地图边界快照抽成一个自包含的局面文件（jsonl.gz，每行带快照 data），给云上放量用。"""
    n = 0
    with gzip.open(out, "at") as f:
        for d in run_dirs:
            snaps = {(s["depth"], s["branch_id"]): s for s in load_snapshots(d)}
            for p in pick_positions(d, kinds):
                s = snaps[(p["depth"], p["branch_id"])]
                f.write(json.dumps({"run": os.path.basename(os.path.normpath(d)), "source": source, "kind": p["kind"], "act": p["act"],
                                    "floor": p["floor"], "depth": p["depth"], "branch_id": p["branch_id"],
                                    "upcoming_boss": s.get("upcoming_boss"), "data": s["data"]}, ensure_ascii=False) + "\n")
                n += 1
    return n


def load_positions_file(path):
    out = []
    with gzip.open(path, "rt") as f:
        for l in f:
            x = json.loads(l)
            x["run_dir"] = f"{x.get('source') or 'pos'}/{x['run']}"     # 只用来取种子名（basename）
            out.append(x)
    return out


def screen_keep(screen_probes, low=0.15):
    """筛局面：每个局面「不加牌 × 三种第三幕首领」各一场；截断战损（赢 = 掉血/最大生命，输 = 1）三种都小于 low（稳赢几乎不掉血）
    或三种都输的局面丢掉。返回保留的 (种子, 类别) 集合与各局面的读数。"""
    by = {}
    for l in open(screen_probes):
        r = json.loads(l)
        if r.get("card") is None and not r.get("error"):
            t = (r["hp_lost"] or 0) / max(1, r["max_hp"] or 1) if r.get("won") else 1.0
            by.setdefault((r["run"], r["pos"]), {})[r["boss"]] = (t, bool(r.get("won")))
    keep = {k for k, v in by.items() if len(v) >= 3 and not all(t < low for t, _ in v.values()) and any(w for _, w in v.values())}
    return keep, by


def main(argv=None):
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "prep":
        ap = argparse.ArgumentParser(description="首领探针：抽局面文件")
        ap.add_argument("--out", required=True)
        ap.add_argument("--source", default="")
        ap.add_argument("--kinds", default="pre_boss3,pre_boss3b")
        ap.add_argument("runs", nargs="+")
        a = ap.parse_args(argv[1:])
        print(prep_positions(a.runs, a.out, tuple(a.kinds.split(",")), a.source))
        return
    ap = argparse.ArgumentParser(description="首领探针")
    ap.add_argument("--out", required=True)
    ap.add_argument("--cards", required=True, help="牌表 json（fosk5 格式，取 cards 的键）")
    ap.add_argument("--runs", nargs="*", default=[], help="束搜索局目录（含 best_snapshots.jsonl.gz），每个取 --kinds 里的局面")
    ap.add_argument("--pos", nargs="*", default=[], help="按给定次序排队的局面：<局目录>:<类别>（先于 --runs）")
    ap.add_argument("--positions-file", default=None, help="prep 抽出的自包含局面文件（jsonl.gz）")
    ap.add_argument("--mode", default="probe", choices=["probe", "screen", "table"],
                    help="probe = 本机试验；screen = 只打「不加牌」筛局面；table = 「不加牌」一次 + 每张牌 × --orders")
    ap.add_argument("--orders", default="0,1,2", help="table 模式的抽牌顺序（shuffle_advance）")
    ap.add_argument("--screen-probes", default=None, help="table 模式：只跑这个筛选结果里保留的局面（screen 模式的 probes.jsonl）")
    ap.add_argument("--screen-low", type=float, default=0.15)
    ap.add_argument("--split-boss", action="store_true", help="第三幕局面按 (局面, 首领) 切成三个工作单元（放量时负载更匀）")
    ap.add_argument("--kinds", default="act1mid,pre_boss1,pre_boss2,pre_boss3")
    ap.add_argument("--shells", type=int, default=3)
    ap.add_argument("--limit-cards", type=int, default=0)
    ap.add_argument("--repeat", default="", help="逗号分隔：这些候选在每个局面里再探一遍（核对逐字相同）")
    ap.add_argument("--noise-cards", default="", help="逗号分隔：第三幕首领前的局面里，这些候选与「不加牌」在几种抽牌顺序下再探")
    ap.add_argument("--noise-orders", default="", help="逗号分隔的 shuffle_advance 值（如 1,2）")
    a = ap.parse_args(argv)
    cards = list(json.load(open(a.cards))["cards"])
    if a.limit_cards:
        cards = cards[: a.limit_cards]
    kinds = tuple(a.kinds.split(","))
    positions = [p for x in a.pos for p in pick_positions(x.rsplit(":", 1)[0], (x.rsplit(":", 1)[1],))]
    positions += [p for d in a.runs for p in pick_positions(d, kinds)]
    if a.positions_file:
        positions += load_positions_file(a.positions_file)
    if a.split_boss:
        positions = [dict(p, only_boss=b) for p in positions for b in ACT3_BOSSES]
    if a.screen_probes:
        keep, by = screen_keep(a.screen_probes, a.screen_low)
        positions = [p for p in positions if (os.path.basename(p["run_dir"]), p["kind"]) in keep]
        print(json.dumps({"screened": len(by), "kept": len(positions)}, ensure_ascii=False), flush=True)
    run(a.out, positions, cards, a.shells, tuple(x for x in a.repeat.split(",") if x),
        tuple(x for x in a.noise_cards.split(",") if x), tuple(int(x) for x in a.noise_orders.split(",") if x),
        a.mode, tuple(int(x) for x in a.orders.split(",") if x))


if __name__ == "__main__":
    main()
