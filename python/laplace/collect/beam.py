"""采数据驱动器的束搜索任务（task: "beam"），以及束搜索结果目录的校验（驱动器跑的与直接调用 laplace.search.cli run 的都认）。

计划写法：
    {"task": "beam", "characters": "ALL", "policies": ["beam4"], "mode": "Standard", "ascension": 10, "runs": 35,
     "extra": {"max_combats": 140}}         # extra 可省；max_combats 缺省按束宽取 laplace.search.beam.MAX_COMBATS
策略名 beam<束宽>（beam4、beam6）；同一分片里可以混束宽，按束宽分别调用。计划的 tasks.beam.command 若给了命令模板，
仍按旧的命令模板任务跑（兼容）。

一局 = 一次 `python -m laplace.search.cli run --out <attempt>/beam/<种子> --runs <角色>:<种子> --beam B --workers W`
子进程（W = shard.py 的 --beam-workers，同时跑 --procs // W 局；任何时刻外壳进程数 ≤ --procs）。静态目录每个 attempt
只导出一次（attempt/catalog.json），拷进每局的 --out，束搜索就不再为每局起一个外壳导出。
一局目录：<attempt>/beam/<种子>/{runs.jsonl, batch-summary.json, catalog.json, shell-*.stderr.log, <模式>/<角色>/<种子>/…}；
结果记录写 <attempt>/runs-beam.jsonl（一局一行，带 beam_dir 相对路径），shard.py 的续跑 / 失败重试照旧按记录判断。
失败局（崩溃 / 退出码非 0 / 没有 summary.json）的一局目录挪进分片的 poisoned/<attempt>/beam/<种子>（data 管线按路径跳过）。
"""
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import common as C

POLICY_RE = re.compile(r"^beam([1-9][0-9]?)$")
SEED_FILES = ("summary.json", "layers.jsonl", "combats.jsonl", "best_trajectory.macro.jsonl", "best_trajectory.combat.jsonl")
GUARD_RC = 99   # laplace.search.cli run：保护层报差异时的退出码


def _spawn(cmd, cwd, stdout):
    """起一局束搜索子进程，返回退出码（单元测试替换它）。"""
    return subprocess.run(cmd, cwd=cwd, stdout=stdout, stderr=subprocess.STDOUT).returncode


def beam_width(policy):
    m = POLICY_RE.match(policy or "")
    if not m:
        raise ValueError(f"束搜索任务的策略名要写成 beam<束宽>（如 beam4），不认识 {policy!r}")
    return int(m.group(1))


# ---------------------------------------------------------------- 一局目录的校验（驱动器与直接调用共用）


def find_seed_dirs(roots):
    """找束搜索的一局目录（有 layers.jsonl 或 summary.json，且在 <模式>/<角色>/<种子>/ 下）。跳过 poisoned。"""
    out = []
    for r in roots:
        for dp, dns, fns in os.walk(r):
            dns[:] = sorted(d for d in dns if "poisoned" not in d and d not in ("gamelogs", "repro", "traj-host", "logs"))
            if "layers.jsonl" in fns or "summary.json" in fns:
                parts = os.path.normpath(dp).split(os.sep)
                if len(parts) >= 3 and parts[-3] in ("Standard", "Dread"):
                    out.append(dp)
                    dns[:] = []
    return sorted(out)


def seed_key(sd):
    parts = os.path.normpath(sd).split(os.sep)
    return tuple(parts[-3:])   # (模式, 角色, 种子)


def _lines(p):
    with open(p, "rb") as f:
        return sum(1 for line in f if line.strip())


def _last_kind(p):
    last = None
    for r in C.read_jsonl(p):
        last = r
    return (last or {}).get("kind")


def check_seed_dir(sd, check_files=True, audit=True):
    """一局目录 → (错误列表, 提醒列表, 摘要信息)。
    错误：缺摘要 / 缺日志、combats.jsonl 条数 ≠ summary.combats_true、最终轨迹的局外轨迹没有尾记、最终轨迹战斗日志条数
    ≠ 重走时的战斗数、audit.py 的核对不通过（进了战斗房却没开战、走进地图格直接回到地图、最终轨迹重走与搜索不一致）。
    提醒：分支任务出错、终局对不上的场次、束搜索降级到第 3 级。"""
    errors, warnings = [], []
    tag = "/".join(seed_key(sd))
    sp = os.path.join(sd, "summary.json")
    if not os.path.isfile(sp):
        return [f"{tag}: 没有 summary.json（没跑完 / 崩溃的半截局）"], [], {"complete": False}
    s = C.read_json(sp, {}) or {}
    info = {"complete": True, "seed": s.get("seed"), "character": s.get("character"), "mode": s.get("game_mode"),
            "ascension": s.get("ascension"), "beam_width": s.get("beam_width"), "won": s.get("won"), "act": s.get("best_act"),
            "floor": s.get("best_floor"), "combats": s.get("combats_true"), "cache_hits": s.get("cache_hits"),
            "mismatch_combats": s.get("mismatch_combats"), "wall_s": round(((s.get("timing") or {}).get("wall_ms") or 0) / 1000, 1)}
    if (info["mode"], info["character"], info["seed"]) != seed_key(sd):
        errors.append(f"{tag}: summary.json 的（模式, 角色, 种子）与目录不符")
    if s.get("task_errors"):
        warnings.append(f"{tag}: 分支任务出错 {len(s['task_errors'])} 次")
    if s.get("mismatch_combats"):
        warnings.append(f"{tag}: 终局对不上 {s['mismatch_combats']} 场")
    if (s.get("degrade_stage") or 0) >= 3:
        warnings.append(f"{tag}: 预算降级到第 3 级（束宽 1 收尾）")
    if not check_files:
        return errors, warnings, info
    for fn in SEED_FILES:
        if not os.path.isfile(os.path.join(sd, fn)):
            errors.append(f"{tag}: 缺 {fn}")
    cp = os.path.join(sd, "combats.jsonl")
    if os.path.isfile(cp) and _lines(cp) != (s.get("combats_true") or 0):
        errors.append(f"{tag}: combats.jsonl {_lines(cp)} 条，summary.combats_true {s.get('combats_true')}")
    mp = os.path.join(sd, "best_trajectory.macro.jsonl")
    if os.path.isfile(mp) and _last_kind(mp) != "end":
        errors.append(f"{tag}: 最终轨迹的局外轨迹没有尾记（不完整）")
    tr = s.get("trajectory_replay") or {}
    tp = os.path.join(sd, "best_trajectory.combat.jsonl")
    if os.path.isfile(tp) and "cached_used" in tr:
        n = (tr.get("cached_used") or 0) + (tr.get("resolved") or 0)
        if _lines(tp) != n:
            errors.append(f"{tag}: 最终轨迹战斗日志 {_lines(tp)} 条，重走时打了 {n} 场")
    if audit and os.path.isfile(os.path.join(sd, "layers.jsonl")):
        from ..search.audit import audit_seed   # 只读复用（不改 laplace.search）
        a = audit_seed(sd)
        info["audit"] = {k: a[k] for k in ("combat_rooms", "combat_rooms_without_combat", "map_move_no_room",
                                           "died_on_combat_entry", "trajectory_replay_ok", "clean")}
        if a["combat_rooms_without_combat"]:
            errors.append(f"{tag}: 进了战斗房却没开战 {a['combat_rooms_without_combat']} 次（战斗房 {a['combat_rooms']}，例 {a['bad_branches'][:3]}）")
        if a["map_move_no_room"]:
            errors.append(f"{tag}: 走进地图格直接回到地图 {a['map_move_no_room']} 次")
        if not a["trajectory_replay_ok"]:
            errors.append(f"{tag}: 最终轨迹重走与搜索时不一致")
    return errors, warnings, info


def batch_roots(roots):
    """直接调用 laplace.search.cli run 的 --out 目录（有 runs.jsonl 或 batch-summary.json，下面是 <模式>/<角色>/<种子>/）。"""
    out = []
    for r in roots:
        for dp, dns, fns in os.walk(r):
            dns[:] = sorted(d for d in dns if "poisoned" not in d and d not in ("gamelogs", "repro", "traj-host", "logs"))
            if ("runs.jsonl" in fns or "batch-summary.json" in fns) and any(d in ("Standard", "Dread") for d in dns):
                out.append(dp)
    return sorted(out)


def crashed_seeds(broot):
    """--out 目录的 runs.jsonl 里记了 crash 的（模式, 角色, 种子）→ 崩溃信息。"""
    bs = C.read_json(os.path.join(broot, "batch-summary.json"), {}) or {}
    out = {}
    for r in C.read_jsonl(os.path.join(broot, "runs.jsonl")):
        if r.get("crash"):
            out[(r.get("game_mode") or bs.get("mode") or "Standard", r.get("character"), r.get("seed"))] = r["crash"]
    return out


# ---------------------------------------------------------------- 驱动器：跑一个 attempt


def run_beam_attempt(adir, shard, jobs, procs, beam_workers=2, log=print):
    """每局一个 laplace.search.cli run 子进程；同时 max(1, procs // beam_workers) 局。返回保护层是否无差异。"""
    from ..host_client import guard
    from ..search.cli import load_catalog   # 只读复用：在保护层里起一个外壳导出静态目录

    beam_workers = max(1, min(beam_workers, procs))
    lanes = max(1, procs // beam_workers)
    pydir = os.path.join(C.REPO, "python")
    out_path = os.path.join(adir, "runs-beam.jsonl")
    os.makedirs(os.path.join(adir, "beam"), exist_ok=True)
    tripped = []

    def one(j):
        if tripped:
            return None   # 保护层已报差异：不再起新的局（没有记录，下次续跑时补）
        r = {k: j[k] for k in ("seed", "character", "policy", "mode", "ascension")}
        width = beam_width(j["policy"])
        rel = os.path.join("beam", j["seed"])
        sout = os.path.join(adir, rel)
        os.makedirs(sout, exist_ok=True)
        shutil.copyfile(os.path.join(adir, "catalog.json"), os.path.join(sout, "catalog.json"))
        cmd = [sys.executable, "-m", "laplace.search.cli", "run", "--out", sout, "--runs", f"{j['character']}:{j['seed']}",
               "--beam", str(width), "--workers", str(beam_workers), "--mode", j["mode"], "--ascension", str(j["ascension"])]
        mc = (j.get("extra") or {}).get("max_combats")
        if mc:
            cmd += ["--max-combats", str(int(mc))]
        t0 = time.time()
        with open(os.path.join(adir, f"cmd-{j['seed']}.log"), "ab") as lf:
            rc = _spawn(cmd, cwd=pydir, stdout=lf)
        r["rc"] = rc
        r["wall_s"] = round(time.time() - t0, 3)
        r["beam_dir"] = os.path.join(rel, j["mode"], j["character"], j["seed"])
        row = (C.read_jsonl(os.path.join(sout, "runs.jsonl")) or [{}])[-1]
        sd = os.path.join(adir, r["beam_dir"])
        s = C.read_json(os.path.join(sd, "summary.json"))
        if rc == GUARD_RC:
            tripped.append(j["seed"])
            r["guard_tripped"] = True
        if row.get("crash"):
            r["crash"] = row["crash"]
        elif s is None:
            r["error"] = f"没有 summary.json（exit {rc}）"
        elif rc != 0:
            r["error"] = f"exit {rc}"
        if s:
            r.update({"won": s.get("won"), "act": s.get("best_act"), "floor": s.get("best_floor"), "combats": s.get("combats_true"),
                      "total_combats_solved": s.get("total_combats_solved"), "cache_hits": s.get("cache_hits"),
                      "mismatch_combats": s.get("mismatch_combats"), "degrade_stage": s.get("degrade_stage"),
                      "task_errors": len(s.get("task_errors") or []), "beam_width": s.get("beam_width"),
                      "trajectory_replay_ok": (s.get("trajectory_replay") or {}).get("ok"),
                      "search_wall_s": round(((s.get("timing") or {}).get("wall_ms") or 0) / 1000, 1)})
        return r

    with guard.Guard(f"collect-beam {adir}") as g:
        load_catalog(adir)
        with concurrent.futures.ThreadPoolExecutor(lanes) as ex:
            # 一局跑完就写记录（不按提交次序等）：驱动器中途被杀时已完成的局不丢
            for fut in concurrent.futures.as_completed([ex.submit(one, j) for j in jobs]):
                r = fut.result()
                if r is None:
                    continue
                with open(out_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if tripped:
        log(f"[collect] 束搜索子进程的保护层报差异（种子 {tripped}），停止")
        return False
    return g.ok


# ---------------------------------------------------------------- 驱动器：记录、隔离


def beam_logs(sdir, ad, r):
    """一局在分片目录下的文件（相对分片目录）。"""
    if not r.get("beam_dir"):
        return []
    sd = os.path.join(sdir, ad, r["beam_dir"])
    return [os.path.join(ad, r["beam_dir"], fn) for fn in ("best_trajectory.macro.jsonl", "best_trajectory.combat.jsonl", "combats.jsonl")
            if os.path.isfile(os.path.join(sd, fn))]


def quarantine(sdir, recs):
    """失败局 / 没有记录的半截局的一局目录（<attempt>/beam/<种子>）整个挪进 poisoned/<attempt>/beam/。返回挪走的目录数。"""
    from .shard import attempt_dirs
    moved = 0
    for ad in attempt_dirs(sdir):
        bdir = os.path.join(sdir, ad, "beam")
        if not os.path.isdir(bdir):
            continue
        for seed in sorted(os.listdir(bdir)):
            owner = recs.get(seed)
            stale = owner is None or owner[0] != ad or C.run_status(owner[1]) == "failed"
            if not stale:
                continue
            dst_dir = os.path.join(sdir, "poisoned", ad, "beam")
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, seed)
            k = 1
            while os.path.exists(dst):
                dst = os.path.join(dst_dir, f"{seed}.{k}")
                k += 1
            shutil.move(os.path.join(bdir, seed), dst)
            moved += 1
    return moved
