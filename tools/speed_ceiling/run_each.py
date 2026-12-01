#!/usr/bin/env python3
"""实验 P 的批跑：对每根跑一次 `sts2 pricing-pool`（根旁有 <名字>.policy.json 时并进策略），并发 --jobs（≤3）。
用法（工程根目录，python3 -I）：
  tools/speed_ceiling/run_each.py --roots DIR --only A,B,... --out-dir target/sc/p [--jobs 3] [--extra-args "--no-resolve --extra-pool-pricing pot0"]
"""
import argparse, concurrent.futures, json, os, subprocess, sys

POL = "tools/policy-lab/policies"


def merged(path, extra, out):
    with open(path) as f:
        pol = json.load(f)
    pol.update(extra)
    with open(out, "w") as f:
        json.dump(pol, f)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--roots", required=True)
    ap.add_argument("--only", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--sts2", default="target/release/sts2")
    ap.add_argument("--extra-args", default="", help="原样追加给 sts2 pricing-pool 的参数（空格分隔）")
    a = ap.parse_args()
    os.makedirs(os.path.join(a.out_dir, "tmp"), exist_ok=True)
    names = a.only.split(",")

    def one(n):
        out = os.path.join(a.out_dir, n + ".json")
        if os.path.exists(out):
            return n, "已有"
        pol, boss = f"{POL}/prod.json", f"{POL}/prod-boss.json"
        pp = os.path.join(a.roots, n + ".policy.json")
        if os.path.exists(pp):
            with open(pp) as f:
                extra = json.load(f)
            pol = merged(pol, extra, os.path.join(a.out_dir, "tmp", n + "-p.json"))
            boss = merged(boss, extra, os.path.join(a.out_dir, "tmp", n + "-b.json"))
        cmd = [a.sts2, "pricing-pool", os.path.join(a.roots, n + ".json"), "--policy", pol, "--boss-policy", boss, "-o", out, *a.extra_args.split()]
        p = subprocess.run(cmd, capture_output=True, text=True)
        return n, "ok" if p.returncode == 0 else p.stderr.strip()[-300:]

    with concurrent.futures.ThreadPoolExecutor(min(a.jobs, 3)) as ex:
        for n, msg in ex.map(one, names):
            print(n, msg, flush=True)


if __name__ == "__main__":
    sys.exit(main())
