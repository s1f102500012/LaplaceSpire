"""按分片运行：断点续跑、失败的局单独记录并可重试、每个分片写一份清单。

    python3 -m laplace.collect.shard --plan-dir PLANDIR --out RESULTS (--shard s0003 [--shard s0004] | --machine K --machines M | --all)
                                     [--procs 8] [--beam-workers 2] [--retry-failed] [--max-retries 2] [--recycle-shells-every N]

结果目录：RESULTS/<计划名>/shards/<分片>/
    manifest.json          分片清单（提交哈希、静态目录版本、外壳构建指纹、机器信息、每次调用的起止时间、各局状态与结果路径）
    attempt-01/            第一次运行（就是 host_client.runner.run_batch 的输出目录：logs/、runs-*.jsonl、catalog.json、…）
    attempt-02/            续跑 / 重试各开一个新目录，旧目录不覆盖
    poisoned/attempt-NN/   失败局（及没有结果记录的半截局）的日志挪到这里；data 管线按路径里的 "poisoned" 自动跳过
    failed.jsonl           当前仍失败的局（每次调用后重写）

断点续跑：已有结果记录（ok / aborted）的局跳过；没有记录的局（进程被杀、run_batch 子进程崩溃后没轮到的）下次自动补跑；
状态为 failed（崩溃、协议错误、策略异常）的局只在 --retry-failed 时重跑，每局最多重试 --max-retries 次。
本次调用里如果还有没轮到的局，会自动再开一个 attempt（最多 --max-attempts 次）。

任务类型：
- heuristic：调用 run_batch（每个子进程一个长驻外壳，经 guard 保护层）。
- beam：整局束搜索（collect/beam.py）。每局一个 laplace.search.cli run 子进程、--beam-workers 个外壳，同时
  --procs // --beam-workers 局；一局目录在 attempt-NN/beam/<种子>/，记录在 attempt-NN/runs-beam.jsonl。
  计划里给了 tasks.beam.command 时按命令模板跑（兼容旧写法）。
- 其它名字：计划里 tasks.<名字>.command 给的命令模板（见 docs/host/cloud-collect.md），
  每局起一个子进程（cwd 是仓库的 python/），模板里可用 {python} {repo} {out} {log_dir} {seed} {character} {policy}
  {mode} {ascension}；退出码 0 记 ok，否则 failed；命令若在 {out}/results/<种子>.json 写了结果，会并进这一局的记录。
保护层（guard）在任何一次运行后报告有差异时，立即停止全部分片、退出码 99（不自行还原，停下汇报）。
"""
import argparse
import concurrent.futures
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

from . import common as C
from .plan import load_plan_dir, load_shard


class GuardTripped(Exception):
    pass


def shard_dir(out, plan_name, sid):
    return os.path.join(out, plan_name, "shards", sid)


def attempt_dirs(sdir):
    if not os.path.isdir(sdir):
        return []
    return sorted(d for d in os.listdir(sdir) if d.startswith("attempt-") and os.path.isdir(os.path.join(sdir, d)))


def load_records(sdir):
    """seed → (attempt 目录名, 记录)；同一局在多个 attempt 里出现时以后面的为准。"""
    recs = {}
    for ad in attempt_dirs(sdir):
        base = os.path.join(sdir, ad)
        for fn in sorted(os.listdir(base)):
            if fn.startswith("runs-") and fn.endswith(".jsonl"):
                for r in C.read_jsonl(os.path.join(base, fn)):
                    if r.get("seed"):
                        recs[r["seed"]] = (ad, r)
    return recs


def log_files(sdir, ad):
    d = os.path.join(sdir, ad, "logs")
    if not os.path.isdir(d):
        return []
    return sorted(f for f in os.listdir(d) if f.endswith(".combat.jsonl") or f.endswith(".macro.jsonl"))


def quarantine(sdir, recs):
    """把「没有结果记录的半截局」与「失败局」的日志挪进 poisoned/（不删除；data 管线按路径跳过）。返回挪走的文件数。
    束搜索任务的一局目录（attempt-NN/beam/<种子>）整个挪（beam.quarantine）。"""
    from . import beam as B
    moved = B.quarantine(sdir, recs)
    for ad in attempt_dirs(sdir):
        for fn in log_files(sdir, ad):
            seed = C.seed_of_log(fn)
            owner = recs.get(seed)
            stale = owner is None or owner[0] != ad or C.run_status(owner[1]) == "failed"
            if not stale:
                continue
            dst_dir = os.path.join(sdir, "poisoned", ad)
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, fn)
            k = 1
            while os.path.exists(dst):
                dst = os.path.join(dst_dir, f"{fn}.{k}")
                k += 1
            shutil.move(os.path.join(sdir, ad, "logs", fn), dst)
            moved += 1
    return moved


def run_heuristic_attempt(adir, shard, jobs, procs, recycle_every=0):
    from ..host_client.runner import run_batch
    runs = [(j["character"], j["seed"], j["policy"]) for j in jobs]
    summary = run_batch(adir, runs, procs=max(1, min(procs, len(runs))), asc=shard["ascension"], mode=shard["mode"],
                        recycle_every=recycle_every)
    return summary.get("guard_ok")


def run_command_attempt(adir, shard, jobs, procs, template):
    """命令模板类任务（束搜索等）：每局一个子进程，整次运行在 guard 保护层里。"""
    from ..host_client import guard
    os.makedirs(os.path.join(adir, "logs"), exist_ok=True)
    os.makedirs(os.path.join(adir, "results"), exist_ok=True)
    pydir = os.path.join(C.REPO, "python")
    out_path = os.path.join(adir, "runs-cmd.jsonl")

    def one(j):
        fmt = {"python": sys.executable, "repo": C.REPO, "out": adir, "log_dir": os.path.join(adir, "logs"), "seed": j["seed"],
               "character": j["character"], "policy": j["policy"], "mode": j["mode"], "ascension": j["ascension"]}
        cmd = [x.format(**fmt) for x in shlex.split(template)]
        t0 = time.time()
        with open(os.path.join(adir, f"cmd-{j['seed']}.log"), "ab") as lf:
            rc = subprocess.run(cmd, cwd=pydir, stdout=lf, stderr=subprocess.STDOUT).returncode
        r = {k: j[k] for k in ("seed", "character", "policy", "mode", "ascension")}
        res = C.read_json(os.path.join(adir, "results", j["seed"] + ".json"))
        if isinstance(res, dict):
            r.update({k: v for k, v in res.items() if k not in r})
        r["rc"] = rc
        r["wall_s"] = round(time.time() - t0, 3)
        if rc != 0:
            r["error"] = r.get("error") or f"exit {rc}"
        return r

    with guard.Guard(f"collect {adir}") as g:
        with concurrent.futures.ThreadPoolExecutor(max(1, procs)) as ex:
            for r in ex.map(one, jobs):
                with open(out_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return g.ok


def run_record_summary(seed, ad, r, sdir):
    st = C.run_status(r)
    out = {"seed": seed, "character": r.get("character"), "policy": r.get("policy"), "status": st, "attempt": ad,
           "wall_s": r.get("wall_s"), "combats": r.get("combats"), "won": r.get("won"), "act": r.get("act"),
           "floor": r.get("floor"), "mismatch_combats": r.get("mismatch_combats"), "divergent_combats": r.get("divergent_combats"),
           "rss_mb": r.get("rss_mb")}
    if st != "ok":
        out["error"] = r.get("crash") or r.get("error") or r.get("aborted")
    if r.get("beam_dir"):
        from .beam import beam_logs
        out["beam_dir"] = os.path.join(ad, r["beam_dir"])
        out["logs"] = beam_logs(sdir, ad, r)
        for k in ("cache_hits", "total_combats_solved", "degrade_stage", "task_errors", "trajectory_replay_ok", "beam_width"):
            if k in r:
                out[k] = r[k]
        return out
    logs = [f for f in log_files(sdir, ad) if C.seed_of_log(f) == seed]
    out["logs"] = [os.path.join(ad, "logs", f) for f in logs]
    return out


def process_shard(plan, shard, out, procs, retry_failed=False, max_retries=2, max_attempts=3, log=print, beam_workers=2,
                  recycle_every=0):
    sdir = shard_dir(out, plan["name"], shard["shard"])
    os.makedirs(sdir, exist_ok=True)
    mpath = os.path.join(sdir, "manifest.json")
    old = C.read_json(mpath, {}) or {}
    if old.get("plan_hash") and old["plan_hash"] != plan["plan_hash"]:
        raise SystemExit(f"{sdir} 属于另一份计划（plan_hash {old['plan_hash']}），不在这里续跑")
    jobs = {j["seed"]: j for j in shard["jobs"]}
    retries = dict(old.get("retries", {}))
    inv = {"start": C.now_iso(), "procs": procs, "machine": C.machine_info(), "code": C.code_version(),
           "build": C.build_fingerprint(), "attempts": []}
    if inv["build"]["missing"]:
        log(f"[collect] 警告：构建指纹缺文件 {inv['build']['missing']}")
    task = shard["task"]
    template = None
    if task != "heuristic":
        template = (plan.get("tasks", {}).get(task) or {}).get("command")
        if not template and task != "beam":
            raise SystemExit(f"任务类型 {task} 没有命令模板（计划的 tasks.{task}.command）")
    guard_ok = True
    for _ in range(max_attempts):
        recs = load_records(sdir)
        failed = [s for s in jobs if s in recs and C.run_status(recs[s][1]) == "failed"]
        retry = [s for s in failed if retry_failed and retries.get(s, 0) < max_retries]
        pending = [s for s in jobs if s not in recs] + retry
        moved = quarantine(sdir, recs)
        if moved:
            log(f"[collect] {shard['shard']}: {moved} 份半截 / 待重试日志挪进 poisoned/")
        if not pending:
            break
        for s in retry:
            retries[s] = retries.get(s, 0) + 1
        ad = f"attempt-{len(attempt_dirs(sdir)) + 1:02d}"
        adir = os.path.join(sdir, ad)
        os.makedirs(adir)
        log(f"[collect] {shard['shard']} {ad}: {len(pending)} 局（其中重试 {len(retry)}），{procs} 进程，任务 {task}")
        t0 = time.time()
        a = {"dir": ad, "start": C.now_iso(), "runs": len(pending), "retries": len(retry), "procs": min(procs, len(pending))}
        try:
            run = [jobs[s] for s in pending]
            if task == "heuristic":
                ok = run_heuristic_attempt(adir, shard, run, procs, **({"recycle_every": recycle_every} if recycle_every else {}))
            elif template:
                ok = run_command_attempt(adir, shard, run, procs, template)
            else:
                from .beam import run_beam_attempt
                ok = run_beam_attempt(adir, shard, run, procs, beam_workers, log=log)
        finally:
            a["end"] = C.now_iso()
            a["wall_s"] = round(time.time() - t0, 1)
            inv["attempts"].append(a)
        a["guard_ok"] = ok
        if ok is False:
            guard_ok = False
            break
        after = load_records(sdir)
        if not any(s in after and after[s][0] == ad for s in pending):
            log(f"[collect] {shard['shard']} {ad}: 一局都没有出结果，不再自动续跑（看 {ad}/shell-*.stderr.log）")
            break
    inv["end"] = C.now_iso()
    recs = load_records(sdir)
    quarantine(sdir, recs)
    runs = [run_record_summary(s, *recs[s], sdir) if s in recs else {"seed": s, "character": jobs[s]["character"],
                                                                    "policy": jobs[s]["policy"], "status": "missing"}
            for s in sorted(jobs)]
    counts = {}
    for r in runs:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    catalogs = {}
    for ad in attempt_dirs(sdir):
        ci = C.catalog_info(os.path.join(sdir, ad, "catalog.json"))
        if ci:
            catalogs[ad] = ci
    manifest = {"plan": plan["name"], "plan_hash": plan["plan_hash"], "shard": shard["shard"], "task": task,
                "mode": shard["mode"], "ascension": shard["ascension"], "jobs": len(jobs), "counts": counts,
                "complete": counts.get("ok", 0) + counts.get("aborted", 0) == len(jobs),
                "code": inv["code"], "build": inv["build"], "catalogs": catalogs, "machine": inv["machine"],
                "invocations": old.get("invocations", []) + [inv], "retries": retries, "guard_ok_last": guard_ok, "runs": runs}
    C.write_json(mpath, manifest)
    with open(os.path.join(sdir, "failed.jsonl"), "w", encoding="utf-8") as f:
        for r in runs:
            if r["status"] in ("failed", "missing"):
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    log(f"[collect] {shard['shard']}: {json.dumps(counts, ensure_ascii=False)} → {mpath}")
    if not guard_ok:
        raise GuardTripped(f"{shard['shard']}: 保护层报告存档 / 游戏目录有差异，已停止（不自行还原）")
    return manifest


def select_shards(index, a):
    ids = [s["shard"] for s in index["shards"]]
    if a.shard:
        bad = [s for s in a.shard if s not in ids]
        if bad:
            raise SystemExit(f"计划里没有分片 {bad}")
        return a.shard
    if a.machines:
        return [s for i, s in enumerate(ids) if i % a.machines == a.machine]
    if a.all:
        return ids
    raise SystemExit("要给 --shard、--machine/--machines 或 --all")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan-dir", required=True)
    ap.add_argument("--out", required=True, help="结果根目录（下面按计划名分目录）")
    ap.add_argument("--shard", action="append", help="分片编号（可重复）")
    ap.add_argument("--machine", type=int, default=0, help="本机序号（0 起），与 --machines 一起按编号取模分配分片")
    ap.add_argument("--machines", type=int, default=0)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--procs", type=int, default=2, help="本机同时运行的外壳进程数（每个常驻中位约 0.65 GB、最大约 2.2 GB，按 2.5 GB 留）")
    ap.add_argument("--beam-workers", type=int, default=2, help="束搜索任务：每局的外壳进程数（同时跑 procs // beam-workers 局）")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--max-retries", type=int, default=2)
    ap.add_argument("--max-attempts", type=int, default=3, help="一次调用里每个分片最多开几个 attempt（补跑没轮到的局）")
    ap.add_argument("--recycle-shells-every", type=int, default=0,
                    help="heuristic 任务：每个外壳跑完 N 局换新（缺省 0 = 不换；命令模板任务每局本来就是新进程）")
    a = ap.parse_args(argv)
    plan, index = load_plan_dir(a.plan_dir)
    sids = select_shards(index, a)
    print(f"[collect] 计划 {plan['name']}（{plan['plan_hash']}），本次 {len(sids)} 个分片：{', '.join(sids[:8])}{' …' if len(sids) > 8 else ''}",
          flush=True)
    bad = 0
    for sid in sids:
        try:
            m = process_shard(plan, load_shard(a.plan_dir, sid), os.path.abspath(a.out), a.procs, a.retry_failed,
                              a.max_retries, a.max_attempts, log=lambda s: print(s, flush=True), beam_workers=a.beam_workers,
                              recycle_every=a.recycle_shells_every)
        except GuardTripped as e:
            print(f"[collect] !!! {e}", flush=True)
            return 99
        bad += 0 if m["complete"] else 1
    print(f"[collect] 完成：{len(sids) - bad} 个分片齐全，{bad} 个分片有缺局 / 失败局（见各分片 failed.jsonl）", flush=True)
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
