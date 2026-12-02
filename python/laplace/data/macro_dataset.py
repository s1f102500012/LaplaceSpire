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


def extract_run(item: dict, cap: int) -> dict:
    """一局 → {meta, samples, card_keys}。samples 里的 c_tok 是本局局部 CardTable 的行号。"""
    from ..models.macro_features import CardTable, encode_state
    from ..search.scoring import node_scores

    cat, scat, vocab = _W["cat"], _W["scat"], _W["vocab"]
    vocab.warn_oov = False
    table = CardTable()
    end = item["end"]
    picked, seen = [], set()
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
            sk = obs.get("screenKind")
            if sk in SKIP_SCREENS:
                continue
            if sk != "map" and len(r.get("legal_actions") or []) < 2:
                continue
            s = _sig(obs)
            if s in seen:
                continue
            seen.add(s)
            picked.append(obs)
            run = obs.get("run") or {}
            char, seed, mode = run.get("character"), run.get("seed"), run.get("gameMode")
    if len(picked) > cap:
        idx = sorted({round(i * (len(picked) - 1) / (cap - 1)) for i in range(cap)})
        picked = [picked[i] for i in idx]
    samples = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for obs in picked:
            run, p = obs.get("run") or {}, obs.get("player") or {}
            act = int(run.get("act") or 1)
            e = encode_state(obs, cat, vocab, table)
            sc = node_scores(obs, scat)
            e.update(labels_of(end, act))
            e.update({
                "act": act, "floor": int(run.get("floor") or 0), "screen": obs.get("screenKind"),
                "hp_frac": float((p.get("hp") or 0) / max(1, p.get("maxHp") or 1)),
                "v0_total": sc["total"], "v0_surv": sc["surv"], "v0_scale": sc["scale"], "v0_tempo": sc["tempo"],
            })
            samples.append(e)
    meta = {"family": item["family"], "version": item["version"], "run_id": item["run_id"], "character": char,
            "seed": seed, "game_mode": mode, "won": bool(end.get("won")), "death_floor": end.get("death_floor"),
            "n_steps": n_steps, "n_picked": len(samples)}
    return {"meta": meta, "samples": samples, "card_keys": table.keys}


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
    samples, runs = [], []
    if workers > 1:
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        with ctx.Pool(workers, initializer=_worker_init, initargs=(catalog_path,)) as pool:
            it = pool.imap(_extract_star, jobs, chunksize=4)
            results = _consume(it, len(jobs), log)
            for res in results:
                _merge(res, table, samples, runs)
    else:
        _worker_init(catalog_path)
        for i, j in enumerate(jobs):
            _merge(extract_run(*j), table, samples, runs)
    stats["samples"] = len(samples)
    stats["card_keys"] = len(table)
    cache = {"version": 1, "samples": samples, "runs": runs, "card_keys": table.keys, "stats": dict(stats),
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


def _merge(res, table, samples, runs):
    remap = np.array([0] + [table.intern(k) for k in res["card_keys"][1:]], dtype=np.int32)
    ri = len(runs)
    runs.append(res["meta"])
    for s in res["samples"]:
        s["c_tok"] = remap[s["c_tok"]] if len(s["c_tok"]) else s["c_tok"]
        s["run"] = ri
        samples.append(s)


def load_cache(path: str) -> dict:
    with open(path, "rb") as f:
        return pickle.load(f)


# ---------------------------------------------------------------- 权重与切分


def fold_of(game_mode, seed, n_folds: int = 5) -> int:
    return group_bucket(game_mode, seed) % n_folds


def assign(cache: dict, n_folds: int = 5) -> None:
    """给每条样本加 family / seed_key / fold / w（训练权）/ w_seed（同种子防主导）。"""
    runs = cache["runs"]
    M = Counter()
    for s in cache["samples"]:
        r = runs[s["run"]]
        M[(r["family"], r["game_mode"], r["character"], r["seed"])] += 1
    for s in cache["samples"]:
        r = runs[s["run"]]
        m = M[(r["family"], r["game_mode"], r["character"], r["seed"])]
        s["family"] = r["family"]
        s["seed_key"] = f"{r['game_mode']}:{r['seed']}"
        s["fold"] = fold_of(r["game_mode"], r["seed"], n_folds)
        s["w_seed"] = 1.0 / math.sqrt(max(1.0, m / SEED_M0))
        s["w"] = SRC_WEIGHT[r["family"]] * s["w_seed"]


def fold_split(samples: list[dict], test_fold: int, n_folds: int = 5) -> dict[str, list[dict]]:
    """测试 = test_fold，验证 = (test_fold + 1) % n_folds（早停与温度），其余训练。"""
    vf = (test_fold + 1) % n_folds
    out = {"train": [], "val": [], "test": []}
    for s in samples:
        k = "test" if s["fold"] == test_fold else ("val" if s["fold"] == vf else "train")
        out[k].append(s)
    return out


def assert_folds_no_leak(samples: list[dict]) -> dict:
    by = defaultdict(set)
    for s in samples:
        by[s["seed_key"]].add(s["fold"])
    bad = {k: v for k, v in by.items() if len(v) > 1}
    assert not bad, f"{len(bad)} 颗种子跨折：{list(bad)[:5]}"
    return {"seeds": len(by)}


def assert_split_no_leak(split: dict[str, list[dict]]) -> None:
    g = {k: {s["seed_key"] for s in v} for k, v in split.items()}
    for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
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
