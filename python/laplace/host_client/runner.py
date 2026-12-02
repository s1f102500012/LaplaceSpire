"""用局外策略经协议跑一整局；多进程并发跑多局。

python3 -m laplace.host_client.runner --out DIR --runs IRONCLAD:S1,SILENT:S2[:策略] [--policy simple] [--procs 2] [--ascension 10] [--mode Standard] [--victory-pool]
一批运行的前后做存档目录比对（guard），每个子进程一个长驻外壳、顺序跑分到的局（外壳支持同一进程先后 reset 多局）。
策略按名字选（simple、policies/heuristic.py 的四种，或「底层策略@扰动概率」如 GreedyElite@0.15）；策略名写进每步的 extra.policy（外壳收进尾记的策略标签）。
启发式策略要静态目录：每个子进程启动时用 catalog 命令导出一次（--catalog 给了现成文件就直接读）。
"""
import argparse
import json
import multiprocessing as mp
import os
import time

from .client import Shell, ShellDied, ShellError
from . import guard
from ..policies.heuristic import HeuristicPolicy, make_policy


def run_one(sh, ch, seed, asc, mode, log_dir, max_steps=4000, solve_kw=None, policy="simple", catalog=None, empirical=None):
    pol = make_policy(policy, catalog, seed=seed, empirical=empirical)
    pname = pol.name
    tag = getattr(pol, "run_tag", pname)          # 策略采样：run_id 用不含特殊字符的短标签（带采样编号）
    step_extra = getattr(pol, "step_extra", None)
    peek_ms = [0.0]

    def peek(queries):
        r = sh.call("peek", queries=queries)
        peek_ms[0] += r.get("ms", 0)
        return r

    t0 = time.time()
    resp = sh.call("reset", character=ch, seed=seed, ascension=asc, game_mode=mode, log_dir=log_dir, include_save=False,
                   run_id=f"{ch}-{seed}-{mode}-A{asc}-{tag}")
    steps = combats = mismatch = divergent = solver_err = 0
    solve_ms = replay_ms = 0.0
    macro_ms = 0.0
    err = None
    labels = []
    while steps < max_steps:
        screen = resp["screen"]
        if screen in ("game_over", "aborted") or resp.get("aborted"):
            break
        try:
            if screen == "combat":
                r = sh.call("solve_combat", preset="auto", extra={"policy": pname}, **(solve_kw or {}))
                log = r["combat_log"]
                combats += 1
                if hasattr(pol, "observe_combat"):
                    pol.observe_combat(log)    # 神经策略在线累计战斗遥测
                t = log.get("t", {})
                solve_ms += t.get("solve", 0)
                replay_ms += t.get("replay", 0)
                if log.get("mismatch"):
                    mismatch += 1
                    labels += log["mismatch"]
                if log.get("divergence"):
                    divergent += 1
                if log.get("solver_errors"):
                    solver_err += 1
            else:
                if not resp.get("legal_actions"):
                    # 外壳给了非战斗界面却没有合法动作（卡住）：记为中止，不让策略抛异常拖垮整个子进程
                    err = f"no_legal_actions: 界面 {screen}、局外步 {resp.get('observation', {}).get('step')}"
                    break
                try:
                    key = pol.act(resp, peek=peek) if isinstance(pol, HeuristicPolicy) or step_extra else pol.act(resp)
                except (ShellError, ShellDied):
                    raise  # peek 里外壳报错 / 外壳死掉不算策略异常
                except Exception as e:
                    err = f"policy_error: {e!r}"
                    break
                extra = {"policy": pname}
                if step_extra:
                    extra.update(step_extra())    # 策略采样的逐步记录（extra.pol，见 policies/neural.py）
                r = sh.call("step", action=key, extra=extra)
                macro_ms += r.get("ms", 0)
        except ShellError as e:
            err = f"{e.code}: {e.message}"
            break
        resp = r
        steps += 1
    end = resp.get("observation", {}).get("end") or {}
    deck = resp.get("observation", {}).get("player", {}).get("deck") or []
    return {
        "policy": pname, "policy_stats": dict(getattr(pol, "stats", {}) or {}), "peek_ms": round(peek_ms[0], 1),
        "deck_size": len(deck), "deck": [c.get("id") for c in deck],
        "death_room_type": end.get("deathRoomType"), "abort_category": end.get("abortCategory"),
        "character": ch, "seed": seed, "mode": mode, "ascension": asc, "steps": steps, "combats": combats,
        "won": bool(end.get("victory")), "screen": resp.get("screen"), "aborted": resp.get("aborted") or end.get("abortReason"),
        "error": err, "act": resp.get("observation", {}).get("run", {}).get("act"),
        "floor": resp.get("observation", {}).get("run", {}).get("floor"),
        "death": end.get("deathEncounter") or end.get("deathEvent"),
        "mismatch_combats": mismatch, "mismatch_labels": labels, "divergent_combats": divergent,
        "solver_error_combats": solver_err,
        "wall_s": round(time.time() - t0, 3), "solve_ms": round(solve_ms, 1), "replay_ms": round(replay_ms, 1),
        "macro_ms": round(macro_ms, 1),
    }


def run_samples(sh, ch, seed, asc, mode, log_dir, policy="simple", **kw):
    """一颗种子按策略名跑一条或多条：Neural:…#g=G 展开成采样编号 0..G-1 依次跑（同一外壳），合成一条结果记录：
    顶层字段取各条的汇总（有一条出错就记错误），每条的明细在 samples 里。其余策略名照旧跑一条。"""
    from ..policies.neural import is_neural, sample_names
    names = sample_names(policy) if is_neural(policy) else [policy]
    if len(names) == 1:
        r = run_one(sh, ch, seed, asc, mode, log_dir, policy=names[0], **kw)
        if names[0] != policy:
            r["policy"] = policy
        return r
    subs = [run_one(sh, ch, seed, asc, mode, log_dir, policy=n, **kw) for n in names]
    r = dict(subs[0])
    r.update(policy=policy, samples=subs, won=any(x["won"] for x in subs), wins=sum(x["won"] for x in subs),
             wall_s=round(sum(x["wall_s"] for x in subs), 3), combats=sum(x["combats"] for x in subs),
             mismatch_combats=sum(x["mismatch_combats"] for x in subs),
             error=next((x["error"] for x in subs if x.get("error")), None),
             aborted=next((x["aborted"] for x in subs if x.get("aborted")), None))
    return r


def load_catalog(sh, out, path=None):
    if not path:
        path = os.path.join(out, "catalog.json")
        if not os.path.exists(path):
            sh.call("catalog", out=path + f".{os.getpid()}.tmp")
            os.replace(path + f".{os.getpid()}.tmp", path)
    with open(path) as f:
        return json.load(f)


def _new_shell(out, idx):
    return Shell(os.path.join(out, f"shell-{idx}.stderr.log"), logs_dir=os.path.join(out, "gamelogs"))


def _close_quietly(sh):
    if sh is None:
        return None
    try:
        return sh.close()
    except Exception:
        return None


def worker(args):
    """顺序跑分到的局。外壳进程中途没了（ShellDied：EOF / 管道断开 / 进程退出）时，这一局记为 crash
    （带 shell_exit_code 与 shell_stderr_tail），换一个新外壳接着跑剩下的局；不再丢局、不再让进程池在结束时抛错。
    recycle_every > 0 时，每用同一个外壳跑完这么多局就关掉换新（长驻外壳的实际内存占用随时间涨，见 docs/host/cloud-collect.md 第 9 节）。"""
    idx, runs, out, asc, mode, cat_path, emp_path, solve_kw = args[:8]
    recycle_every = args[8] if len(args) > 8 else 0
    res = []

    def record(r):
        res.append(r)
        with open(os.path.join(out, f"runs-{idx}.jsonl"), "a") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(json.dumps(r, ensure_ascii=False), flush=True)

    sh = None
    sh_runs = 0  # 当前外壳已跑的局数
    catalog = None
    need_catalog = any(p != "simple" for _, _, p in runs)
    empirical = json.load(open(emp_path))["scores"] if emp_path else None
    try:
        for n, (ch, seed, pol) in enumerate(runs):
            try:
                if sh is None:
                    sh = _new_shell(out, idx)
                    sh_runs = 0
                if need_catalog and catalog is None:
                    catalog = load_catalog(sh, out, cat_path)
            except Exception as e:
                # 起不来新外壳（如游戏本体开着、外壳启动即退出）：剩下的局都记为 crash，不再硬试
                for ch2, seed2, pol2 in runs[n:]:
                    record({"character": ch2, "seed": seed2, "mode": mode, "policy": pol2,
                            "crash": f"shell_start_failed: {e!r}", "rss_mb": None})
                break
            try:
                r = run_samples(sh, ch, seed, asc, mode, os.path.join(out, "logs"), solve_kw=solve_kw,
                                policy=pol, catalog=catalog, empirical=empirical)
            except ShellDied as e:
                r = {"character": ch, "seed": seed, "mode": mode, "policy": pol, "crash": repr(e),
                     "shell_exit_code": e.rc, "shell_stderr_tail": e.stderr_tail}
            except Exception as e:
                r = {"character": ch, "seed": seed, "mode": mode, "policy": pol, "crash": repr(e)}
            st = {}
            if sh.alive():
                try:
                    st = sh.call("stats", check=False)
                except Exception:
                    st = {}
            r["rss_mb"] = st.get("rssMB")
            sh_runs += 1
            if recycle_every and sh_runs >= recycle_every:
                r["shell_recycled"] = True
            record(r)
            if r.get("crash") or r.get("error") or r.get("aborted") or not sh.alive() or r.get("shell_recycled"):
                # 非正常结束的局之后换一个新的外壳进程：试跑里见过一局卡住之后，同一进程里后面每一局都不再打战斗
                # （状态跨 reset 泄漏，见 docs/plan/step2-m0-heuristics.md 第 7 节），新进程不受影响。
                # crash（外壳死掉或客户端异常）同样换新外壳继续，见 docs/host/shell-silent-exit.md
                # shell_recycled：按 --recycle-shells-every 定期换新
                _close_quietly(sh)
                sh = None
    finally:
        _close_quietly(sh)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", required=True, help="角色:种子[:策略],...")
    ap.add_argument("--procs", type=int, default=1)
    ap.add_argument("--ascension", type=int, default=10)
    ap.add_argument("--mode", default="Standard")
    ap.add_argument("--victory-pool", action="store_true", help="solve_combat 带 victory_pool=true（胜利终局池进战斗日志）")
    ap.add_argument("--policy", default="simple", help="simple / Balanced / GreedyElite / ThinDeck / EpsilonExplore，或 底层策略@扰动概率（如 GreedyElite@0.15）"
                         "（--runs 里写了第三段就按那一段）")
    ap.add_argument("--catalog", default=None, help="现成的静态目录文件（缺省由外壳导出到 OUT/catalog.json）")
    ap.add_argument("--empirical", default=None, help="经验分数据文件（叠加到粗评分）")
    ap.add_argument("--recycle-shells-every", type=int, default=0,
                    help="每个外壳跑完 N 局就关掉换新（缺省 0 = 不换；长驻外壳内存会涨）")
    ap.add_argument("--allow-holdout", action="store_true", help="评测用：允许留出集（LHO-）种子")
    a = ap.parse_args()
    solve_kw = {"victory_pool": True} if a.victory_pool else None
    runs = []
    for x in a.runs.split(","):
        if x:
            parts = x.split(":", 2)      # 第三段是策略名，可以含冒号（Neural:<模型>…）
            runs.append((parts[0], parts[1], parts[2] if len(parts) > 2 else a.policy))
    check_runs_holdout(runs, a.allow_holdout)
    summary = run_batch(a.out, runs, a.procs, a.ascension, a.mode, a.catalog, a.empirical, solve_kw=solve_kw,
                        recycle_every=a.recycle_shells_every)
    return 0 if summary["guard_ok"] else 99


def check_runs_holdout(runs, allow=False):
    """--runs 里的种子缺省不许是留出集（LHO-）；评测时带 --allow-holdout。"""
    from ..data import holdout
    return holdout.check([s for _, s, _ in runs], "runner --runs", allow=allow)


def run_batch(out, runs, procs=1, asc=10, mode="Standard", catalog=None, empirical=None, solve_kw=None, recycle_every=0):
    """runs: [(角色, 种子, 策略名)]。返回批次摘要（含存档比对是否无差异 guard_ok）。
    recycle_every > 0：每个外壳跑完这么多局换新（0 = 不换）。"""
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    chunks = [(i, runs[i::procs], out, asc, mode, catalog, empirical, solve_kw)
              + ((recycle_every,) if recycle_every else ()) for i in range(procs)]
    t0 = time.time()
    with guard.Guard(f"runner {out}") as g:
        if procs == 1:
            allr = worker(chunks[0])
        else:
            with mp.Pool(procs) as pool:
                allr = [r for rs in pool.map(worker, chunks) for r in rs]
    wall = time.time() - t0
    summary = {"runs": len(allr), "wall_s": round(wall, 1), "runs_per_hour": round(len(allr) / wall * 3600, 1) if wall else None,
               "guard_ok": g.ok, "procs": procs, "ascension": asc, "mode": mode}
    if recycle_every:
        summary["recycle_shells_every"] = recycle_every
    with open(os.path.join(out, "batch-summary.json"), "w") as f:
        json.dump({"summary": summary, "runs": allr, "guard": g.report}, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False))
    return summary

if __name__ == "__main__":
    raise SystemExit(main())
