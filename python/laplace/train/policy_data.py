"""把数据抽取（`data/policy_dataset.py` 的产物目录）接成策略头的训练样本。不另写抽取。

产物目录里：samples.jsonl.gz（决策步，带规范化合法动作 `legal`、`chosen`、`R`、`won`、`dedup_weight`、`line`）、
trajectories.jsonl（每条轨迹的 `root` 下标 + 宏观日志相对路径 `macro`）、divergences.jsonl.gz、pairs.jsonl.gz、stats.json（`roots`）。
状态编码器要完整观测：按「roots[root] / macro + line」回查宏观日志的那一行（只解析需要的行），再用抽取模块的 `canon_legal`
（`decision_view`，与采样端同一份）规范化——保证候选顺序与抽取产物的 `legal` 逐个相同（对不上的步计数并跳过）；动作特征只用
规范化字段（`policy_features.fields_to_action`）。战斗遥测：从同局战斗日志按 `search/oracle_tel.py` 算「当前步之前」的 8 维。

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
from ..data.policy_dataset import decision_view


def _jsonl(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def combat_log_for(macro_path: str) -> str:
    """宏观日志 → 同局战斗日志：束搜索 best_trajectory.macro.jsonl → best_trajectory.combat.jsonl；其余 X.macro.jsonl → X.combat.jsonl。"""
    return macro_path[: -len(".macro.jsonl")] + ".combat.jsonl"


BAD_LEAVE_GOLD = 200


def load_policy_dir(d: str, encode_fn, include_greedy=False, pairs_mode="win_vs_loss", max_runs=None, roots=None, log=print,
                    scat=None, traj_filter=None):
    """encode_fn(obs, fields, x_tel) → (state, actions)；fields 是 decision_view 给的规范化动作字段，x_tel 是当前步之前的遥测。返回 (steps, pairs, stats)。
    roots：覆盖 stats.json 里的 roots（产物换机器后用）。traj_filter(轨迹条目) → bool：只读通过的轨迹（评测只读验证折时用）。"""
    stats = json.load(open(os.path.join(d, "stats.json")))
    roots = roots or stats.get("roots") or {}
    trajs = {t["traj"]: t for t in _jsonl(os.path.join(d, "trajectories.jsonl"))}
    for t in trajs.values():
        holdout.check_one(t["seed"], f"策略数据 {d}")
    by_traj = defaultdict(list)
    for s in _jsonl(os.path.join(d, "samples.jsonl.gz")):
        t = trajs.get(s["traj"])
        if t is None or (t["source_kind"] != "beam" and not include_greedy) or (traj_filter is not None and not traj_filter(t)):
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
        from ..data.macro_dataset import read_combats, telemetry

        combats = read_combats(combat_log_for(path))
        if combats is None:
            st["missing_combat_log"] += 1
        ords = {s["step"]: i for i, s in enumerate(smp)}
        dv = {ords[x] for x in div_steps.get(tk, ()) if x in ords}
        with open(path) as f:
            for ln, raw in enumerate(f):
                s = lines.get(ln)
                if s is None:
                    continue
                r = json.loads(raw)
                obs, legal = r["observation"], r.get("legal_actions") or []
                view, _ = decision_view(r.get("screen") or obs.get("screenKind"), obs.get("screen") or {}, legal)
                if view is None or view[0] != s["legal"]:
                    st["legal_mismatch"] += 1
                    continue
                ck, fields, _ = view
                act = int(((obs.get("run") or {}).get("act")) or 1)
                tel = telemetry(combats, r.get("step"), act)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    state, acts = encode_fn(obs, fields, tel)
                o = ords[s["step"]]
                shop = {}
                if s["screen_class"] == "shop" and scat is not None:
                    from ..models.policy_features import shop_opportunity

                    op = shop_opportunity(obs, scat)
                    li = next((i for i, k in enumerate(ck) if k == "shop:leave"), None)
                    shop = {"leave_idx": li, "afford_relic": op["relics"] > 0, "afford_none": not op["any"],
                            # 老师的坏样本：手里 ≥ 200 金币、货架上还有买得起的遗物却离店
                            "bad_leave": li is not None and s["chosen"] == li and op["gold"] >= BAD_LEAVE_GOLD and op["relics"] > 0}
                    st["shop_leave_steps"] += int(li is not None and s["chosen"] == li)
                    st["bad_leave_steps"] += int(shop["bad_leave"])
                base = {"state": state, "actions": acts, "keys": ck, "screen": s["screen_class"], "act": s.get("act"),
                        "floor": s.get("floor"), "seed": s["seed"], "seed_key": f"Standard:{s['seed']}", "source": "beam" if
                        t["source_kind"] == "beam" else s["source"], "use": 1.0}
                steps.append(dict(base, type="step", chosen=s["chosen"], chosen_key=ck[s["chosen"]], run_id=tk, won=bool(s["won"]),
                                  R=float(s["R"]), w=float(s.get("dedup_weight", 1.0)), sig=s["sig"]["exact"],
                                  div=any(0 <= o - x <= 3 for x in dv), **shop))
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
