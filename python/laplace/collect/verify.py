"""合并 / 校验采数据结果：查重复种子、缺局、清单与文件不符。

    python3 -m laplace.collect.verify RESULTS [RESULTS2 …] [--plan-dir PLANDIR …] [--write-index RESULTS/index.jsonl]

RESULTS 是结果根目录（或其中某个计划的目录）；几台机器各自收回来的目录可以一起给（或先 rsync 进同一个根目录——
分片目录互不重叠，直接合并即可）。查的内容：
- 错误（退出码 1）：同一种子出现在多个分片 / 多个计划里；同名战斗日志出现多份（data 管线会按文件名去重，必须先查清）；
  清单里记的日志文件不存在；日志目录里有清单没记的日志（poisoned/ 以外）；局外轨迹缺尾记；战斗日志条数与记录的战斗数不符；
  给了 --plan-dir 时，计划里的局没有结果（没跑 / 没跑完）、结果里出现计划外的局、plan_hash 不符。
- 提醒：跑了但失败的局（failed，日志已挪进 poisoned/）、中止局、终局对不上的场次、各分片的提交哈希 / 构建指纹 / 静态目录不一致。
--write-index 把所有局（状态、角色、种子、日志相对路径）写成一份 JSONL 总索引，供 data 管线或抽样使用。
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict

from . import common as C


def find_manifests(roots):
    out = []
    for r in roots:
        for dp, dns, fns in os.walk(r):
            dns[:] = [d for d in dns if d not in ("poisoned", "logs", "gamelogs", "repro")]
            if "manifest.json" in fns:
                m = C.read_json(os.path.join(dp, "manifest.json"))
                if isinstance(m, dict) and m.get("plan_hash") and m.get("shard"):
                    out.append((dp, m))
    return out


def find_logs(roots):
    out = []
    for r in roots:
        for dp, dns, fns in os.walk(r):
            dns[:] = [d for d in dns if "poisoned" not in d]
            for f in fns:
                if f.endswith(".combat.jsonl") or f.endswith(".macro.jsonl"):
                    out.append(os.path.join(dp, f))
    return out


def count_lines(path):
    with open(path, "rb") as f:
        return sum(1 for line in f if line.strip())


def last_kind(path):
    last = None
    for r in C.read_jsonl(path):
        last = r
    return (last or {}).get("kind")


def verify(roots, plan_dirs=(), check_files=True):
    errors, warnings = [], []
    manifests = find_manifests(roots)
    seed_where = defaultdict(list)
    referenced = set()
    index = []
    counts = Counter()
    distinct = {"commit": set(), "build": set(), "catalog": set()}
    combats = 0
    mismatch = 0
    for sdir, m in manifests:
        tag = f"{m['plan']}/{m['shard']}"
        distinct["commit"].add((m.get("code") or {}).get("commit"))
        distinct["build"].add((m.get("build") or {}).get("fingerprint"))
        for ci in (m.get("catalogs") or {}).values():
            distinct["catalog"].add(ci.get("sha256"))
        for r in m.get("runs", []):
            st = r.get("status")
            counts[st] += 1
            seed_where[r["seed"]].append(tag)
            row = {"plan": m["plan"], "shard": m["shard"], "mode": m.get("mode"), "ascension": m.get("ascension"),
                   "task": m.get("task"), **{k: r.get(k) for k in ("seed", "character", "policy", "status", "won", "act", "floor",
                                                                    "combats", "wall_s", "mismatch_combats")},
                   "logs": [os.path.relpath(os.path.join(sdir, p), roots[0]) for p in r.get("logs", [])]}
            index.append(row)
            if st in ("failed", "missing"):
                warnings.append(f"{tag} {r['seed']}: {st} {r.get('error') or ''}".rstrip())
            if st not in C.DONE:
                continue
            combats += r.get("combats") or 0
            mismatch += r.get("mismatch_combats") or 0
            if r.get("mismatch_combats"):
                warnings.append(f"{tag} {r['seed']}: 终局对不上 {r['mismatch_combats']} 场")
            if st == "aborted":
                warnings.append(f"{tag} {r['seed']}: 中止 {r.get('error')}")
            paths = [os.path.join(sdir, p) for p in r.get("logs", [])]
            for p in paths:
                referenced.add(os.path.realpath(p))
            if not check_files:
                continue
            cl = [p for p in paths if p.endswith(".combat.jsonl")]
            ml = [p for p in paths if p.endswith(".macro.jsonl")]
            if len(ml) != 1:
                errors.append(f"{tag} {r['seed']}: 清单里局外轨迹 {len(ml)} 份（应为 1）")
            for p in paths:
                if not os.path.exists(p):
                    errors.append(f"{tag} {r['seed']}: 清单记的文件不存在 {os.path.relpath(p, sdir)}")
            for p in ml:
                if os.path.exists(p) and last_kind(p) != "end":
                    errors.append(f"{tag} {r['seed']}: 局外轨迹没有尾记（不完整）")
            n = sum(count_lines(p) for p in cl if os.path.exists(p))
            if (r.get("combats") or 0) != n:
                errors.append(f"{tag} {r['seed']}: 战斗日志 {n} 条，记录的战斗数 {r.get('combats')}")
    for seed, where in seed_where.items():
        if len(where) > 1:
            errors.append(f"种子 {seed} 重复出现：{', '.join(where)}")
    by_name = defaultdict(list)
    for p in find_logs(roots):
        by_name[os.path.basename(p)].append(p)
        if check_files and os.path.realpath(p) not in referenced:
            errors.append(f"清单没记的日志：{p}")
    for name, ps in by_name.items():
        if len(ps) > 1:
            errors.append(f"同名日志 {len(ps)} 份：{name}")
    for pd in plan_dirs:
        from .plan import load_plan_dir
        plan, idx = load_plan_dir(pd)
        jobs = {j["seed"]: j for j in C.read_jsonl(os.path.join(pd, "jobs.jsonl"))}
        mine = [(sdir, m) for sdir, m in manifests if m["plan"] == plan["name"]]
        for sdir, m in mine:
            if m["plan_hash"] != plan["plan_hash"]:
                errors.append(f"{plan['name']}/{m['shard']}: plan_hash {m['plan_hash']} 与计划目录 {plan['plan_hash']} 不符")
        got = {r["seed"]: r for _, m in mine for r in m.get("runs", [])}
        missing = [s for s in jobs if s not in got or got[s].get("status") == "missing"]
        failed = [s for s in jobs if s in got and got[s].get("status") == "failed"]
        if failed:
            warnings.append(f"{plan['name']}: {len(failed)} 局跑了但失败（崩溃 / 卡住 / 协议错误；可 --retry-failed 重试，确定性失败会照样复现）")
        extra = [s for s in got if s not in jobs]
        shards_seen = {m["shard"] for _, m in mine}
        no_shard = [s["shard"] for s in idx["shards"] if s["shard"] not in shards_seen]
        if missing:
            errors.append(f"{plan['name']}: 缺 {len(missing)} 局（还没跑的分片 {len(no_shard)} 个；例 {missing[:5]}）")
        if extra:
            errors.append(f"{plan['name']}: 结果里有计划外的局 {len(extra)} 个（例 {extra[:5]}）")
    for k, v in distinct.items():
        v.discard(None)
        if len(v) > 1:
            warnings.append(f"各分片的 {k} 不一致：{sorted(v)}")
    summary = {"manifests": len(manifests), "runs": sum(counts.values()), "status": dict(counts), "combats": combats,
               "mismatch_combats": mismatch, "errors": len(errors), "warnings": len(warnings),
               "commits": sorted(distinct["commit"]), "builds": sorted(distinct["build"]), "catalogs": sorted(distinct["catalog"])}
    return summary, errors, warnings, index


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("roots", nargs="+")
    ap.add_argument("--plan-dir", action="append", default=[])
    ap.add_argument("--write-index")
    ap.add_argument("--no-files", action="store_true", help="只核对清单，不逐个打开日志（大批量时快）")
    ap.add_argument("--max-lines", type=int, default=40)
    a = ap.parse_args(argv)
    summary, errors, warnings, index = verify([os.path.abspath(r) for r in a.roots], a.plan_dir, not a.no_files)
    for e in errors[:a.max_lines]:
        print("错误:", e)
    if len(errors) > a.max_lines:
        print(f"错误: …… 另有 {len(errors) - a.max_lines} 条")
    for w in warnings[:a.max_lines]:
        print("提醒:", w)
    if len(warnings) > a.max_lines:
        print(f"提醒: …… 另有 {len(warnings) - a.max_lines} 条")
    if a.write_index:
        with open(a.write_index, "w", encoding="utf-8") as f:
            for row in index:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
