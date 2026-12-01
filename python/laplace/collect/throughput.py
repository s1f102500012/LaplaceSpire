"""从分片清单算吞吐与总机时估算。

    python3 -m laplace.collect.throughput RESULTS [--target-runs 2500] [--combats-per-run 20] [--cores 64]

两种口径：
- 进程口径：每个 attempt 的墙钟 × 该次的外壳进程数，合计为「进程·小时」；局数 / 进程·小时 = 每进程每小时多少局。
  含外壳启动、静态目录导出、子进程之间的负载不均，是估机时该用的数。每核跑一个外壳进程时，就是「每核每小时」。
- 单局口径：各局自己的墙钟合计（不含启动与不均），作参考。
内存取各局结束时外壳报的常驻内存（rss_mb）的中位与最大。
"""
import argparse
import json
import statistics
import sys

from .verify import find_manifests


def measure(roots):
    proc_s = 0.0
    runs = combats = 0
    walls, rss = [], []
    seen_attempts = set()
    machines = set()
    for sdir, m in find_manifests(roots):
        machines.add(json.dumps({k: (m.get("machine") or {}).get(k) for k in ("platform", "machine", "cpus_available")},
                                sort_keys=True))
        for inv in m.get("invocations", []):
            for a in inv.get("attempts", []):
                key = (sdir, a["dir"])
                if key in seen_attempts:
                    continue
                seen_attempts.add(key)
                proc_s += (a.get("wall_s") or 0) * (a.get("procs") or 1)
        for r in m.get("runs", []):
            if r.get("status") in ("ok", "aborted"):
                runs += 1
                combats += r.get("combats") or 0
                if r.get("wall_s"):
                    walls.append(r["wall_s"])
                if r.get("rss_mb"):
                    rss.append(r["rss_mb"])
    ph = proc_s / 3600
    out = {"runs": runs, "combats": combats, "proc_hours": round(ph, 3),
           "runs_per_proc_hour": round(runs / ph, 1) if ph else None,
           "combats_per_proc_hour": round(combats / ph, 1) if ph else None,
           "combats_per_run": round(combats / runs, 1) if runs else None,
           "run_wall_s": {"median": round(statistics.median(walls), 1), "p90": round(sorted(walls)[int(0.9 * (len(walls) - 1))], 1),
                          "sum_hours": round(sum(walls) / 3600, 3)} if walls else None,
           "runs_per_proc_hour_single_run_basis": round(runs / (sum(walls) / 3600), 1) if walls else None,
           "rss_mb": {"median": statistics.median(rss), "max": max(rss)} if rss else None,
           "machines": [json.loads(x) for x in sorted(machines)]}
    return out


def estimate(t, target_runs, cores, procs_per_core=1.0):
    if not t.get("runs_per_proc_hour"):
        return None
    proc_hours = target_runs / t["runs_per_proc_hour"]
    res = {"target_runs": target_runs, "proc_hours": round(proc_hours, 1)}
    if cores:
        procs = max(1, int(cores * procs_per_core))
        res.update(cores=cores, procs=procs, wall_hours=round(proc_hours / procs, 2))
        if t.get("rss_mb"):
            res["mem_gb_needed_max"] = round(procs * t["rss_mb"]["max"] / 1024, 1)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("roots", nargs="+")
    ap.add_argument("--target-runs", type=int)
    ap.add_argument("--cores", type=int)
    ap.add_argument("--procs-per-core", type=float, default=1.0)
    a = ap.parse_args(argv)
    t = measure(a.roots)
    print(json.dumps(t, ensure_ascii=False, indent=1))
    if a.target_runs:
        print(json.dumps({"estimate": estimate(t, a.target_runs, a.cores, a.procs_per_core)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
