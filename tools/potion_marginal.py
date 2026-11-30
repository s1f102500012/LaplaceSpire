#!/usr/bin/env python3
"""药水边际价值的批跑与汇总（只用 Python 3 标准库，用 python3 -I 运行，工程根目录下执行）。

子命令：
  run      调 sts2 potion-marginal 批跑一份语料（生产配置 + 首领策略 + 逐回合重解，几个束宽）。
           每个求解单独起一个进程（--only），带墙钟上限（默认 180 秒，超时杀掉、记为超时、跳过），
           每条结果立即追加到 <输出>.jsonl，重跑同一命令会跳过已有结果续跑。
           并发默认 2：每个求解占几百 MB 到数 GB 内存，并发 8 时与其它负载叠加曾把 24 GB 内存用满、
           整机重启；开跑前若空闲 + 非活跃内存低于 3 GB 会先等。
  summary  汇总一份或几份 potion-marginal 结果：按药水种类、按内核计价档位、按房间类型的边际价值分布，
           「全部禁用」相对正常的总差值，两类药水决策错误

定义（summary）：
  每个根、每瓶开战药水 p：
    允许时的最好   「正常」各束宽求解（有 --force 结果时加上「强制用 p」的求解）里，按（胜负，终局生命）取最好
    禁用时的最好   「禁用 p」各束宽求解里取最好
    边际价值       两者都胜时 = 允许时的最好终局生命 − 禁用时的最好终局生命（原始终局生命，不折算）
    救命           允许时胜、禁用时负；不进平均数，单独计数
    反常           允许时负、禁用时胜（搜索噪声）；单独计数
    都负           不计
    喝没喝         「正常」求解里（按 胜负、v2、终局生命 取最好的那次）开战那瓶 p 有没有用掉
  代价：内核计价（9 / 14 / 18，龙涎香、血药等按根取值），档位按计价值归。
  决策错误（按求解器的兑换率：边际价值 × 生命缩放 / 100 与代价比；终局首领代价按 0.5）：
    喝了但不值   正常求解喝了 p，且边际价值换算后 < 代价（救命不算）
    没喝但值得   正常求解没喝 p，且边际价值换算后 > 代价，或禁用它会输（救命）

用法：
  python3 -I tools/potion_marginal.py run --corpus corpus/community/scenarios -o target/metric/marginal/community.jsonl \\
      [--beams 96,64] [--force-beams 96] [--refine-turns 3] [--jobs 2] [--timeout 180] [--exclude 根名,...]
  python3 -I tools/potion_marginal.py summary target/metric/marginal/community.jsonl [...] [--json 汇总.json]
"""

import argparse
import concurrent.futures
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time

POL_DIR = "tools/policy-lab/policies"
TIER_NAMES = {9: "标准 9", 14: "较高 14", 18: "高 18"}


def free_gb():
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    except OSError:
        return None
    pages = 0
    for line in out.splitlines():
        if line.startswith(("Pages free", "Pages inactive")):
            pages += int(line.split(":")[1].strip().rstrip("."))
    return pages * 16384 / 1e9


def load_jsonl(path):
    recs = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    recs.append(json.loads(line))
    return recs


def cmd_run(a):
    base = [a.sts2, "potion-marginal", "--policy", f"{POL_DIR}/prod.json", "--boss-policy", f"{POL_DIR}/prod-boss.json",
            "--refine-turns", str(a.refine_turns)]
    exclude = set(a.exclude.split(",")) if a.exclude else set()
    files = sorted(f for f in os.listdir(a.corpus) if f.endswith(".json") and f[:-5] not in exclude)
    os.makedirs(os.path.dirname(a.output) or ".", exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="pm-", dir=os.path.dirname(a.output) or ".")
    recs = load_jsonl(a.output)
    roots = {r["root"]["name"]: r["root"] for r in recs if r["kind"] == "root"}
    done = {(r["name"], r["task"], r["beam"]) for r in recs if r["kind"] == "run"}
    lock = threading.Lock()

    def append(rec):
        with lock, open(a.output, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def solve(path, extra, out):
        cmd = [*base, path, *extra, "-o", out]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=a.timeout)
        except subprocess.TimeoutExpired:
            return None, "超时"
        if p.returncode != 0 or not os.path.exists(out):
            return None, (p.stderr.strip().splitlines() or ["?"])[-1]
        with open(out, encoding="utf-8") as f:
            return json.load(f), None

    # 1. 列药水（不求解）
    for i, fn in enumerate(files):
        name = fn[:-5]
        if name in roots:
            continue
        res, err = solve(os.path.join(a.corpus, fn), ["--list"], os.path.join(tmp, f"list-{i}.json"))
        root = res["roots"][0] if res else {"name": name, "error": err}
        root.pop("runs", None)
        roots[name] = root
        append({"kind": "root", "root": root})
    # 2. 任务
    beams = [int(x) for x in a.beams.split(",")]
    force_beams = {int(x) for x in a.force_beams.split(",")} if a.force_beams else set()
    tasks = []
    for fn in files:
        name = fn[:-5]
        root = roots[name]
        if root.get("error") or not root.get("potions"):
            continue
        for b in beams:
            ts = ["normal"] + [f"disable@{p['slot']}" for p in root["potions"]]
            if b in force_beams:
                ts += [f"force@{p['slot']}" for p in root["potions"]]
            if len(root["potions"]) > 1:
                ts.append("allDisabled")
            tasks += [(fn, name, t, b) for t in ts if (name, t, b) not in done]
    print(f"{len(roots)} 根，待跑 {len(tasks)} 个求解（已有 {len(done)}），并发 {a.jobs}，每个上限 {a.timeout} 秒", flush=True)
    while (g := free_gb()) is not None and g < a.min_free_gb:
        print(f"空闲 + 非活跃内存 {g:.1f} GB < {a.min_free_gb} GB，等 30 秒", flush=True)
        time.sleep(30)
    counter = [0]

    def one(item):
        fn, name, t, b = item
        out = os.path.join(tmp, f"{name}-{t.replace('@', '_')}-{b}.json")
        t0 = time.time()
        res, err = solve(os.path.join(a.corpus, fn), ["--only", t, "--beams", str(b)], out)
        run = res["roots"][0]["runs"][0] if res and res["roots"][0]["runs"] else None
        if run is None and err is None:
            err = "没有求解结果"
        append({"kind": "run", "name": name, "task": t, "beam": b, "run": run, "error": err,
                "wallSeconds": round(time.time() - t0, 1)})
        if os.path.exists(out):
            os.unlink(out)
        with lock:
            counter[0] += 1
            print(f"[{counter[0]}/{len(tasks)}] {name} {t} 束宽 {b}: "
                  + (err or f"{'胜' if run['won'] else '负'} 终局 {run['finalHp']} 节点 {run['nodesExpanded']}"), flush=True)

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(one, tasks))
    os.rmdir(tmp) if not os.listdir(tmp) else None
    return 0


def to_results(path):
    """把 run 写出的 JSONL 还原成 sts2 potion-marginal 的结果结构（roots[].runs）。"""
    recs = load_jsonl(path)
    roots = {}
    for r in recs:
        if r["kind"] == "root":
            roots[r["root"]["name"]] = dict(r["root"], runs=[])
    for r in recs:
        if r["kind"] != "run":
            continue
        root = roots[r["name"]]
        if r["run"] is not None:
            root["runs"].append(r["run"])
        else:
            variant, _, slot = r["task"].partition("@")
            root["runs"].append({"variant": variant, "slot": int(slot) if slot else None, "beam": r["beam"],
                                 "error": r["error"], "replayOk": False})
    return {"roots": list(roots.values())}


def best(runs, key):
    runs = [r for r in runs if not r.get("error") or r.get("replayOk")]
    return max(runs, key=key) if runs else None


def by_hp(r):
    return (r["won"], r["finalHp"], -len(r["consumedSlots"]))


def by_solver(r):
    return (r["won"], r["v2Centi"], r["finalHp"])


def tier(value):
    return TIER_NAMES.get(value, f"特殊（{value}）")


def quartiles(xs):
    if len(xs) < 2:
        return (xs[0], xs[0]) if xs else (None, None)
    q = statistics.quantiles(xs, n=4, method="inclusive")
    return q[0], q[2]


def dist(rows):
    vals = [r["marginal"] for r in rows if r["marginal"] is not None]
    saves = sum(r["save"] for r in rows)
    drank = sum(r["drank"] for r in rows)
    q1, q3 = quartiles(vals)
    return {
        "n": len(rows), "measured": len(vals), "saves": saves, "anomalies": sum(r["anomaly"] for r in rows),
        "drankRate": round(drank / len(rows), 2) if rows else None,
        "median": statistics.median(vals) if vals else None,
        "mean": round(statistics.fmean(vals), 2) if vals else None,
        "q1": q1, "q3": q3,
    }


def analyze(results):
    rows, totals, errors = [], [], []
    for res in results:
        for root in res["roots"]:
            if root.get("error"):
                errors.append((root["name"], root["error"]))
                continue
            runs = root["runs"]
            bad = [r for r in runs if r.get("error") and not r.get("replayOk")]
            if bad:
                errors.append((root["name"], bad[0]["error"]))
                continue
            normal = [r for r in runs if r["variant"] == "normal"]
            if not normal:
                continue
            nb_solver = best(normal, by_solver)
            nb_hp = best(normal, by_hp)
            scale = root["hpScalePercent"]
            for p in root["potions"]:
                allowed = normal + [r for r in runs if r["variant"] == "force" and r.get("slot") == p["slot"]]
                dis = [r for r in runs if r["variant"] == "disable" and r.get("slot") == p["slot"]]
                ab, db = best(allowed, by_hp), best(dis, by_hp)
                if ab is None or db is None:
                    continue
                marginal = save = anomaly = None
                if ab["won"] and db["won"]:
                    marginal = ab["finalHp"] - db["finalHp"]
                save = ab["won"] and not db["won"]
                anomaly = (not ab["won"]) and db["won"]
                drank = p["slot"] in nb_solver["consumedSlots"]
                cost = 0.5 if root["runEnding"] else p["value"]
                worth = None if marginal is None else marginal * scale / 100
                rows.append({
                    "root": root["name"], "room": root["roomType"], "act": root["actIndex"], "slot": p["slot"],
                    "potion": p["id"], "value": p["value"], "tier": tier(p["value"]), "scale": scale,
                    "runEnding": root["runEnding"], "marginal": marginal, "save": bool(save),
                    "anomaly": bool(anomaly), "drank": drank, "cost": cost, "worth": worth,
                    "allowedVariant": ab["variant"], "allowedBeam": ab["beam"], "disabledBeam": db["beam"],
                    "usedInAllowed": p["slot"] in ab.get("consumedSlots", []),
                    "wastedDrink": bool(drank and not save and worth is not None and worth < cost),
                    "missedDrink": bool((not drank) and (save or (worth is not None and worth > cost))),
                })
            alld = [r for r in runs if r["variant"] == "allDisabled"]
            if len(root["potions"]) == 1:
                alld = [r for r in runs if r["variant"] == "disable"]
            adb = best(alld, by_hp)
            if adb is not None and nb_hp is not None:
                totals.append({"root": root["name"], "room": root["roomType"], "potions": len(root["potions"]),
                               "valueSum": sum(p["value"] for p in root["potions"]),
                               "delta": nb_hp["finalHp"] - adb["finalHp"] if nb_hp["won"] and adb["won"] else None,
                               "save": nb_hp["won"] and not adb["won"],
                               "anomaly": (not nb_hp["won"]) and adb["won"]})
    return rows, totals, errors


def fmt(d):
    f = lambda x: "-" if x is None else (f"{x:g}" if isinstance(x, (int, float)) else str(x))  # noqa: E731
    return (f"{d['n']} | {f(d['drankRate'])} | {f(d['median'])} | {f(d['mean'])} | {f(d['q1'])}–{f(d['q3'])} | "
            f"{d['saves']} | {d['anomalies']}")


def cmd_summary(a):
    results = []
    for path in a.results:
        if path.endswith(".jsonl"):
            results.append(to_results(path))
        else:
            with open(path, encoding="utf-8") as f:
                results.append(json.load(f))
    rows, totals, errors = analyze(results)
    out = {"inputs": a.results, "errors": errors}
    head = "| 分组 | 样本 | 正常求解喝了的比例 | 中位数 | 均值 | 四分位 | 救命 | 反常 |\n|---|---|---|---|---|---|---|---|"
    print(f"样本 {len(rows)} 瓶（{len({r['root'] for r in rows})} 根）；出错的根 {len(errors)}：")
    for n, e in errors:
        print(f"  {n}: {e}")

    print("\n## 按内核计价档位\n" + head)
    out["byTier"] = {}
    for t in sorted({r["tier"] for r in rows}, key=lambda t: (len(t), t)):
        d = dist([r for r in rows if r["tier"] == t])
        out["byTier"][t] = d
        print(f"| {t} | {fmt(d)} |")

    print("\n## 按内核计价档位（只看「允许时的最好」那条路线确实用了这瓶）\n" + head)
    out["byTierUsed"] = {}
    for t in sorted({r["tier"] for r in rows}, key=lambda t: (len(t), t)):
        sub = [r for r in rows if r["tier"] == t and r["usedInAllowed"]]
        if sub:
            d = dist(sub)
            out["byTierUsed"][t] = d
            print(f"| {t} | {fmt(d)} |")

    print("\n## 按房间类型 × 档位\n" + head)
    out["byRoomTier"] = {}
    for room in ("Monster", "Elite", "Boss"):
        sub = [r for r in rows if r["room"] == room]
        if not sub:
            continue
        d = dist(sub)
        out["byRoomTier"][room] = {"all": d}
        print(f"| {room} 全部 | {fmt(d)} |")
        for t in sorted({r["tier"] for r in sub}, key=lambda t: (len(t), t)):
            d = dist([r for r in sub if r["tier"] == t])
            out["byRoomTier"][room][t] = d
            print(f"| {room} {t} | {fmt(d)} |")

    print(f"\n## 按药水种类（样本 ≥ {a.min_n}）\n" + head.replace("| 分组 |", "| 药水（计价） |"))
    out["byPotion"] = {}
    kinds = sorted({r["potion"] for r in rows})
    for k in sorted(kinds, key=lambda k: -len([r for r in rows if r["potion"] == k])):
        sub = [r for r in rows if r["potion"] == k]
        d = dist(sub)
        d["values"] = sorted({r["value"] for r in sub})
        out["byPotion"][k] = d
        if len(sub) >= a.min_n:
            print(f"| {k}（{'/'.join(map(str, d['values']))}） | {fmt(d)} |")
    small = [k for k in kinds if len([r for r in rows if r["potion"] == k]) < a.min_n]
    print(f"样本不足 {a.min_n} 的种类 {len(small)} 个: {', '.join(small)}")

    print("\n## 全部禁用 相对 正常（原始终局生命差；单瓶的根用「禁用这瓶」）")
    ds = [t["delta"] for t in totals if t["delta"] is not None]
    q1, q3 = quartiles(ds) if ds else (None, None)
    out["allDisabled"] = {"roots": len(totals), "measured": len(ds), "saves": sum(t["save"] for t in totals),
                          "anomalies": sum(t["anomaly"] for t in totals),
                          "median": statistics.median(ds) if ds else None,
                          "mean": round(statistics.fmean(ds), 2) if ds else None, "q1": q1, "q3": q3,
                          "sum": sum(ds), "valueSum": sum(t["valueSum"] for t in totals if t["delta"] is not None)}
    print(json.dumps(out["allDisabled"], ensure_ascii=False))
    for room in ("Monster", "Elite", "Boss"):
        sub = [t["delta"] for t in totals if t["room"] == room and t["delta"] is not None]
        if sub:
            print(f"  {room}: {len(sub)} 根，中位数 {statistics.median(sub)}，均值 {statistics.fmean(sub):.2f}，"
                  f"救命 {sum(t['save'] for t in totals if t['room'] == room)}")

    print("\n## 档位假设：高 18 / 标准 9 的比值")
    t9 = [r["marginal"] for r in rows if r["value"] == 9 and r["marginal"] is not None]
    t18 = [r["marginal"] for r in rows if r["value"] == 18 and r["marginal"] is not None]
    if t9 and t18:
        out["ratio18to9"] = {"median": (statistics.median(t18), statistics.median(t9)),
                             "mean": (round(statistics.fmean(t18), 2), round(statistics.fmean(t9), 2))}
        print(f"中位数 {statistics.median(t18)} / {statistics.median(t9)}，均值 {statistics.fmean(t18):.2f} / {statistics.fmean(t9):.2f}")
    print("（只看非首领：）")
    t9n = [r["marginal"] for r in rows if r["value"] == 9 and r["marginal"] is not None and r["room"] != "Boss"]
    t18n = [r["marginal"] for r in rows if r["value"] == 18 and r["marginal"] is not None and r["room"] != "Boss"]
    if t9n and t18n:
        print(f"中位数 {statistics.median(t18n)} / {statistics.median(t9n)}，均值 {statistics.fmean(t18n):.2f} / {statistics.fmean(t9n):.2f}"
              f"（样本 {len(t18n)} / {len(t9n)}）")

    print("\n## 两类决策错误（按求解器兑换率）")
    wasted = [r for r in rows if r["wastedDrink"]]
    missed = [r for r in rows if r["missedDrink"]]
    drank = [r for r in rows if r["drank"]]
    out["decisionErrors"] = {"drank": len(drank), "notDrank": len(rows) - len(drank),
                             "wastedDrink": len(wasted), "missedDrink": len(missed),
                             "missedBySave": sum(r["save"] for r in missed)}
    print(json.dumps(out["decisionErrors"], ensure_ascii=False))
    for label, sub in (("喝了但不值", wasted), ("没喝但值得", missed)):
        print(f"{label}：")
        for r in sorted(sub, key=lambda r: (r["root"], r["slot"])):
            print(f"  {r['root']} 栏位 {r['slot']} {r['potion']}（代价 {r['cost']}）边际 {r['marginal']}"
                  f"{'（救命）' if r['save'] else ''} 换算 {r['worth']}  允许时取自 {r['allowedVariant']}@{r['allowedBeam']}")
    out["rows"] = rows
    out["totals"] = totals
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"\n已写入 {a.json}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--sts2", default="target/release/sts2")
    r.add_argument("--corpus", required=True)
    r.add_argument("-o", "--output", required=True, help="结果 JSONL（逐条追加，可续跑）")
    r.add_argument("--beams", default="96,64")
    r.add_argument("--force-beams", default="", help="在这些束宽上另跑「强制用这瓶」，逗号分隔")
    r.add_argument("--refine-turns", type=int, default=3)
    r.add_argument("--jobs", type=int, default=2,
                   help="同时求解数，默认 2（每个求解内存占用大，并发过多曾把整机内存跑满）")
    r.add_argument("--timeout", type=int, default=180, help="每个求解的墙钟上限（秒），超时记为超时、跳过")
    r.add_argument("--min-free-gb", type=float, default=3.0, help="开跑前要求的空闲 + 非活跃内存")
    r.add_argument("--exclude", default="", help="不跑的根名，逗号分隔")
    s = sub.add_parser("summary")
    s.add_argument("results", nargs="+")
    s.add_argument("--min-n", type=int, default=3)
    s.add_argument("--json")
    a = ap.parse_args()
    return {"run": cmd_run, "summary": cmd_summary}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
