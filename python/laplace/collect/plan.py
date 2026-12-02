"""计划 → 全局唯一的种子名与分片清单。

    python3 -m laplace.collect.plan PLAN.json --out PLANDIR

计划文件（JSON）：
    {
      "name": "a10-heur-2500",           # 结果目录名；只含字母数字 . _ -
      "seed_prefix": "H1A",              # 种子前缀，只含大写字母与数字；不同计划必须用不同前缀
      "shard_size": 40,                  # 每个分片的局数
      "items": [
        {"task": "heuristic", "characters": "ALL", "policies": ["Balanced", "GreedyElite", "ThinDeck", "EpsilonExplore"],
         "mode": "Standard", "ascension": 10, "runs": 104},         # 每个（角色, 策略）跑 runs 局；
                                                                     # 策略也可写「底层策略@扰动概率」，如 GreedyElite@0.15
        {"task": "beam", "characters": "ALL", "policies": ["beam4"], "mode": "Standard", "ascension": 10, "runs": 35,
         "extra": {"max_combats": 140}}                               # 内置束搜索任务（collect/beam.py），策略名 beam<束宽>
      ],
      "tasks": {"其它": {"command": "..."}}  # 可选：命令模板类任务（见 shard.py 的 run_command_attempt）；
                                            # 给了 tasks.beam.command 时 beam 也按命令模板跑（兼容旧写法）
    }

种子名 = 前缀 + 6 位全局序号（如 H1A000123），在整个计划里互不相同（不再让 6 个角色共用同名种子）；
不同计划之间靠前缀区分，verify.py 合并时会查重。分片按（任务, 模式, 进阶）分组，组内按计划名定的固定次序打乱
（让每片的角色 / 策略混在一起、耗时均匀）后切块；分片编号全局连续（s0000、s0001 …）。
输出：PLANDIR/plan.json（规范化副本，含 plan_hash）、jobs.jsonl、shards/<编号>.json、index.json。
已有的 PLANDIR 只在内容完全相同时允许重写（防止改了计划却沿用旧结果）。
"""
import argparse
import hashlib
import json
import os
import random
import re
import sys

from .common import CHARACTERS, SEED_ALPHABET, read_json, write_json

TASKS_BUILTIN = ("heuristic", "beam")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def normalize(plan):
    if not NAME_RE.match(plan.get("name", "")):
        raise ValueError("计划要有 name，只含字母数字 . _ -")
    prefix = plan.get("seed_prefix", "")
    if not prefix or not set(prefix) <= SEED_ALPHABET or len(prefix) > 6:
        raise ValueError("seed_prefix 只含大写字母与数字，1~6 个字符")
    shard_size = int(plan.get("shard_size", 40))
    if shard_size < 1:
        raise ValueError("shard_size 至少 1")
    tasks = plan.get("tasks", {}) or {}
    items = []
    for i, it in enumerate(plan.get("items") or []):
        task = it.get("task", "heuristic")
        if task not in TASKS_BUILTIN and task not in tasks:
            raise ValueError(f"第 {i} 项：任务类型 {task} 既不是内置的 {TASKS_BUILTIN}，也没有在 tasks 里给命令模板")
        chars = it.get("characters", "ALL")
        if isinstance(chars, str) and chars != "ALL":
            chars = [chars]   # 只写一个角色名的字符串（"DEFECT"）也按一个角色算，不拆成字母
        chars = list(CHARACTERS) if chars == "ALL" else [c.upper() for c in chars]
        bad = [c for c in chars if c not in CHARACTERS]
        if bad:
            raise ValueError(f"第 {i} 项：不认识的角色 {bad}")
        pols = it.get("policies") or [it.get("policy", "Balanced")]
        if task == "heuristic":
            from ..policies.heuristic import policy_params
            from ..policies.neural import is_neural, parse_name
            for p in pols:
                if is_neural(p):
                    parse_name(p)      # 策略采样 Neural:<模型>@tau=..#g=G（一个作业 = 一颗种子 G 条，见 policies/neural.py）
                elif p not in ("simple", "simple-v1"):
                    policy_params(p)   # 策略名写错（含「底层策略@扰动概率」写法）在生成计划时就报错
        if task == "beam" and not (tasks.get("beam") or {}).get("command"):
            from .beam import beam_width
            for p in pols:
                beam_width(p)   # 内置束搜索任务：策略名必须是 beam<束宽>
        mode = it.get("mode", "Standard")
        if mode not in ("Standard", "Dread"):
            raise ValueError(f"第 {i} 项：mode 只能是 Standard / Dread")
        asc = int(it.get("ascension", 10))
        if mode == "Dread" and asc != 10:
            raise ValueError(f"第 {i} 项：恐惧模式的进阶固定为 10")
        runs = int(it.get("runs", 0))
        if runs < 1:
            raise ValueError(f"第 {i} 项：runs 至少 1")
        items.append({"task": task, "characters": chars, "policies": pols, "mode": mode, "ascension": asc, "runs": runs,
                      **({"extra": it["extra"]} if it.get("extra") else {})})
    if not items:
        raise ValueError("计划没有 items")
    out = {"name": plan["name"], "seed_prefix": prefix, "shard_size": shard_size, "items": items, "tasks": tasks}
    if plan.get("allow_holdout"):
        out["allow_holdout"] = True  # 评测计划显式放行留出集（LHO-）；缺省不写，规范化副本与旧计划逐字相同
    return out


def expand(plan):
    """规范化后的计划 → 局列表（每局一个全局唯一的种子）。"""
    jobs = []
    n = 0
    for it in plan["items"]:
        for ch in it["characters"]:
            for pol in it["policies"]:
                for _ in range(it["runs"]):
                    seed = f"{plan['seed_prefix']}{n:06d}"
                    n += 1
                    jobs.append({"seed": seed, "character": ch, "policy": pol, "mode": it["mode"], "ascension": it["ascension"],
                                 "task": it["task"], **({"extra": it["extra"]} if it.get("extra") else {})})
    if n > 999999:
        raise ValueError("单个计划最多 999999 局（种子序号 6 位）")
    seeds = [j["seed"] for j in jobs]
    assert len(set(seeds)) == len(seeds)
    from ..data import holdout
    allow = bool(plan.get("allow_holdout"))
    holdout.check(seeds, f"采集计划 {plan['name']}", allow=allow)
    if plan["seed_prefix"].upper().startswith("LHO") and not allow:
        raise holdout.HoldoutError(f"采集计划 {plan['name']}：种子前缀 {plan['seed_prefix']} 与留出集 LHO- 系列相撞")
    return jobs


def make_shards(plan, jobs):
    groups = {}
    for j in jobs:
        groups.setdefault((j["task"], j["mode"], j["ascension"]), []).append(j)
    shards = []
    rng = random.Random(int(hashlib.sha256(plan["name"].encode()).hexdigest()[:16], 16))
    for key in sorted(groups, key=lambda k: (k[0], k[1], k[2])):
        g = list(groups[key])
        rng.shuffle(g)
        for i in range(0, len(g), plan["shard_size"]):
            sid = f"s{len(shards):04d}"
            shards.append({"shard": sid, "task": key[0], "mode": key[1], "ascension": key[2], "jobs": g[i:i + plan["shard_size"]]})
    return shards


def plan_hash(plan, jobs):
    blob = json.dumps({"plan": plan, "jobs": jobs}, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def build(plan_raw):
    plan = normalize(plan_raw)
    jobs = expand(plan)
    shards = make_shards(plan, jobs)
    plan["plan_hash"] = plan_hash({k: v for k, v in plan.items() if k != "plan_hash"}, jobs)
    for s in shards:
        s["plan"] = plan["name"]
        s["plan_hash"] = plan["plan_hash"]
    return plan, jobs, shards


def write_plan_dir(plan, jobs, shards, out):
    old = read_json(os.path.join(out, "plan.json"))
    if old and old.get("plan_hash") != plan["plan_hash"]:
        raise SystemExit(f"{out} 里已有另一份计划（plan_hash {old.get('plan_hash')} != {plan['plan_hash']}），换一个目录")
    os.makedirs(os.path.join(out, "shards"), exist_ok=True)
    write_json(os.path.join(out, "plan.json"), plan)
    with open(os.path.join(out, "jobs.jsonl"), "w", encoding="utf-8") as f:
        for j in jobs:
            f.write(json.dumps(j, ensure_ascii=False) + "\n")
    for s in shards:
        write_json(os.path.join(out, "shards", s["shard"] + ".json"), s)
    index = {"plan": plan["name"], "plan_hash": plan["plan_hash"], "total_runs": len(jobs),
             "shards": [{"shard": s["shard"], "task": s["task"], "mode": s["mode"], "ascension": s["ascension"],
                         "runs": len(s["jobs"])} for s in shards]}
    write_json(os.path.join(out, "index.json"), index)
    return index


def load_plan_dir(d):
    plan = read_json(os.path.join(d, "plan.json"))
    index = read_json(os.path.join(d, "index.json"))
    if not plan or not index:
        raise SystemExit(f"{d} 不是计划目录（缺 plan.json / index.json）")
    return plan, index


def load_shard(d, sid):
    s = read_json(os.path.join(d, "shards", sid + ".json"))
    if not s:
        raise SystemExit(f"计划目录里没有分片 {sid}")
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("plan")
    ap.add_argument("--out", required=True, help="计划目录（分片清单写在这里）")
    a = ap.parse_args(argv)
    with open(a.plan, encoding="utf-8") as f:
        plan, jobs, shards = build(json.load(f))
    idx = write_plan_dir(plan, jobs, shards, a.out)
    print(json.dumps({"plan": plan["name"], "plan_hash": plan["plan_hash"], "runs": len(jobs), "shards": len(shards),
                      "first_seed": jobs[0]["seed"], "last_seed": jobs[-1]["seed"]}, ensure_ascii=False))
    return 0 if idx else 1


if __name__ == "__main__":
    sys.exit(main())
