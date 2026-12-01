"""用简单策略经协议跑一整局；多进程并发跑多局。

python3 -m laplace.host_client.runner --out DIR --runs IRONCLAD:S1,SILENT:S2 [--procs 2] [--ascension 10] [--mode Standard] [--victory-pool]
一批运行的前后做存档目录比对（guard），每个子进程一个长驻外壳、顺序跑分到的局（外壳支持同一进程先后 reset 多局）。
"""
import argparse
import json
import multiprocessing as mp
import os
import time

from .client import Shell, ShellError
from . import guard
from ..policies.simple import SimplePolicy


def run_one(sh, ch, seed, asc, mode, log_dir, max_steps=4000, solve_kw=None):
    pol = SimplePolicy()
    t0 = time.time()
    resp = sh.call("reset", character=ch, seed=seed, ascension=asc, game_mode=mode, log_dir=log_dir, include_save=False,
                   run_id=f"{ch}-{seed}-{mode}-A{asc}")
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
                r = sh.call("solve_combat", preset="auto", extra={"policy": pol.name}, **(solve_kw or {}))
                log = r["combat_log"]
                combats += 1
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
                key = pol.act(resp)
                r = sh.call("step", action=key, extra={"policy": pol.name})
                macro_ms += r.get("ms", 0)
        except ShellError as e:
            err = f"{e.code}: {e.message}"
            break
        resp = r
        steps += 1
    end = resp.get("observation", {}).get("end") or {}
    return {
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


def worker(args):
    idx, runs, out, asc, mode, solve_kw = args
    res = []
    sh = Shell(os.path.join(out, f"shell-{idx}.stderr.log"), logs_dir=os.path.join(out, "gamelogs"))
    try:
        for ch, seed in runs:
            try:
                r = run_one(sh, ch, seed, asc, mode, os.path.join(out, "logs"), solve_kw=solve_kw)
            except Exception as e:
                r = {"character": ch, "seed": seed, "mode": mode, "crash": repr(e)}
            st = sh.call("stats", check=False)
            r["rss_mb"] = st.get("rssMB")
            res.append(r)
            with open(os.path.join(out, f"runs-{idx}.jsonl"), "a") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            print(json.dumps(r, ensure_ascii=False), flush=True)
            if r.get("crash"):
                break
    finally:
        sh.close()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", required=True, help="角色:种子,...")
    ap.add_argument("--procs", type=int, default=1)
    ap.add_argument("--ascension", type=int, default=10)
    ap.add_argument("--mode", default="Standard")
    ap.add_argument("--victory-pool", action="store_true", help="solve_combat 带 victory_pool=true（胜利终局池进战斗日志）")
    a = ap.parse_args()
    solve_kw = {"victory_pool": True} if a.victory_pool else None
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    runs = [tuple(x.split(":", 1)) for x in a.runs.split(",") if x]
    chunks = [(i, runs[i::a.procs], out, a.ascension, a.mode, solve_kw) for i in range(a.procs)]
    t0 = time.time()
    with guard.Guard(f"runner {out}") as g:
        if a.procs == 1:
            allr = worker(chunks[0])
        else:
            with mp.Pool(a.procs) as pool:
                allr = [r for rs in pool.map(worker, chunks) for r in rs]
    wall = time.time() - t0
    summary = {"runs": len(allr), "wall_s": round(wall, 1), "runs_per_hour": round(len(allr) / wall * 3600, 1) if wall else None,
               "guard_ok": g.ok, "procs": a.procs}
    with open(os.path.join(out, "batch-summary.json"), "w") as f:
        json.dump({"summary": summary, "runs": allr, "guard": g.report}, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if g.ok else 99


if __name__ == "__main__":
    raise SystemExit(main())
