#!/usr/bin/env python3
"""濒死局构造：从生产配置能赢的守门语料宿主根出发，压低玩家开战时的当前生命，找出「常规搜索输、
但更强的搜索能赢」的根（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

人为构造：只改玩家当前生命（不动最大生命），生命以外的状态一律不变；不是真实局面。
文档见 docs/NEAR-DEATH-SET-2026-12-01.md。

改生命动的字段（tools/near_death.py set_hp）：
  player.currentHp 与 creatures[] 里 isPlayer 的那条的 currentHp（内核导入两处分别读，
  sts2-kernel/src/snapshot.rs；原根里两处一致，改后也保持一致）。
  不动 maxHp / cumulativeHpLost / damageHistory（它们记的是本场战斗里已经发生的事，开战根都在第 1 回合）。
  红颅骨（RELIC.RED_SKULL）：原游戏进房间时生命 ≤ 一半就给 3 层力量并置 _strengthApplied；根是进房间之后导出的，
  所以新生命 ≤ 一半且原根未施加时，这里补上：玩家力量 +3（没有就新加一条）、_strengthApplied 置真。
  其它与开战时生命有关的效果没有处理（局限，见文档）。

子命令：
  make    --root R --hp N -o DIR       写出 DIR/<根名>-hp<N>.json（根旁 .policy.json 一并带上）
  search  --set debug|holdout --work DIR
          对该集里 prod-r0 赢的根：先在原生命与 1 上探「关救援的生产配置」(norescue)，再二分找由赢转输的临界生命，
          在临界值减 1 与临界值的 90% / 75% / 60% 取候选（低于临界值、去重），候选上再探 norescue（不单调时会赢，丢弃）；
          对 norescue 输的候选跑 rescue（生产配置，救援默认开）→ prod2m（200 万节点）→ prod2m-r3（再加重解 3 回合；
          prod2m 已赢时不跑，因为 r3 的主求解与 prod2m 逐字相同、重解只在严格更好时换路线，必然也赢）。
          每次求解逐条落盘到 DIR/probes.jsonl，可续跑。
  report  --set debug|holdout --work DIR [-o 清单.json] [--aggregate-only]
          汇总并写清单（--aggregate-only 只打印合计，用于保留集）。
  regen   --manifest 清单.json -o DIR     按清单从宿主根重新生成根文件并核对 sha256。
"""

import argparse
import concurrent.futures
import copy
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import batch_bench as bb  # noqa: E402

POL = "tools/policy-lab/policies"
CONFIGS = {
    "norescue": ["--policy", f"{POL}/prod-norescue.json", "--boss-policy", f"{POL}/prod-boss-norescue.json", "--dop", "1"],
    "rescue": [*bb.PROD_ARGS, "--dop", "1"],
    "prod2m": [*bb.PROD_ARGS, "--dop", "1", "--nodes", "2000000"],
    "prod2m-r3": [*bb.PROD_ARGS, "--dop", "1", "--nodes", "2000000", "--refine-turns", "3"],
}
TIMEOUT = {"norescue": 600, "rescue": 600, "prod2m": 1200, "prod2m-r3": 2400}
FRACTIONS = (0.9, 0.75, 0.6)
RED_SKULL_FIELD = "RedSkull._strengthApplied"


# ---------- 改生命 ----------

def set_hp(state, hp):
    """返回改好的新根（深拷贝）与说明。"""
    s = copy.deepcopy(state)
    pl = s["player"]
    pcs = [c for c in s["creatures"] if c.get("isPlayer")]
    if len(pcs) != 1:
        raise ValueError(f"玩家生物条数 {len(pcs)} ≠ 1")
    pc = pcs[0]
    if pc["currentHp"] != pl["currentHp"] or pc["maxHp"] != pl["maxHp"]:
        raise ValueError("原根 player 与玩家生物的生命不一致")
    if not 1 <= hp <= pl["maxHp"]:
        raise ValueError(f"生命 {hp} 不在 1..{pl['maxHp']}")
    notes = []
    old = pl["currentHp"]
    pl["currentHp"] = hp
    pc["currentHp"] = hp
    for r in s.get("relics", []):
        if r.get("relicId") != "RELIC.RED_SKULL":
            continue
        f = r.setdefault("privateFields", {}).get(RED_SKULL_FIELD)
        applied = bool(f and f.get("boolValue"))
        if hp * 2 <= pl["maxHp"] and not applied:
            st = next((p for p in pc["powers"] if p["powerId"] == "POWER.STRENGTH_POWER"), None)
            if st:
                st["amount"] += 3
            else:
                pc["powers"].append({"powerId": "POWER.STRENGTH_POWER", "amount": 3, "amountOnTurnStart": 0,
                                     "skipNextDurationTick": False, "applierCreatureHandle": pc["handle"],
                                     "privateFields": {}})
            r["privateFields"][RED_SKULL_FIELD] = {"kind": "Bool", "boolValue": True}
            notes.append("红颅骨：补力量 +3")
        elif hp * 2 > pl["maxHp"] and applied and old * 2 <= pl["maxHp"]:
            raise ValueError("红颅骨已施加且新生命高于一半，未处理（只往低改生命）")
    return s, notes


def root_name(base, hp):
    return f"{base}-hp{hp}"


def dumps_root(state):
    return json.dumps(state, ensure_ascii=False)


def write_root(src_path, hp, out_dir):
    base = os.path.basename(src_path)[:-5]
    with open(src_path, encoding="utf-8") as f:
        st = json.load(f)
    new, notes = set_hp(st, hp)
    os.makedirs(out_dir, exist_ok=True)
    name = root_name(base, hp)
    path = os.path.join(out_dir, name + ".json")
    text = dumps_root(new)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    pp = src_path[:-5] + ".policy.json"
    if os.path.exists(pp):
        with open(pp, encoding="utf-8") as f:
            pol = f.read()
        with open(os.path.join(out_dir, name + ".policy.json"), "w", encoding="utf-8") as f:
            f.write(pol)
    return path, hashlib.sha256(text.encode("utf-8")).hexdigest(), notes


# ---------- 求解 ----------

class Runner:
    def __init__(self, a, work):
        self.a = a
        self.work = work
        self.roots_dir = os.path.join(work, "roots")
        self.tmp = os.path.join(work, "tmp")
        os.makedirs(self.roots_dir, exist_ok=True)
        os.makedirs(self.tmp, exist_ok=True)
        self.jl = os.path.join(work, "probes.jsonl")
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.cache = {}
        if os.path.exists(self.jl):
            with open(self.jl, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        self.cache[(r["config"], r["base"], r["hp"])] = r

    def probe(self, cfg, src_path, hp):
        base = os.path.basename(src_path)[:-5]
        key = (cfg, base, hp)
        if key in self.cache:
            return self.cache[key]
        if self.stop.is_set():
            raise RuntimeError("已停止")
        path, sha, notes = write_root(src_path, hp, self.roots_dir)
        name = root_name(base, hp)
        extra = None
        pp = path[:-5] + ".policy.json"
        if os.path.exists(pp):
            with open(pp, encoding="utf-8") as f:
                extra = json.load(f)
        tag = f"{cfg}--{name}"
        out = os.path.join(self.tmp, tag + ".json")
        cmd = [self.a.sts2, "bench", path, *bb.with_root_policy(CONFIGS[cfg], extra, self.tmp, tag), "-o", out]
        if os.path.exists(bb.TIME_BIN):
            cmd = [bb.TIME_BIN, "-l", *cmd]
        bb.wait_memory(self.a.min_free_gb)
        t0 = time.time()
        rec = {"config": cfg, "base": base, "hp": hp, "sha256": sha}
        p = None
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT[cfg])
            if os.path.exists(out):
                with open(out, encoding="utf-8") as f:
                    r = json.load(f)["roots"][0]
                os.unlink(out)
                if r.get("startHp") != hp:
                    rec["error"] = f"内核读到的开战生命 {r.get('startHp')} ≠ {hp}"
                else:
                    rec.update(won=r["won"], finalHp=r["finalHp"], startHp=r["startHp"], maxHp=r["startMaxHp"],
                               nodes=r["nodesExpanded"], v2=r["metricV2"]["adjustedCenti"],
                               termination=r["termination"], replayOk=r["replay"]["ok"])
            else:
                rec["error"] = (bb.strip_time(p.stderr).strip().splitlines() or ["?"])[-1]
        except subprocess.TimeoutExpired:
            rec["error"] = f"超时（墙钟 {TIMEOUT[cfg]} 秒）"
            rec["timeout"] = True
        if notes:
            rec["notes"] = notes
        rec["wallSeconds"] = round(time.time() - t0, 1)
        rss = bb.max_rss_mb(p.stderr) if p is not None else None
        if rss is not None:
            rec["maxRssMb"] = rss
            if rss > self.a.max_rss_gb * 1024:
                print(f"!!! {cfg} {name}: 峰值常驻内存 {rss} MB 超过 {self.a.max_rss_gb} GB，停止", flush=True)
                self.stop.set()
        with self.lock:
            with open(self.jl, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.cache[key] = rec
        if not self.a.quiet:
            msg = rec.get("error") or f"{'胜' if rec['won'] else '负'} 终局 {rec['finalHp']} 节点 {rec['nodes']}"
            print(f"  {cfg:9s} {name}: {msg}（{rec['wallSeconds']:.0f} s）", flush=True)
        return rec


def won(rec):
    """True / False；出错（含超时）返回 None。"""
    return None if rec.get("error") else rec["won"]


def candidates_of(crit):
    """临界值减 1（二分里已探过、关救援输）与临界值的 90% / 75% / 60%（向下取整、低于临界值、去重）。"""
    out = [crit - 1] if crit > 1 else []
    for fr in FRACTIONS:
        h = max(1, math.floor(crit * fr))
        if h < crit and h not in out:
            out.append(h)
    return out


def search_root(run, src_path, h0):
    """一根的完整流程，返回汇总（只由 probes 决定，可重复调用）。"""
    base = os.path.basename(src_path)[:-5]
    res = {"base": base, "h0": h0}
    top = run.probe("norescue", src_path, h0)
    if won(top) is None:
        res["status"] = "原生命出错"
        return res
    if not won(top):
        res["status"] = "原生命关救援即输"
        res["crit"] = None
        cands = [h0]
    else:
        bot = run.probe("norescue", src_path, 1)
        if won(bot) is None:
            res["status"] = "生命 1 出错"
            return res
        if won(bot):
            res["status"] = "生命 1 仍赢"
            return res
        lo, hi = 1, h0  # lo 输、hi 赢
        while hi - lo > 1:
            mid = (lo + hi) // 2
            w = won(run.probe("norescue", src_path, mid))
            if w is None:
                res["status"] = f"二分出错（生命 {mid}）"
                return res
            if w:
                hi = mid
            else:
                lo = mid
        res["crit"] = hi  # hi 赢、hi-1 输
        res["status"] = "找到临界"
        cands = candidates_of(hi)
    res["candidates"] = []
    for h in cands:
        c = {"hp": h}
        nr = run.probe("norescue", src_path, h)
        c["norescue"] = won(nr)
        if c["norescue"] is not False:
            c["skip"] = "关救援不输" if c["norescue"] else "关救援出错"
            res["candidates"].append(c)
            continue
        c["rescue"] = won(run.probe("rescue", src_path, h))
        c["prod2m"] = won(run.probe("prod2m", src_path, h))
        if c["prod2m"]:
            c["prod2m-r3"] = "implied"
        else:
            c["prod2m-r3"] = won(run.probe("prod2m-r3", src_path, h))
        res["candidates"].append(c)
    return res


def load_set(a):
    with open(a.split, encoding="utf-8") as f:
        split = json.load(f)
    with open(a.r0, encoding="utf-8") as f:
        r0 = {r["name"]: r for r in json.load(f)["roots"]}
    names = [n for n in split["sets"][a.set] if n in r0 and not r0[n].get("error") and r0[n]["won"]]
    return split, r0, names


def cmd_search(a):
    split, r0, names = load_set(a)
    if a.only:
        names = [n for n in names if n in set(a.only.split(","))]
    if a.limit:
        names = names[: a.limit]
    run = Runner(a, a.work)
    print(f"集合 {a.set}：prod-r0 赢 {len(names)} 根，并发 {a.jobs}", flush=True)
    results = {}

    def one(n):
        try:
            results[n] = search_root(run, os.path.join(a.host_roots, n + ".json"), r0[n]["startHp"])
        except RuntimeError:
            return
        if not a.quiet:
            r = results[n]
            print(f"[{len(results)}/{len(names)}] {n}: {r['status']} 临界 {r.get('crit')} 候选 "
                  f"{[(c['hp'], c.get('skip') or ''.join('胜' if c.get(k) not in (False, None) else '负' for k in ('rescue', 'prod2m', 'prod2m-r3'))) for c in r.get('candidates', [])]}",
                  flush=True)

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(one, names))
    if run.stop.is_set():
        print("有求解峰值常驻内存超限，提前停止（结果已落盘，可续跑）", flush=True)
        return 3
    return 0


# ---------- 汇总 ----------

def build(a):
    split, r0, names = load_set(a)
    run = Runner(a, a.work)
    real_probe = run.probe

    def cached(cfg, src_path, hp):
        k = (cfg, os.path.basename(src_path)[:-5], hp)
        if k not in run.cache:
            raise KeyError(k)
        return run.cache[k]

    run.probe = cached
    rows, roots = [], []
    for n in names:
        src = os.path.join(a.host_roots, n + ".json")
        try:
            res = search_root(run, src, r0[n]["startHp"])
        except KeyError:
            res = {"base": n, "h0": r0[n]["startHp"], "status": "未跑完"}
        with open(src, encoding="utf-8") as f:
            room = json.load(f)["roomType"]
        res["roomType"] = room
        res["group"] = split["groups"].get(n)
        res["probes"] = sorted((hp, won(rec)) for (cfg, b, hp), rec in run.cache.items() if cfg == "norescue" and b == n)
        rows.append(res)
        for c in res.get("candidates", []):
            if c.get("skip"):
                continue
            ent = {"name": root_name(n, c["hp"]), "base": n, "set": a.set, "group": res["group"], "roomType": room,
                   "origHp": res["h0"], "hp": c["hp"], "maxHp": None, "critHp": res.get("crit"),
                   "fromOrigLost": res.get("crit") is None, "configs": {}}
            for cfg in CONFIGS:
                rec = run.cache.get((cfg, n, c["hp"]))
                if rec is None:
                    ent["configs"][cfg] = {"won": "implied" if c.get(cfg) == "implied" else None}
                    continue
                ent["sha256"] = rec["sha256"]
                ent["maxHp"] = rec.get("maxHp", ent["maxHp"])
                ent["configs"][cfg] = {k: rec.get(k) for k in ("won", "finalHp", "nodes", "v2", "termination", "error", "maxRssMb") if rec.get(k) is not None}
                if rec.get("notes"):
                    ent["notes"] = rec["notes"]
            strong = [ent["configs"][k].get("won") for k in ("rescue", "prod2m", "prod2m-r3")]
            ent["winnable"] = any(w is True or w == "implied" for w in strong)
            ent["rescued"] = ent["configs"]["rescue"].get("won") is True
            roots.append(ent)
    run.probe = real_probe
    return rows, roots


def pct(x, y):
    return f"{x}/{y}（{100 * x / y:.0f}%）" if y else f"{x}/0"


def cmd_report(a):
    rows, roots = build(a)
    from collections import Counter
    st = Counter(r["status"] for r in rows)
    win = [r for r in roots if r["winnable"]]
    print(f"集合 {a.set}：探了 {len(rows)} 根；状态 {dict(st)}")
    print(f"候选（关救援输）{len(roots)} 根，其中「确实能赢」{len(win)} 根，救援救活 {pct(sum(r['rescued'] for r in win), len(win))}")
    if a.aggregate_only:
        for r in rows:
            r.pop("probes", None)
        if a.output:
            write_manifest(a, rows, roots, aggregate=True)
        return 0
    for room in ("Monster", "Elite", "Boss"):
        w = [r for r in win if r["roomType"] == room]
        print(f"  {room}: 能赢 {len(w)}，救援救活 {pct(sum(r['rescued'] for r in w), len(w))}")
    print("救援没救活但更强配置能赢：")
    for r in win:
        if not r["rescued"]:
            c = r["configs"]
            print(f"  {r['name']} {r['roomType']} 生命 {r['hp']}/{r['maxHp']}（原 {r['origHp']}，临界 {r['critHp']}） "
                  f"prod2m {c['prod2m'].get('won')} r3 {c['prod2m-r3'].get('won')}")
    mono = [r for r in rows if r.get("probes")]
    nonmono = []
    for r in mono:
        pr = [(h, w) for h, w in r["probes"] if w is not None]
        bad = any(w1 and not w2 for (h1, w1) in pr for (h2, w2) in pr if h2 > h1)
        if bad:
            nonmono.append(r["base"])
    print(f"关救援胜负对生命不单调（探过的点里出现低生命赢、高生命输）：{len(nonmono)}/{len(mono)} 根 {nonmono}")
    if a.output:
        write_manifest(a, rows, roots, aggregate=False, nonmono=nonmono)
    return 0


def write_manifest(a, rows, roots, aggregate, nonmono=None):
    win = [r for r in roots if r["winnable"]]
    out = {
        "schemaVersion": 1,
        "note": "人为压低玩家开战当前生命构造的根，不是真实局面；生成见 docs/NEAR-DEATH-SET-2026-12-01.md",
        "set": a.set,
        "source": {"hostRoots": "target/gk/hostroots（tools/batch_bench.py prepare-host --host-requests corpus/gatekeeper/host-requests）",
                   "split": "corpus/gatekeeper/split.json", "r0": "target/gk/full/prod-r0.json（prod-r0 赢的根才探）"},
        "configs": {k: " ".join(v) for k, v in CONFIGS.items()},
        "fractions": list(FRACTIONS),
        "summary": {"rootsProbed": len(rows), "candidates": len(roots), "winnable": len(win),
                    "rescued": sum(r["rescued"] for r in win)},
    }
    if aggregate:
        out["summary"]["byStatus"] = {}
        for r in rows:
            out["summary"]["byStatus"][r["status"]] = out["summary"]["byStatus"].get(r["status"], 0) + 1
        out["roots"] = [{k: r[k] for k in ("name", "base", "group", "hp", "sha256") if k in r} | {"winnable": r["winnable"]} for r in roots]
    else:
        out["nonMonotoneBases"] = nonmono
        out["probed"] = [{k: r.get(k) for k in ("base", "group", "roomType", "h0", "status", "crit", "probes")} for r in rows]
        out["roots"] = roots
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"已写 {a.output}")


def cmd_make(a):
    path, sha, notes = write_root(a.root, a.hp, a.output)
    print(path, sha, *notes)
    return 0


def cmd_regen(a):
    with open(a.manifest, encoding="utf-8") as f:
        m = json.load(f)
    bad = 0
    for r in m["roots"]:
        if a.winnable_only and not r.get("winnable"):
            continue
        path, sha, _ = write_root(os.path.join(a.host_roots, r["base"] + ".json"), r["hp"], a.output)
        if r.get("sha256") and sha != r["sha256"]:
            print(f"sha256 不符：{path}")
            bad += 1
    print(f"已写到 {a.output}，sha256 不符 {bad}")
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("--root", required=True)
    m.add_argument("--hp", type=int, required=True)
    m.add_argument("-o", "--output", required=True)
    for name in ("search", "report"):
        s = sub.add_parser(name)
        s.add_argument("--set", required=True, choices=["debug", "holdout"])
        s.add_argument("--work", required=True)
        s.add_argument("--host-roots", default="target/gk/hostroots")
        s.add_argument("--split", default="corpus/gatekeeper/split.json")
        s.add_argument("--r0", default="target/gk/full/prod-r0.json")
        s.add_argument("--sts2", default="target/release/sts2")
        s.add_argument("--min-free-gb", type=float, default=3.0)
        s.add_argument("--max-rss-gb", type=float, default=4.0)
        s.add_argument("--quiet", action="store_true")
        if name == "search":
            s.add_argument("--jobs", type=int, default=2)
            s.add_argument("--only")
            s.add_argument("--limit", type=int)
        else:
            s.add_argument("-o", "--output")
            s.add_argument("--aggregate-only", action="store_true")
    g = sub.add_parser("regen")
    g.add_argument("--manifest", required=True)
    g.add_argument("--host-roots", default="target/gk/hostroots")
    g.add_argument("--winnable-only", action="store_true")
    g.add_argument("-o", "--output", required=True)
    a = ap.parse_args()
    if getattr(a, "jobs", 1) > 2:
        a.jobs = 2
    return {"make": cmd_make, "search": cmd_search, "report": cmd_report, "regen": cmd_regen}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
