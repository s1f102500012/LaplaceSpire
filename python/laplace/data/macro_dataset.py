"""局外估值样本（规格 3 第 4.5 节 (1)）：从整局 `*.macro.jsonl` 抽状态步，带 y_win / y_prog / y_act 标签。

来源：
- 束搜索（`--beam 版本=目录`，目录下找 `best_trajectory.macro.jsonl`，即最终分支重走的整局轨迹），w_src = 1.0；
- 贪心启发式整局（`--greedy 目录`，目录下找 `logs/*.macro.jsonl`），w_src = 0.25。
只收走到终局（won / dead）的局；没有 end 记录或 aborted 的局不收（记数）。

抽步：屏幕是 map 的步（地图边界）与合法动作 ≥ 2 的决策步（不含 combat / crystal_sphere）；同一局里状态签名
（层、屏幕、血、金、牌组、遗物、药水）相同的只留第一条；每局最多 `cap` 条（均匀取）。
同种子防主导：同一 (来源族, 模式, 角色, 种子) 共 M 条时每条乘 1/sqrt(max(1, M/30))。束搜索 v0 / v0.1 / v0.2
同种子算同一族同一颗种子；四种贪心策略同种子也算一颗。

切分：按 (模式, 种子) 哈希（`splits.group_bucket`）% n_folds 做按种子的 K 折；束搜索与贪心共用 ACC 种子，同一颗种子
不论来源都落在同一折。`assert_folds_no_leak` 检查每个种子只在一折里出现。

另带「到达第 48 层（第三幕首领战）」标签 y_r48：这批束搜索把第三幕第一只首领当成整局最后一战定价，死在第 49 层的局
有一部分是它造成的；y_r48 不受影响。
"""
from __future__ import annotations

import glob
import json
import math
import os
import pickle
import warnings
from collections import Counter, defaultdict

import numpy as np

from . import holdout
from .catalog import Catalog
from .splits import group_bucket

SRC_WEIGHT = {"beam": 1.0, "greedy": 0.25}
SKIP_SCREENS = {"combat", "crystal_sphere", "game_over"}
SEED_M0 = 30.0


# ---------------------------------------------------------------- 文件发现


def _last_line(p: str) -> bytes:
    with open(p, "rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        buf = b""
        while pos > 0:
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            if buf.rstrip(b"\n").count(b"\n") >= 1:
                break
    return buf.rstrip(b"\n").split(b"\n")[-1]


def read_end(p: str) -> dict | None:
    try:
        e = json.loads(_last_line(p))
    except Exception:
        return None
    return e if e.get("kind") == "end" else None


def discover(beam: list[tuple[str, str]], greedy: list[str], stats: Counter) -> list[dict]:
    """返回 [{path, family, version, run_id, end}]，同 (族, 版本, run_id) 重复的留修改时间最新的一份。"""
    cands = []
    for ver, root in beam:
        for p in sorted(glob.glob(os.path.join(root, "**", "best_trajectory.macro.jsonl"), recursive=True)):
            cands.append(("beam", ver, p))
    for root in greedy:
        for p in sorted(glob.glob(os.path.join(root, "**", "logs", "*.macro.jsonl"), recursive=True)):
            cands.append(("greedy", None, p))
    best = {}
    for fam, ver, p in cands:
        e = read_end(p)
        if e is None:
            stats[f"{fam}:no_end"] += 1
            continue
        if e.get("aborted"):
            stats[f"{fam}:aborted"] += 1
            continue
        if holdout.mentions_holdout(e.get("run_id")) or holdout.mentions_holdout(p):
            raise holdout.HoldoutError(f"数据抽取：{p} 属于留出集（{holdout.HOLDOUT_PREFIXES}），任何训练数据都不许碰")
        if holdout.mentions_dev(e.get("run_id")) or holdout.mentions_dev(p):
            stats[f"{fam}:dev_excluded"] += 1      # 开发集（LDV- / LDW-）只做评测：显式排除并计数
            continue
        v = ver if fam == "beam" else ",".join(e.get("policy_tags") or ["?"])
        k = (fam, v, e["run_id"])
        if k in best:
            stats[f"{fam}:dup_run"] += 1
            if os.path.getmtime(p) <= os.path.getmtime(best[k]["path"]):
                continue
        best[k] = {"path": p, "family": fam, "version": v, "run_id": e["run_id"], "end": e}
    return [best[k] for k in sorted(best)]


# ---------------------------------------------------------------- 标签


def labels_of(end: dict, act: int) -> dict:
    won = bool(end.get("won"))
    df = int(end.get("death_floor") or 0)
    da = int(end.get("death_act") or 0)
    if won:
        e = end.get("end") or {}
        hp, mhp = e.get("hp") or end.get("final_hp") or 0, e.get("maxHp") or end.get("final_max_hp") or 1
        y_prog = 0.85 + 0.15 * (max(0, hp) / max(1, mhp)) ** 0.7
    else:
        final_boss = df >= 49
        # 外壳没有给首领余血：第二项按规格取 0.025
        y_prog = 0.75 * min(1.0, df / 49.0) + (0.025 if final_boss else 0.0)
    return {"y_win": float(won), "y_prog": float(y_prog), "y_act": float(won or da > act),
            "y_r48": float(won or df >= 48)}


# ---------------------------------------------------------------- 单局抽取（可在子进程里跑）

_W = {}


def _worker_init(catalog_path: str):
    from ..models.macro_features import build_macro_vocab
    from ..search.scoring import Cat

    with open(catalog_path) as f:
        raw = json.load(f)
    _W["cat"] = Catalog(raw)
    _W["scat"] = Cat(raw)
    _W["vocab"] = build_macro_vocab(_W["cat"])


def _sig(obs) -> str:
    run, p = obs.get("run") or {}, obs.get("player") or {}
    deck = sorted(f"{c.get('id')}+{c.get('upgrades') or 0}+{(c.get('enchantment') or {}).get('id')}" for c in p.get("deck") or [])
    rel = sorted(f"{r.get('id')}:{r.get('counter')}" for r in p.get("relics") or [])
    return json.dumps([run.get("floor"), obs.get("screenKind"), p.get("hp"), p.get("maxHp"), p.get("gold"), deck, rel,
                       p.get("potionSlots")], separators=(",", ":"))


AUX_KEYS = ("y_boss_loss", "y_next_loss", "y_elite_loss")
DEATH_LOSS = 1.2


def combat_log_path(item: dict) -> str:
    """束搜索：同目录 best_trajectory.combat.jsonl；贪心：同名 .combat.jsonl。"""
    p = item["path"]
    if item["family"] == "beam":
        return os.path.join(os.path.dirname(p), "best_trajectory.combat.jsonl")
    return p[: -len(".macro.jsonl")] + ".combat.jsonl"


def final_branch_combats(run_dir: str) -> list[dict] | None:
    """束搜索局目录里没有 best_trajectory.combat.jsonl（云上只留了 combats.jsonl）时，从 summary.json 的 final_branch_id 沿
    layers.jsonl 的 parent_id 回溯到根，按分支顺序取各节点的 combat_ids，到 combats.jsonl 里取原始战斗记录。
    在同时有两份文件的旧批次上核对过：逐场的层、遭遇、战末生命与 macro_step 都与 best_trajectory.combat.jsonl 相同。缺文件返回 None。"""
    paths = [os.path.join(run_dir, f) for f in ("summary.json", "layers.jsonl", "combats.jsonl")]
    if not all(os.path.exists(p) for p in paths):
        return None
    with open(paths[0]) as f:
        fb = json.load(f).get("final_branch_id")
    if not fb:
        return None
    nodes = {}
    with open(paths[1]) as f:
        for line in f:
            if not line.strip():
                continue
            x = json.loads(line)
            for k in ("survivors", "pruned", "won"):
                for n in x.get(k) or []:
                    if isinstance(n, dict) and n.get("branch_id"):
                        nodes[n["branch_id"]] = n
    chain, b, guard = [], fb, 0
    while b and guard < 200:
        n = nodes.get(b)
        if n is None:
            return None
        chain.append(n)
        b, guard = n.get("parent_id"), guard + 1
    cids = [c for n in reversed(chain) for c in (n.get("combat_ids") or [])]
    want = set(cids)
    rec = {}
    with open(paths[2]) as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("combat_id") in want and r["combat_id"] not in rec:
                rec[r["combat_id"]] = r
    if any(c not in rec for c in cids):
        return None
    return [rec[c] for c in cids]


def read_combats(path: str) -> list[dict] | None:
    """战斗日志 → [{step, act, floor, room, loss, won, potions}]（定义见 search/oracle_tel.combat_record）。没有文件返回 None。
    束搜索的 best_trajectory.combat.jsonl 不在时用 final_branch_combats 从同目录的 combats.jsonl / layers.jsonl 重建。"""
    from ..search.oracle_tel import combat_record

    if not os.path.exists(path):
        if os.path.basename(path) == "best_trajectory.combat.jsonl":
            raw = final_branch_combats(os.path.dirname(path))
            return None if raw is None else [combat_record(r) for r in raw if r.get("kind") == "combat"]
        return None
    out = []
    with open(path) as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") != "combat":
                continue
            out.append(combat_record(r))
    return out


def aux_targets(combats: list[dict] | None, step: int, act: int, end: dict) -> dict:
    """规格外的加密监督（设计方 P0）：本幕首领掉血比例（死在首领或之前记 1.2）、本幕剩余战斗平均掉血、本幕剩余精英平均掉血。
    「剩余」= 本局里 macro_step ≥ 当前步、同一幕的战斗。算不出来的记 nan（训练时按掩码跳过）。"""
    nan = float("nan")
    if combats is None:
        return {k: nan for k in AUX_KEYS}
    rem = [c for c in combats if c["step"] is not None and c["step"] >= step and c["act"] == act]
    died_here = (not end.get("won")) and int(end.get("death_act") or 0) == act
    boss = sorted([c for c in rem if c["room"] == "Boss"], key=lambda c: c["floor"] or 0)
    if boss:
        yb = boss[0]["loss"]
    elif died_here:
        yb = DEATH_LOSS
    else:
        yb = nan
    yn = float(np.mean([c["loss"] for c in rem])) if rem else (DEATH_LOSS if died_here else nan)
    el = [c["loss"] for c in rem if c["room"] == "Elite"]
    ye = float(np.mean(el)) if el else nan
    return {"y_boss_loss": yb, "y_next_loss": yn, "y_elite_loss": ye}


from ..search.oracle_tel import F_TEL, TEL_NAMES  # noqa: E402  遥测口径的唯一定义


def telemetry(combats: list[dict] | None, step: int, act: int) -> np.ndarray:
    """战斗遥测（v1.2）：只用 macro_step < 当前步的战斗，不看未来；各维定义见 search/oracle_tel.telemetry_list。"""
    from ..search.oracle_tel import telemetry_list

    if not combats:
        return np.zeros(F_TEL, np.float32)
    past = [c for c in combats if c["step"] is not None and c["step"] < step]
    return np.array(telemetry_list(past, act), np.float32)


def _split_up(x: str):
    if "+" in x:
        a, b = x.rsplit("+", 1)
        if b.isdigit():
            return a, int(b)
    return x, 0


def obs_from_summary(st: dict, ctx_obs: dict, cat) -> dict:
    """束搜索 layers.jsonl 的 state_after 摘要 + 同一局同一幕的一条真实观测（取地图结构与全知字段）→ 近似观测。
    摘要里没有附魔 / 苦难 / 成长 / 遗物计数，这些按缺省；地图结构与首领按同种子同幕的真实观测（同种子地图相同）。"""
    deck = []
    for x in st.get("deck") or []:
        cid, up = _split_up(x)
        meta = cat.cards.get(cid) or {}
        deck.append({"id": cid, "upgrades": up, "type": meta.get("type"), "rarity": meta.get("rarity"),
                     "enchantment": None, "affliction": None, "growth": None})
    run = dict(ctx_obs.get("run") or {})
    run.update({"act": st.get("act"), "floor": st.get("floor"), "actFloor": st.get("actFloor"), "dominion": st.get("dominion")})
    m = dict(ctx_obs.get("map") or {})
    m["current"] = st.get("map")
    return {"screenKind": "map", "run": run, "map": m, "omniscient": ctx_obs.get("omniscient"), "screen": {"kind": "map"},
            "player": {"hp": st.get("hp"), "maxHp": st.get("maxHp"), "gold": st.get("gold"), "deck": deck,
                       "relics": [{"id": r, "stack": 1, "counter": None} for r in st.get("relics") or []],
                       "potionSlots": list(st.get("potions") or [])}}


def sibling_pairs(layers_path: str) -> tuple[list[tuple[dict, dict, int]], Counter]:
    """同一层不同幸存分支：子树里有真通关（won）的 vs 子树叶子全部是真战死（died）的 → 一对（通关方在前）。
    子树里只要有 beam_cut / dedup / 未结束的叶子就不算战死，不进成对样本。返回 [(胜方节点, 负方节点, 层号)] 与计数。"""
    st = Counter()
    if not os.path.exists(layers_path):
        st["no_layers"] += 1
        return [], st
    nodes, children = {}, defaultdict(list)
    layers = []
    with open(layers_path) as f:
        for line in f:
            if line.strip():
                layers.append(json.loads(line))
    for L in layers:
        for k in ("survivors", "pruned", "won"):
            for b in L.get(k) or []:
                status = "won" if k == "won" else (b.get("prune_reason") or "alive")
                nodes[b["branch_id"]] = (status, b)
                children[b.get("parent_id")].append(b["branch_id"])
    memo = {}

    def leaves(i):
        if i in memo:
            return memo[i]
        ch = children.get(i) or []
        r = Counter([nodes[i][0]]) if not ch else sum((leaves(c) for c in ch), Counter())
        memo[i] = r
        return r

    out = []
    for L in layers:
        win, dead = [], []
        for b in L.get("survivors") or []:
            lv = leaves(b["branch_id"])
            if lv["won"]:
                win.append(b)
            elif set(lv) <= {"died"}:
                dead.append(b)
            else:
                st["sibling_unknown"] += 1
        for a in win:
            for d in dead:
                out.append((a, d, L.get("depth")))
        st["pairs"] += len(win) * len(dead)
    return out, st


def extract_run(item: dict, cap: int, with_pairs: bool = True) -> dict:
    """一局 → {meta, samples, pairs, card_keys}。samples / pairs 里的 c_tok 是本局局部 CardTable 的行号。"""
    from ..models.macro_features import CardTable, encode_state
    from ..search.scoring import node_scores

    cat, scat, vocab = _W["cat"], _W["scat"], _W["vocab"]
    vocab.warn_oov = False
    table = CardTable()
    end = item["end"]
    source = "beam" if item["family"] == "beam" else item["version"]
    picked, seen = [], set()
    ctx = {}
    char = seed = mode = None
    n_steps = 0
    with open(item["path"]) as f:
        for line in f:
            if '"kind":"step"' not in line[:40] and '"kind": "step"' not in line[:40]:
                continue
            r = json.loads(line)
            obs = r.get("observation")
            if not obs:
                continue
            n_steps += 1
            a_ = (obs.get("run") or {}).get("act")
            if a_ not in ctx and (obs.get("map") or {}).get("nodes"):
                ctx[a_] = {"run": obs.get("run"), "map": obs.get("map"), "omniscient": obs.get("omniscient")}
            sk = obs.get("screenKind")
            if sk in SKIP_SCREENS:
                continue
            if sk != "map" and len(r.get("legal_actions") or []) < 2:
                continue
            s = _sig(obs)
            if s in seen:
                continue
            seen.add(s)
            picked.append((int(r.get("step") if r.get("step") is not None else obs.get("step") or 0), obs))
            run = obs.get("run") or {}
            char, seed, mode = run.get("character"), run.get("seed"), run.get("gameMode")
    if len(picked) > cap:
        idx = sorted({round(i * (len(picked) - 1) / (cap - 1)) for i in range(cap)})
        picked = [picked[i] for i in idx]
    combats = read_combats(combat_log_path(item))
    n_comb = None if combats is None else len(combats)
    samples, pairs = [], []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for step, obs in picked:
            run, p = obs.get("run") or {}, obs.get("player") or {}
            act = int(run.get("act") or 1)
            sc = node_scores(obs, scat)
            e = encode_state(obs, cat, vocab, table, source=source, v0=sc)
            e.update(labels_of(end, act))
            e.update(aux_targets(combats, step, act, end))
            e["x_tel"] = telemetry(combats, step, act)
            e.update({
                "act": act, "floor": int(run.get("floor") or 0), "screen": obs.get("screenKind"), "step": step,
                "hp_frac": float((p.get("hp") or 0) / max(1, p.get("maxHp") or 1)),
                "v0_total": sc["total"], "v0_surv": sc["surv"], "v0_scale": sc["scale"], "v0_tempo": sc["tempo"],
                "v0_deck": sc["_deck_score"],
            })
            samples.append(e)
        pst = Counter()
        if with_pairs and item["family"] == "beam":
            raw, pst = sibling_pairs(os.path.join(os.path.dirname(item["path"]), "layers.jsonl"))
            for a, d, depth in raw:
                sa, sd = a.get("state_after") or {}, d.get("state_after") or {}
                c = ctx.get(sa.get("act"))
                if c is None or sa.get("act") != sd.get("act"):
                    pst["pair_no_ctx"] += 1
                    continue
                enc = []
                for stt in (sa, sd):
                    o = obs_from_summary(stt, c, cat)
                    sc = node_scores(o, scat)
                    enc.append(encode_state(o, cat, vocab, table, source="beam", v0=sc))
                    enc[-1].update({"v0_total": sc["total"], "v0_deck": sc["_deck_score"],
                                    "hp_frac": float((stt.get("hp") or 0) / max(1, stt.get("maxHp") or 1))})
                pairs.append({"a": enc[0], "b": enc[1], "act": sa.get("act"), "floor": sa.get("floor"), "depth": depth})
    meta = {"family": item["family"], "version": item["version"], "source": source, "run_id": item["run_id"],
            "character": char, "seed": seed, "game_mode": mode, "won": bool(end.get("won")),
            "death_floor": end.get("death_floor"), "death_act": end.get("death_act"), "n_steps": n_steps,
            "n_picked": len(samples), "n_combats_log": n_comb, "n_combats_end": end.get("combats"),
            "pair_stats": dict(pst)}
    return {"meta": meta, "samples": samples, "pairs": pairs, "card_keys": table.keys}


def _extract_star(args):
    return extract_run(*args)


def build_cache(beam, greedy, catalog_path: str, out_path: str, cap_beam: int = 120, cap_greedy: int = 40,
                workers: int = 4, limit: int | None = None, log=print) -> dict:
    """抽全部样本写缓存（pickle）。返回缓存字典：{samples, runs, card_keys, stats}。"""
    from ..models.macro_features import CardTable

    stats = Counter()
    items = discover(beam, greedy, stats)
    if limit:
        # 冒烟：每族各取前 limit 局
        by = defaultdict(list)
        for it in items:
            by[it["family"]].append(it)
        items = [it for v in by.values() for it in v[:limit]]
    log(f"整局文件 {len(items)} 个（{dict(Counter(it['family'] for it in items))}），跳过 {dict(stats)}")
    jobs = [(it, cap_beam if it["family"] == "beam" else cap_greedy) for it in items]
    table = CardTable()
    samples, runs, pairs = [], [], []
    if workers > 1:
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        with ctx.Pool(workers, initializer=_worker_init, initargs=(catalog_path,)) as pool:
            it = pool.imap(_extract_star, jobs, chunksize=4)
            results = _consume(it, len(jobs), log)
            for res in results:
                _merge(res, table, samples, runs, pairs)
    else:
        _worker_init(catalog_path)
        for i, j in enumerate(jobs):
            _merge(extract_run(*j), table, samples, runs, pairs)
    stats["samples"] = len(samples)
    stats["card_keys"] = len(table)
    for r in runs:
        if r["n_combats_log"] is None:
            stats[f"{r['family']}:no_combat_log"] += 1
        elif r["n_combats_end"] is not None and r["n_combats_log"] != r["n_combats_end"]:
            stats[f"{r['family']}:combat_count_mismatch"] += 1
        for k, v in (r.get("pair_stats") or {}).items():
            stats[f"pairs:{k}"] += v
    stats["pairs_kept"] = len(pairs)
    cache = {"version": 2, "samples": samples, "runs": runs, "pairs": pairs, "card_keys": table.keys, "stats": dict(stats),
             "cap_beam": cap_beam, "cap_greedy": cap_greedy}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        pickle.dump(cache, f, protocol=pickle.HIGHEST_PROTOCOL)
    log(f"缓存 {out_path}：样本 {len(samples)}，牌键 {len(table)}，{os.path.getsize(out_path) / 1e6:.1f} MB")
    return cache


def _consume(it, n, log):
    out = []
    for i, r in enumerate(it):
        out.append(r)
        if (i + 1) % 200 == 0:
            log(f"  已抽 {i + 1}/{n} 局")
    return out


def _merge(res, table, samples, runs, pairs=None):
    remap = np.array([0] + [table.intern(k) for k in res["card_keys"][1:]], dtype=np.int32)
    ri = len(runs)
    runs.append(res["meta"])
    for s in res["samples"]:
        s["c_tok"] = remap[s["c_tok"]] if len(s["c_tok"]) else s["c_tok"]
        s["run"] = ri
        samples.append(s)
    for pr in res.get("pairs") or []:
        for k in ("a", "b"):
            pr[k]["c_tok"] = remap[pr[k]["c_tok"]] if len(pr[k]["c_tok"]) else pr[k]["c_tok"]
        pr["run"] = ri
        if pairs is not None:
            pairs.append(pr)


def merge_caches(paths: list[str], out_path: str, log=print) -> dict:
    """把几份缓存合成一份：牌键表重新编号（c_tok 重映射），runs / samples / pairs 依次拼接（样本的 run 下标平移）。"""
    from ..models.macro_features import CardTable

    table = CardTable()
    samples, runs, pairs = [], [], []
    stats = Counter()
    for p in paths:
        c = load_cache(p)
        remap = np.array([0] + [table.intern(k) for k in c["card_keys"][1:]], dtype=np.int32)
        off = len(runs)
        runs.extend(c["runs"])
        for s_ in c["samples"]:
            s_["c_tok"] = remap[s_["c_tok"]] if len(s_["c_tok"]) else s_["c_tok"]
            s_["run"] = s_["run"] + off
            samples.append(s_)
        for pr in c.get("pairs") or []:
            for k in ("a", "b"):
                pr[k]["c_tok"] = remap[pr[k]["c_tok"]] if len(pr[k]["c_tok"]) else pr[k]["c_tok"]
            pr["run"] = pr["run"] + off
            pairs.append(pr)
        for k, v in (c.get("stats") or {}).items():
            if isinstance(v, (int, float)):
                stats[f"{os.path.basename(p)}:{k}"] += v
        log(f"  并入 {p}：局 {len(c['runs'])}，样本 {len(c['samples'])}，成对 {len(c.get('pairs') or [])}")
    cache = {"version": 2, "samples": samples, "runs": runs, "pairs": pairs, "card_keys": table.keys, "stats": dict(stats),
             "merged_from": [os.path.basename(p) for p in paths]}
    with open(out_path, "wb") as f:
        pickle.dump(cache, f, protocol=pickle.HIGHEST_PROTOCOL)
    log(f"合并缓存 {out_path}：局 {len(runs)}，样本 {len(samples)}，成对 {len(pairs)}，牌键 {len(table)}")
    return cache


def load_cache(path: str) -> dict:
    with open(path, "rb") as f:
        return pickle.load(f)


# ---------------------------------------------------------------- 权重与切分


def fold_of(game_mode, seed, n_folds: int = 5) -> int:
    return group_bucket(game_mode, seed) % n_folds


def assign(cache: dict, n_folds: int = 5, greedy_weight: float | None = None, holdout_seeds: set | None = None,
           character: str | None = None) -> None:
    """给每条样本（与成对样本）加 family / source / character / seed_key / fold / w（逐条训练权）/ w_seed / w_run。
    - w_seed：同种子防主导 1/sqrt(max(1, M/30))（逐条用，v1 口径）；
    - w_run：按局抽步时每局的权重 = 来源权 × 1/sqrt(同族同种子局数)（v1.1 的每 epoch 每局抽几步用它）；
    - holdout_seeds 里的种子 fold = -1（不进任何折的训练 / 验证，评测时单独报）；
    - character 不为空时，其它角色的样本 fold = -2（整体排除）。"""
    src_w = dict(SRC_WEIGHT)
    if greedy_weight is not None:
        src_w["greedy"] = greedy_weight
    holdout_seeds = holdout_seeds or set()
    runs = cache["runs"]
    M, R = Counter(), Counter()
    for s in cache["samples"]:
        r = runs[s["run"]]
        M[(r["family"], r["game_mode"], r["character"], r["seed"])] += 1
    for r in runs:
        R[(r["family"], r["game_mode"], r["character"], r["seed"])] += 1

    def fold(r):
        if character and r["character"] != character:
            return -2
        if r["seed"] in holdout_seeds:
            return -1
        return fold_of(r["game_mode"], r["seed"], n_folds)

    for s in cache["samples"]:
        r = runs[s["run"]]
        key = (r["family"], r["game_mode"], r["character"], r["seed"])
        s["family"] = r["family"]
        s["source"] = r.get("source") or ("beam" if r["family"] == "beam" else r["version"])
        s["character"] = r["character"]
        s["seed_key"] = f"{r['game_mode']}:{r['seed']}"
        s["fold"] = fold(r)
        s["w_seed"] = 1.0 / math.sqrt(max(1.0, M[key] / SEED_M0))
        s["w"] = src_w[r["family"]] * s["w_seed"]
        s["w_run"] = src_w[r["family"]] / math.sqrt(R[key])
    for pr in cache.get("pairs") or []:
        r = runs[pr["run"]]
        pr["seed_key"] = f"{r['game_mode']}:{r['seed']}"
        pr["fold"] = fold(r)
        pr["character"] = r["character"]


def fold_split(samples: list[dict], test_fold: int, n_folds: int = 5) -> dict[str, list[dict]]:
    """测试 = test_fold，验证 = (test_fold + 1) % n_folds（早停与温度），其余训练；fold = -1（留出）进 holdout，-2 丢弃。"""
    vf = (test_fold + 1) % n_folds
    out = {"train": [], "val": [], "test": [], "holdout": []}
    for s in samples:
        if s["fold"] == -2:
            continue
        if s["fold"] == -1:
            out["holdout"].append(s)
            continue
        k = "test" if s["fold"] == test_fold else ("val" if s["fold"] == vf else "train")
        out[k].append(s)
    return out


def assert_folds_no_leak(samples: list[dict]) -> dict:
    by = defaultdict(set)
    for s in samples:
        if s["fold"] < 0:
            continue
        by[s["seed_key"]].add(s["fold"])
    bad = {k: v for k, v in by.items() if len(v) > 1}
    assert not bad, f"{len(bad)} 颗种子跨折：{list(bad)[:5]}"
    return {"seeds": len(by)}


def assert_split_no_leak(split: dict[str, list[dict]]) -> None:
    g = {k: {s["seed_key"] for s in v} for k, v in split.items()}
    for a, b in (("train", "val"), ("train", "test"), ("val", "test"), ("train", "holdout"), ("val", "holdout")):
        if a not in g or b not in g:
            continue
        assert not (g[a] & g[b]), f"{a}/{b} 有共同种子：{sorted(g[a] & g[b])[:5]}"


def inventory(cache: dict) -> list[dict]:
    """按 (族, 版本) 清点：局数、样本数、种子数、通关数、到达 48 层数。"""
    rows = defaultdict(lambda: {"runs": 0, "samples": 0, "seeds": set(), "won": 0, "r48": 0, "steps": 0})
    for r in cache["runs"]:
        k = (r["family"], r["version"])
        x = rows[k]
        x["runs"] += 1
        x["samples"] += r["n_picked"]
        x["steps"] += r["n_steps"]
        x["seeds"].add(r["seed"])
        x["won"] += r["won"]
        x["r48"] += bool(r["won"] or (r["death_floor"] or 0) >= 48)
    out = []
    for k in sorted(rows):
        x = rows[k]
        out.append({"family": k[0], "version": k[1], "runs": x["runs"], "steps": x["steps"], "samples": x["samples"],
                    "seeds": len(x["seeds"]), "won": x["won"], "reach48": x["r48"]})
    return out


def main(argv=None):
    import argparse
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "merge":
        mp_ = argparse.ArgumentParser(description="合并几份局外估值缓存")
        mp_.add_argument("--out", required=True)
        mp_.add_argument("caches", nargs="+")
        m = mp_.parse_args(argv[1:])
        cache = merge_caches(m.caches, m.out)
        for row in inventory(cache):
            print(json.dumps(row, ensure_ascii=False))
        return
    ap = argparse.ArgumentParser(description="抽局外估值样本缓存")
    ap.add_argument("--beam", action="append", default=[], help="版本=目录（可多次）")
    ap.add_argument("--greedy", action="append", default=[], help="贪心整局目录（可多次）")
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cap-beam", type=int, default=120)
    ap.add_argument("--cap-greedy", type=int, default=40)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=None)
    a = ap.parse_args(argv)
    beam = [tuple(x.split("=", 1)) for x in a.beam]
    cache = build_cache(beam, a.greedy, a.catalog, a.out, a.cap_beam, a.cap_greedy, a.workers, a.limit)
    for row in inventory(cache):
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
