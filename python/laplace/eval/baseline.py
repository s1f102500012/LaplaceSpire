"""M0 启发式基线的批量评测：按（角色 × 种子 × 策略）组批，经 host_client.runner 跑（带存档目录保护）。

python3 -m laplace.eval.baseline --out ../target/m0/base --prefix M0 --seeds 1-10 \
    --policies Balanced,GreedyElite,ThinDeck,EpsilonExplore,simple [--chars ...] [--procs 2] [--mode Standard] \
    [--catalog FILE] [--empirical FILE]

种子名 <前缀>-<角色>-<两位序号>（如 M0-IRONCLAD-01）。普通战极速档、精英与首领生产档单次搜索（solve_combat preset=auto，并行度 1）。
已经跑完的（角色, 种子, 策略）在 OUT 下的 runs-*.jsonl 里有记录时跳过（可分批续跑）。
"""
import argparse
import glob
import json
import os

from ..host_client.runner import run_batch

CHARS = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")


def parse_range(s):
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def done_runs(out):
    got = set()
    for f in glob.glob(os.path.join(out, "**", "runs-*.jsonl"), recursive=True):
        for line in open(f):
            r = json.loads(line)
            if not r.get("crash"):
                got.add((r["character"], r["seed"], r.get("policy_arg") or r.get("policy")))
    return got


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--prefix", default="M0")
    ap.add_argument("--seeds", default="1-10")
    ap.add_argument("--chars", default=",".join(CHARS))
    ap.add_argument("--policies", default="Balanced,GreedyElite,ThinDeck,EpsilonExplore")
    ap.add_argument("--procs", type=int, default=2)
    ap.add_argument("--ascension", type=int, default=10)
    ap.add_argument("--mode", default="Standard")
    ap.add_argument("--catalog", default=None)
    ap.add_argument("--empirical", default=None)
    ap.add_argument("--batch", default=None, help="本批的子目录名（缺省按策略与种子范围命名）")
    a = ap.parse_args()
    pols = [p for p in a.policies.split(",") if p]
    seeds = parse_range(a.seeds)
    chars = [c for c in a.chars.split(",") if c]
    have = done_runs(a.out)
    runs = []
    # 角色交错、策略交错，使两个进程分到的负载接近
    for n in seeds:
        for p in pols:
            for c in chars:
                seed = f"{a.prefix}-{c}-{n:02d}"
                name = "simple-v1" if p == "simple" else p
                if (c, seed, name) not in have:
                    runs.append((c, seed, p))
    print(f"[baseline] 待跑 {len(runs)} 局（已有 {len(have)} 局记录）", flush=True)
    if not runs:
        return 0
    sub = a.batch or f"b-{a.prefix}-{a.seeds}-{len(runs)}"
    s = run_batch(os.path.join(a.out, sub), runs, a.procs, a.ascension, a.mode, a.catalog, a.empirical)
    return 0 if s["guard_ok"] else 99


if __name__ == "__main__":
    raise SystemExit(main())
