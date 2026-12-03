"""PPO 试点的采样端：多进程、每进程一个长驻外壳，整局由 Neural 策略管六类局外界面（其余界面走启发式底座），
战斗 solve_combat preset auto。推理走纯 NumPy（policy_np），不 import torch。

训练局（tau=1）每局写一个 gzip JSON 到 scratch：{seed, won, floor, act, max_floor, max_act, wall_s, …,
steps: [{obs, fields, tel, chosen, logp, keys, prog: [最高层, 最高幕]}]}；评测局（tau=0）不写步。
外壳不写整局日志（reset 不带 log_dir），整局原始数据只在内存里，写出的是压缩后的策略步。
"""
from __future__ import annotations

import gzip
import json
import os
import time

from ..data.policy_dataset import decision_view
from ..host_client.client import ShellDied, ShellError
from ..host_client.runner import _close_quietly, _new_shell, load_catalog
from ..policies.neural import NeuralPolicy

_SCORERS = {}


def _scorer(prefix, catalog):
    s = _SCORERS.get(prefix)
    if s is None:
        from ..models.policy_np import load_policy
        _SCORERS.clear()
        s = _SCORERS[prefix] = load_policy(prefix, catalog=catalog)
    return s


def play_game(sh, seed, prefix, tau, catalog, mode="Dread", asc=10, record=True, character="DEFECT", max_steps=4000, sample=0,
              presets=None):
    """presets：{房型: 求解预设}（只给训练局用，如 {"Elite": "fast-w48-n20k"}）；缺省全部 auto。sample：采样编号（同种子多遍）。"""
    name = f"Neural:{prefix}@tau={tau:g}" + (f"#s={sample}" if sample else "")
    pol = NeuralPolicy(name, catalog, seed=seed, scorer=_scorer(prefix, catalog))
    t0 = time.time()
    resp = sh.call("reset", character=character, seed=seed, ascension=asc, game_mode=mode, include_save=False,
                   run_id=f"{character}-{seed}-{mode}-A{asc}-ppo")
    steps, rec = 0, []
    combats = mismatch = solver_err = divergent = 0
    labels, err = [], None
    max_floor, max_act = 0, 1
    while steps < max_steps:
        screen = resp["screen"]
        if screen in ("game_over", "aborted") or resp.get("aborted"):
            break
        run = (resp.get("observation") or {}).get("run") or {}
        max_floor = max(max_floor, int(run.get("floor") or 0))
        max_act = max(max_act, int(run.get("act") or 1))
        try:
            if screen == "combat":
                preset = (presets or {}).get(run.get("roomType"), "auto")
                r = sh.call("solve_combat", preset=preset, extra={"policy": "ppo"})
                log = r["combat_log"]
                combats += 1
                pol.observe_combat(log)
                if log.get("mismatch"):
                    mismatch += 1
                    labels += [f"{log.get('encounter')}:{m}" for m in log["mismatch"]]
                if log.get("divergence"):
                    divergent += 1
                if log.get("solver_errors"):
                    solver_err += 1
                    labels.append(f"{log.get('encounter')}:solver_error")
            else:
                if not resp.get("legal_actions"):
                    err = f"no_legal_actions:{screen}"
                    break
                obs = resp["observation"]
                tel = pol.telemetry(obs)
                key = pol.act(resp)
                ex = pol.step_extra().get("pol") or {}
                if record and ex.get("policy_step"):
                    dv, _ = decision_view(screen, obs.get("screen") or {}, resp["legal_actions"])
                    rec.append({"obs": obs, "fields": dv[1], "tel": tel, "chosen": ex["chosen"], "logp": ex["logp"],
                                "keys": ex["keys"], "prog": [max_floor, max_act], "screen": screen})
                r = sh.call("step", action=key, extra={"policy": "ppo", **({"pol": {k: ex[k] for k in ("chosen", "logp")}} if ex.get("policy_step") else {})})
        except ShellError as e:
            err = f"{e.code}: {e.message}"
            break
        resp = r
        steps += 1
    o = resp.get("observation") or {}
    run = o.get("run") or {}
    end = o.get("end") or {}
    max_floor = max(max_floor, int(run.get("floor") or 0))
    max_act = max(max_act, int(run.get("act") or 1))
    won = bool(end.get("victory"))
    out = {"seed": seed, "sample": sample, "tau": tau, "won": won, "floor": run.get("floor"), "act": run.get("act"), "max_floor": max_floor,
           "max_act": max_act, "death": end.get("deathEncounter") or end.get("deathEvent"), "steps": steps, "combats": combats,
           "policy_steps": len(rec) if record else sum(v for k, v in pol.stats.items() if k.startswith("policy_step:")),
           "mismatch_combats": mismatch, "solver_error_combats": solver_err, "divergent_combats": divergent, "labels": labels[:20],
           "error": err, "aborted": resp.get("aborted") or end.get("abortReason"), "wall_s": round(time.time() - t0, 2)}
    return out, rec


def worker(args):
    """args = (序号, [(种子, tau, 是否记录[, 采样编号])], 导出前缀, scratch 目录, catalog 路径, 模式, 每个外壳跑几局换新, 训练局求解预设)。"""
    idx, jobs, prefix, scratch, cat_path, mode, recycle = args[:7]
    train_presets = args[7] if len(args) > 7 else None
    os.makedirs(os.path.join(scratch, "games"), exist_ok=True)
    res = []
    sh, n_sh, catalog = None, 0, None
    try:
        for job in jobs:
            seed, tau, record = job[:3]
            sample = job[3] if len(job) > 3 else 0
            try:
                if sh is None:
                    sh = _new_shell(scratch, idx)
                    n_sh = 0
                if catalog is None:
                    catalog = load_catalog(sh, scratch, cat_path)
                g, rec = play_game(sh, seed, prefix, tau, catalog, mode=mode, record=record, sample=sample,
                                   presets=train_presets if record else None)
            except ShellDied as e:
                g, rec = {"seed": seed, "sample": sample, "tau": tau, "crash": repr(e)[:300]}, []
            except Exception as e:
                g, rec = {"seed": seed, "sample": sample, "tau": tau, "crash": repr(e)[:300]}, []
            if record and rec:
                p = os.path.join(scratch, "games", f"{seed}-s{sample}.json.gz")
                with gzip.open(p + ".tmp", "wt", encoding="utf-8") as f:
                    json.dump({**g, "steps_rec": rec}, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(p + ".tmp", p)
            res.append(g)
            with open(os.path.join(scratch, f"games-{idx}.jsonl"), "a") as f:
                f.write(json.dumps(g, ensure_ascii=False) + "\n")
            n_sh += 1
            if g.get("crash") or g.get("error") or g.get("aborted") or (recycle and n_sh >= recycle) or not sh.alive():
                _close_quietly(sh)
                sh = None
    finally:
        _close_quietly(sh)
    return res


def run_round(jobs, prefix, scratch, procs, cat_path, mode="Dread", recycle=25, train_presets=None):
    """一轮采样（训练局与评测局混在一个批里，经存档保护）。jobs = [(种子, tau, 是否记录[, 采样编号])]。返回 (每局摘要, guard 结果)。
    注意：用 spawn 起子进程，调用方脚本必须有 if __name__ == "__main__" 保护。"""
    import multiprocessing as mp

    from ..host_client import guard

    os.makedirs(scratch, exist_ok=True)
    # 长局与短局交错分配：按序号轮流发给各进程
    chunks = [(i, jobs[i::procs], prefix, scratch, cat_path, mode, recycle, train_presets) for i in range(procs)]
    with guard.Guard(f"ppo-round {scratch}") as g:
        if procs == 1:
            allr = worker(chunks[0])
        else:
            with mp.get_context("spawn").Pool(procs) as pool:
                allr = [r for rs in pool.map(worker, chunks) for r in rs]
    return allr, {"guard_ok": g.ok, "guard": g.report}
