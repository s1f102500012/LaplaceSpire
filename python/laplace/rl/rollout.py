"""PPO 试点的采样端：多进程、每进程一个长驻外壳，整局由 Neural 策略管六类局外界面（其余界面走启发式底座），
战斗 solve_combat preset auto。推理走纯 NumPy（policy_np），不 import torch。

训练局（tau=1）每局写一个 gzip JSON 到 scratch：{seed, won, floor, act, max_floor, max_act, wall_s, …,
steps: [{obs, fields, tel, chosen, logp, keys, prog: [最高层, 最高幕][, peek]}]}；评测局（tau=0）不写步。
peek=True（策略输入 v4，缺省关）：选路 / 事件 / 休息处 / 房间里的选牌步在策略打分之前调一次外壳预看（models/peek_features.fetch_peek），
压缩结果放进 resp["peek"]（NeuralPolicy 交给打分函数）并存进步记录的 peek 键；旧记录没有这个键 = 没有预看。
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
PEEK_SCREENS = ("map", "event", "rest_site", "card_select")   # peek=True 时在这些界面的策略步取外壳预看（选牌只在房间里、不在战斗里）


def _scorer(prefix, catalog):
    s = _SCORERS.get(prefix)
    if s is None:
        from ..models.policy_np import load_policy
        _SCORERS.clear()
        s = _SCORERS[prefix] = load_policy(prefix, catalog=catalog)
    return s


def play_game(sh, seed, prefix, tau, catalog, mode="Dread", asc=10, record=True, character="DEFECT", max_steps=4000, sample=0,
              presets=None, peek=False, combat_budget_ms=None, potion_record=False):
    """presets：{房型: 求解预设}（只给训练局用，如 {"Elite": "fast-w48-n20k"}）；缺省全部 auto。sample：采样编号（同种子多遍）。
    peek：选路 / 事件的策略步先取外壳预看（见文件头）；摘要里记 peek_n / peek_ms / peek_err。
    combat_budget_ms：单场战斗墙钟兜底（外壳 solve_combat 的 combat_budget_ms，超了之后新开的重解 / 接续段改用便宜预设，
    战斗日志记 over_budget；本局摘要 over_budget_combats 计场数）。None / 0 = 不设（旧行为）。
    potion_record：模型不做药水取舍时也记下每个药水决策点（obs / 候选 / 规则的选择，见 NeuralPolicy.potion_log），
    放进摘要的 potion_rec（热启动采样用，rl/potion_bc.py；调用方自己取走）。"""
    name = f"Neural:{prefix}@tau={tau:g}" + (f"#s={sample}" if sample else "")
    pol = NeuralPolicy(name, catalog, seed=seed, scorer=_scorer(prefix, catalog))
    if potion_record:
        pol.potion_record = True
    t0 = time.time()
    resp = sh.call("reset", character=character, seed=seed, ascension=asc, game_mode=mode, include_save=False,
                   run_id=f"{character}-{seed}-{mode}-A{asc}-ppo")
    steps, rec = 0, []
    combats = mismatch = solver_err = divergent = over_budget = 0
    solve_kw = {"combat_budget_ms": int(combat_budget_ms)} if combat_budget_ms else {}
    labels, err = [], None
    max_floor, max_act = 0, 1
    pk_stats = {}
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
                r = sh.call("solve_combat", preset=preset, extra={"policy": "ppo"}, **solve_kw)
                log = r["combat_log"]
                combats += 1
                if log.get("over_budget"):
                    over_budget += 1
                    labels.append(f"{log.get('encounter')}:over_budget")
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
                pk = None
                if peek and screen in PEEK_SCREENS and decision_view(screen, obs.get("screen") or {}, resp["legal_actions"])[0]:
                    from ..models.peek_features import fetch_peek
                    pk = fetch_peek(sh, resp, pk_stats)
                    resp["peek"] = pk
                key = pol.act(resp)
                ex = pol.step_extra().get("pol") or {}
                if record and ex.get("policy_step"):
                    # 药水取舍步（奖励界面）的候选只有策略自己算得出（要底座的状态），直接用它记下的 fields
                    fields = ex["fields"] if "fields" in ex else decision_view(screen, obs.get("screen") or {}, resp["legal_actions"])[0][1]
                    rec.append({"obs": obs, "fields": fields, "tel": tel, "chosen": ex["chosen"], "logp": ex["logp"],
                                "keys": ex["keys"], "prog": [max_floor, max_act], "screen": screen})
                    if pk is not None:
                        rec[-1]["peek"] = pk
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
           "mismatch_combats": mismatch, "solver_error_combats": solver_err, "divergent_combats": divergent,
           "over_budget_combats": over_budget, "labels": labels[:20],
           "error": err, "aborted": resp.get("aborted") or end.get("abortReason"), "wall_s": round(time.time() - t0, 2)}
    if peek:
        out.update(peek_n=pk_stats.get("n", 0), peek_ms=round(pk_stats.get("ms", 0.0), 1), peek_err=pk_stats.get("err", 0),
                   peek_err_codes=pk_stats.get("err_codes") or {})
    if getattr(pol, "potion_on", False):
        # 药水取舍：策略步数、换 / 不换次数（只有做这类决策的模型才记，旧检查点的摘要与以前逐字相同）
        out.update(potion_steps=pol.stats.get("policy_step:rewards", 0), potion_swaps=pol.stats.get("potion_swap", 0),
                   potion_take_missing=pol.stats.get("potion_take_missing", 0))
    if potion_record:
        out["potion_rec"] = pol.potion_log
        out["potion_rule_swaps"] = pol.base.stats.get("potion_swap", 0)
    return out, rec


def _guard_opts(o):
    """健壮性选项：combat_budget_ms（单场战斗墙钟兜底，见 play_game）、call_timeout_s（单次外壳请求墙钟上限，超时杀外壳记崩溃）。"""
    o = o or {}
    return o.get("combat_budget_ms"), o.get("call_timeout_s")


def _worker_opts(o):
    """worker 第 9 项 → (peek, combat_budget_ms, call_timeout_s)。第 9 项是选项字典 {peek, combat_budget_ms, call_timeout_s}
    （缺项按关 / 不设）；兼容旧调用：直接给 bool 当 peek。"""
    if isinstance(o, bool):
        return o, None, None
    o = o or {}
    budget_ms, call_timeout_s = _guard_opts(o)
    return bool(o.get("peek")), budget_ms, call_timeout_s


def worker(args):
    """args = (序号, [(种子, tau, 是否记录[, 采样编号])], 导出前缀, scratch 目录, catalog 路径, 模式, 每个外壳跑几局换新, 训练局求解预设
    [, 选项字典 {peek, combat_budget_ms, call_timeout_s}（见 _worker_opts）])。"""
    idx, jobs, prefix, scratch, cat_path, mode, recycle = args[:7]
    train_presets = args[7] if len(args) > 7 else None
    peek, budget_ms, call_timeout_s = _worker_opts(args[8] if len(args) > 8 else None)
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
                    sh.call_timeout_s = call_timeout_s
                    n_sh = 0
                if catalog is None:
                    catalog = load_catalog(sh, scratch, cat_path)
                g, rec = play_game(sh, seed, prefix, tau, catalog, mode=mode, record=record, sample=sample,
                                   presets=train_presets if record else None, peek=peek, combat_budget_ms=budget_ms)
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


def run_round(jobs, prefix, scratch, procs, cat_path, mode="Dread", recycle=25, train_presets=None, dispatch="static", peek=False,
              guard_opts=None, on_done=None):
    """一轮采样（训练局与评测局混在一个批里，经存档保护）。jobs = [(种子, tau, 是否记录[, 采样编号])]。返回 (每局摘要, guard 结果)。
    dispatch：static = 原来的静态分片（jobs[i::procs] 固定发给第 i 个进程）；dynamic = 共享队列、谁空闲谁领（见 dispatch_dynamic），
    返回顺序与 static 相同（static_order）。
    peek：策略步取外壳预看（见文件头）；guard_opts：{combat_budget_ms, call_timeout_s}（见 _guard_opts），缺省不设。
    on_done(j, 摘要)：每局结束在主进程里回调一次（j = jobs 里的下标；轮内断点续跑用它分块落盘，见 rl/spot.py）。
    dynamic 一局打完就回调；static 要等整批结束才逐局回调（中途被杀时没有可续的进度）。缺省 None = 不回调。
    注意：用 spawn 起子进程，调用方脚本必须有 if __name__ == "__main__" 保护。"""
    import multiprocessing as mp

    from ..host_client import guard

    os.makedirs(scratch, exist_ok=True)
    if dispatch == "dynamic":
        common = {"prefix": prefix, "scratch": scratch, "cat_path": cat_path, "mode": mode, "recycle": recycle,
                  "train_presets": train_presets, "peek": bool(peek), "guard_opts": guard_opts}
        with guard.Guard(f"ppo-round {scratch}") as g:
            allr = dispatch_dynamic(jobs, procs, common, ShellExec, on_done=on_done)
        return allr, {"guard_ok": g.ok, "guard": g.report}
    if dispatch != "static":
        raise ValueError(f"dispatch 只能是 static / dynamic（{dispatch}）")
    # 长局与短局交错分配：按序号轮流发给各进程
    opts = {**(guard_opts or {}), "peek": bool(peek)}         # 第 9 项是选项字典（按键取，不靠位置），见 _worker_opts
    chunks = [(i, jobs[i::procs], prefix, scratch, cat_path, mode, recycle, train_presets, opts) for i in range(procs)]
    with guard.Guard(f"ppo-round {scratch}") as g:
        if procs == 1:
            allr = worker(chunks[0])
        else:
            with mp.get_context("spawn").Pool(procs) as pool:
                allr = [r for rs in pool.map(worker, chunks) for r in rs]
    if on_done is not None:
        for j, r in zip(static_order(len(jobs), procs), allr):
            on_done(j, r)
    return allr, {"guard_ok": g.ok, "guard": g.report}


# ---------------------------------------------------------------- 动态领任务（--dispatch dynamic）
#
# 每个进程照旧自己持有一个外壳、按 recycle 局数换新，出错 / 中止 / 崩溃的处理与 worker() 逐字同义（ShellExec.run）；
# 区别只在派发：所有任务进一个共享队列，进程空闲了就领下一局，不再等最慢的那个静态分片。
# 每局的随机数只取决于任务本身：NeuralPolicy 用无状态 u01(种子, 观测步号, "neural:<采样编号>")（policies/neural.py），
# 外壳每局 reset，与哪个进程、第几个领到无关。

def static_order(n, procs):
    """static 路径返回结果的顺序：进程 0 的 jobs[0::procs]、进程 1 的 jobs[1::procs]……依次拼接（pool.map 按分片顺序）。"""
    return [j for i in range(procs) for j in range(i, n, procs)]


def queue_order(jobs):
    """入队顺序：评测局（tau=0，平均更长、且不写步）先发，训练局在后；同类保持原序。长任务先发，队尾剩的是短任务，收尾更齐。"""
    return sorted(range(len(jobs)), key=lambda j: (0 if float(jobs[j][1]) == 0.0 else 1, j))


class ShellExec:
    """一个采样进程的执行体：持有外壳与目录，run(job) 打一局并返回摘要。逻辑与 worker() 的循环体相同。"""

    def __init__(self, idx, c):
        self.idx, self.c = idx, c
        self.sh, self.n_sh, self.catalog = None, 0, None
        os.makedirs(os.path.join(c["scratch"], "games"), exist_ok=True)

    def run(self, job):
        c, idx = self.c, self.idx
        scratch = c["scratch"]
        seed, tau, record = job[:3]
        sample = job[3] if len(job) > 3 else 0
        try:
            budget_ms, call_timeout_s = _guard_opts(c.get("guard_opts"))
            if self.sh is None:
                self.sh = _new_shell(scratch, idx)
                self.sh.call_timeout_s = call_timeout_s
                self.n_sh = 0
            if self.catalog is None:
                self.catalog = load_catalog(self.sh, scratch, c["cat_path"])
            g, rec = play_game(self.sh, seed, c["prefix"], tau, self.catalog, mode=c["mode"], record=record, sample=sample,
                               presets=c["train_presets"] if record else None, peek=bool(c.get("peek")),
                               combat_budget_ms=budget_ms)
        except ShellDied as e:
            g, rec = {"seed": seed, "sample": sample, "tau": tau, "crash": repr(e)[:300]}, []
        except Exception as e:
            g, rec = {"seed": seed, "sample": sample, "tau": tau, "crash": repr(e)[:300]}, []
        if record and rec:
            p = os.path.join(scratch, "games", f"{seed}-s{sample}.json.gz")
            with gzip.open(p + ".tmp", "wt", encoding="utf-8") as f:
                json.dump({**g, "steps_rec": rec}, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(p + ".tmp", p)
        with open(os.path.join(scratch, f"games-{idx}.jsonl"), "a") as f:
            f.write(json.dumps(g, ensure_ascii=False) + "\n")
        self.n_sh += 1
        recycle = c["recycle"]
        if g.get("crash") or g.get("error") or g.get("aborted") or (recycle and self.n_sh >= recycle) or not self.sh.alive():
            _close_quietly(self.sh)
            self.sh = None
        return g

    def close(self):
        _close_quietly(self.sh)
        self.sh = None


def _dyn_worker(idx, tq, rq, common, exec_cls):
    """子进程：反复从 tq 领 (任务序号, 任务)，先报 start 再报 done；领到 None 退出。"""
    ex = exec_cls(idx, common)
    try:
        while True:
            item = tq.get()
            if item is None:
                break
            j, job = item
            rq.put(("start", idx, j, None))
            rq.put(("done", idx, j, ex.run(job)))
    finally:
        ex.close()


def _lost(job, why):
    seed, tau = job[0], job[1]
    return {"seed": seed, "sample": job[3] if len(job) > 3 else 0, "tau": tau, "crash": why}


def dispatch_dynamic(jobs, procs, common, exec_cls, poll_s=5.0, on_done=None):
    """共享队列派发。返回与 static 相同顺序（static_order）的结果列表，每个任务恰好一条。
    on_done(j, 摘要)：每个任务第一次有结果时在主进程里回调（含进程整个死掉记的 crash），见 run_round。
    子进程整个死掉（不是局内异常，那由 exec_cls.run 自己兜住）：它手上那一局记 crash（worker_died），剩下的任务由别的进程领走；
    所有进程都死了还有没领的任务，这些也记 crash。exec_cls 必须能被 spawn 子进程按模块路径导入。"""
    import multiprocessing as mp

    n = len(jobs)
    if n == 0:
        return []
    procs = max(1, min(procs, n))
    ctx = mp.get_context("spawn")
    # 结果通道用 SimpleQueue：put 直接写进管道（没有后台送信线程），子进程随后整个死掉也不会丢掉已经报出的 done / start
    tq, rq = ctx.Queue(), ctx.SimpleQueue()
    for j in queue_order(jobs):
        tq.put((j, jobs[j]))
    for _ in range(procs):
        tq.put(None)
    ps = [ctx.Process(target=_dyn_worker, args=(i, tq, rq, common, exec_cls), daemon=True) for i in range(procs)]
    for p in ps:
        p.start()
    res, inflight = {}, {}

    def put(j, g):
        if j not in res:
            res[j] = g
            if on_done is not None:
                on_done(j, g)

    def take(msg):
        kind, i, j, g = msg
        if kind == "start":
            inflight[i] = j
        else:
            if inflight.get(i) == j:
                del inflight[i]
            put(j, g)

    handled = set()
    try:
        last_check = time.time()
        while len(res) < n:
            if not rq.empty():
                take(rq.get())
                continue
            time.sleep(0.02)
            if time.time() - last_check < poll_s:
                continue
            last_check = time.time()
            dead = [i for i, p in enumerate(ps) if not p.is_alive()]
            if not dead:
                continue
            while not rq.empty():             # 先把死进程临终前已经发出的消息收完
                take(rq.get())
            for i in dead:
                if i in handled:
                    continue
                handled.add(i)
                if i in inflight:
                    j = inflight.pop(i)
                    put(j, _lost(jobs[j], f"worker_died: 进程 {i} 退出码 {ps[i].exitcode}"))
            if len(dead) == len(ps) and len(res) < n:
                for j in range(n):
                    put(j, _lost(jobs[j], "worker_died: 所有采样进程都已退出，任务没被领走"))
    finally:
        for p in ps:
            p.join(timeout=30)
            if p.is_alive():
                p.terminate()
    return [res[j] for j in static_order(n, procs)]
