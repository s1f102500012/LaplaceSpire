"""把数据抽取（`data/policy_dataset.py` 的产物目录）接成策略头的训练样本。不另写抽取。

产物目录里：samples.jsonl.gz（决策步，带规范化合法动作 `legal`、`chosen`、`R`、`won`、`dedup_weight`、`line`）、
trajectories.jsonl（每条轨迹的 `root` 下标 + 宏观日志相对路径 `macro`）、divergences.jsonl.gz、pairs.jsonl.gz、stats.json（`roots`）。
状态编码器要完整观测：按「roots[root] / macro + line」回查宏观日志的那一行（只解析需要的行），再用抽取模块的 `canon_legal`
把原始合法动作规范化——保证候选顺序与抽取产物的 `legal` 逐个相同（对不上的步计数并跳过）。每个规范化动作取第一次出现的原始
动作条目做特征。

- 分歧加权：轨迹在分歧点（divergences 里出现的 (traj, step)）及其后 3 个保留的决策步 `div = True`；
- 成对样本：缺省只用 `win_vs_loss` 的对（胜对负），权 = `--pair-weight-scale`（训练脚本里再乘 w_pref）；状态取胜方那一步；
- 只收束搜索来源（`source_kind == beam`），贪心样本缺省丢掉（`include_greedy=True` 才收，供以后消融）。
"""
from __future__ import annotations

import gzip
import json
import os
import warnings
from collections import defaultdict

import numpy as np

from ..data import holdout
from ..data.policy_dataset import canon_legal


def _jsonl(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def load_policy_dir(d: str, encode_fn, include_greedy=False, pairs_mode="win_vs_loss", max_runs=None, roots=None, log=print):
    """encode_fn(obs, raw_legal_list, x_tel) → (state, actions)。返回 (steps, pairs, stats)。
    roots：覆盖 stats.json 里的 roots（产物换机器后用）。"""
    stats = json.load(open(os.path.join(d, "stats.json")))
    roots = roots or stats.get("roots") or {}
    trajs = {t["traj"]: t for t in _jsonl(os.path.join(d, "trajectories.jsonl"))}
    for t in trajs.values():
        holdout.check_one(t["seed"], f"策略数据 {d}")
    by_traj = defaultdict(list)
    for s in _jsonl(os.path.join(d, "samples.jsonl.gz")):
        t = trajs.get(s["traj"])
        if t is None or (t["source_kind"] != "beam" and not include_greedy):
            continue
        by_traj[s["traj"]].append(s)
    div_steps = defaultdict(set)
    for v in _jsonl(os.path.join(d, "divergences.jsonl.gz")):
        if v.get("sig_level", "exact") != "exact":
            continue
        for lst in v["options"].values():
            for o in lst:
                div_steps[o["traj"]].add(o["step"])
    want_pairs = defaultdict(list)
    for p in _jsonl(os.path.join(d, "pairs.jsonl.gz")):
        if p.get("sig_level", "exact") != "exact":
            continue
        if pairs_mode == "win_vs_loss" and not p.get("win_vs_loss"):
            continue
        if p.get("tie"):
            continue
        want_pairs[(p["pos"]["traj"], p["pos"]["step"])].append(p)
    keys = sorted(by_traj)
    if max_runs:
        keys = keys[:max_runs]
    steps, pairs = [], []
    st = defaultdict(int)
    for n_t, tk in enumerate(keys):
        t = trajs[tk]
        smp = sorted(by_traj[tk], key=lambda s: s["step"])
        lines = {s["line"]: s for s in smp}
        path = os.path.join(roots[str(t["root"])], t["macro"])
        if not os.path.exists(path):
            st["missing_log"] += 1
            continue
        ords = {s["step"]: i for i, s in enumerate(smp)}
        dv = {ords[x] for x in div_steps.get(tk, ()) if x in ords}
        with open(path) as f:
            for ln, raw in enumerate(f):
                s = lines.get(ln)
                if s is None:
                    continue
                r = json.loads(raw)
                obs, legal = r["observation"], r.get("legal_actions") or []
                ck, _, raw2i = canon_legal(legal, obs.get("screen") or {})
                if ck != s["legal"]:
                    st["legal_mismatch"] += 1
                    continue
                first = {}
                for a in legal:
                    first.setdefault(raw2i[a.get("key")], a)
                reps = [first[i] for i in range(len(ck))]
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    state, acts = encode_fn(obs, reps, r.get("x_tel"))
                o = ords[s["step"]]
                base = {"state": state, "actions": acts, "keys": ck, "screen": s["screen_class"], "act": s.get("act"),
                        "floor": s.get("floor"), "seed": s["seed"], "seed_key": f"Standard:{s['seed']}", "source": "beam" if
                        t["source_kind"] == "beam" else s["source"], "use": 1.0}
                steps.append(dict(base, type="step", chosen=s["chosen"], chosen_key=ck[s["chosen"]], run_id=tk, won=bool(s["won"]),
                                  R=float(s["R"]), w=float(s.get("dedup_weight", 1.0)), sig=s["sig"]["exact"],
                                  div=any(0 <= o - x <= 3 for x in dv)))
                for p in want_pairs.get((tk, s["step"]), []):
                    if p["pos"]["action"] in ck and p["neg"]["action"] in ck:
                        pairs.append(dict(base, type="pair", pos=ck.index(p["pos"]["action"]), neg=ck.index(p["neg"]["action"]),
                                          w=1.0, win_vs_loss=bool(p.get("win_vs_loss"))))
                    else:
                        st["pair_key_missing"] += 1
        if (n_t + 1) % 200 == 0:
            log(f"  已读 {n_t + 1}/{len(keys)} 条轨迹，决策步 {len(steps)}，成对 {len(pairs)}")
    st.update(steps=len(steps), pairs=len(pairs), trajs=len(keys))
    return steps, pairs, dict(st)
