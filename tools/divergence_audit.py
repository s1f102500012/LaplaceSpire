#!/usr/bin/env python3
"""关键分歧步审计的批量脚本（只用 Python 3 标准库，用 python3 -I 运行，工程根目录下执行）。

子命令：
  bench    按固定的一组配置批跑语料（全部不限时），结果写到 <工作目录>/bench/<配置名>.json。
           生产配置 prod 按房间类型分两次跑（首领 maxTurns 40，其余 28），再并成一份结果。
  refbase  写一份空的参照表骨架，供 tools/reference.py merge 当 --reference 用（不碰入库的参照）。
  audit    对某份 bench 结果里「相对参照有遗憾」的根逐个跑 sts2 audit-divergence，
           结果写到 <工作目录>/<组名>/<根>.json，并发跑。
  table    各配置成绩表与相对参照的遗憾。
  summary  汇总 audit 结果：分歧位置、曲线形状、归类，打印并写 JSON。

用法：
  python3 -I tools/divergence_audit.py bench [--sts2 BIN] [--only 名字,...] [--jobs N]
  python3 -I tools/divergence_audit.py refbase -o target/audit/refbase.json
  python3 -I tools/divergence_audit.py audit --bench target/audit/bench/prod.json --policy prod \\
      --reference target/audit/reference-provisional.json --group prod [--no-refine]
  python3 -I tools/divergence_audit.py summary --group prod
"""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time

SCEN_DIR = "corpus/community/scenarios"
POL_DIR = "tools/policy-lab/policies"
NODES_2M = "2000000"

# 名字 → (策略文件或 None, 额外参数)。prod 特殊处理（按房间类型分文件）。
CONFIGS = {
    "prod": ("PROD", []),
    "w30": (None, ["--beam", "30", "--nodes", NODES_2M]),
    "w60": (None, ["--beam", "60", "--nodes", NODES_2M]),
    "w120": (None, ["--beam", "120", "--nodes", NODES_2M]),
    "w240": (None, ["--beam", "240", "--nodes", NODES_2M]),
    "w480": (None, ["--beam", "480", "--nodes", NODES_2M]),
    "ad60": ("pf-adaptive.json", ["--beam", "60", "--nodes", NODES_2M]),
    "ad90": ("pf-adaptive.json", ["--beam", "90", "--nodes", NODES_2M]),
    "ad120": ("pf-adaptive.json", ["--beam", "120", "--nodes", NODES_2M]),
    "pf30-120-480": ("pf-w30-120-480.json", ["--nodes", NODES_2M]),
    "pf10-30-120": ("pf-w10-30-120.json", ["--nodes", NODES_2M]),
}

# 审计用的被审策略：名字 → (非首领策略参数, 首领策略参数)
AUDIT_POLICIES = {
    "prod": (["--policy", f"{POL_DIR}/prod.json"], ["--policy", f"{POL_DIR}/prod-boss.json"]),
    "w60": (["--beam", "60", "--nodes", NODES_2M], ["--beam", "60", "--nodes", NODES_2M]),
    "w120": (["--beam", "120", "--nodes", NODES_2M], ["--beam", "120", "--nodes", NODES_2M]),
    "w240": (["--beam", "240", "--nodes", NODES_2M], ["--beam", "240", "--nodes", NODES_2M]),
    "w480": (["--beam", "480", "--nodes", NODES_2M], ["--beam", "480", "--nodes", NODES_2M]),
}


def scenario_files():
    return sorted(os.path.join(SCEN_DIR, f) for f in os.listdir(SCEN_DIR) if f.endswith(".json"))


def is_boss(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("roomType") == "Boss"


def run(cmd, log_path):
    t = time.time()
    with open(log_path, "w", encoding="utf-8") as log:
        p = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)
    return p.returncode, time.time() - t


def summary_of(roots):
    s = {"roots": len(roots), "won": 0, "lost": 0, "errors": 0, "hpLostTotal": 0, "nodesTotal": 0,
         "elapsedMsTotal": 0, "adjustedFinalHpTotal": 0, "replayIssues": 0}
    for r in roots:
        if r.get("error"):
            s["errors"] += 1
            continue
        s["won" if r["won"] else "lost"] += 1
        s["hpLostTotal"] += r["hpLost"]
        s["nodesTotal"] += r["nodesExpanded"]
        s["elapsedMsTotal"] += r["elapsedMs"]
        s["adjustedFinalHpTotal"] += r["adjustedFinalHp"]
        s["replayIssues"] += 0 if r["replay"]["ok"] else 1
    return s


def bench_one(sts2, name, work):
    pol, extra = CONFIGS[name]
    out = os.path.join(work, "bench", f"{name}.json")
    files = scenario_files()
    if pol != "PROD":
        cmd = [sts2, "bench", *files, *extra, "-o", out]
        if pol:
            cmd += ["--policy", os.path.join(POL_DIR, pol)]
        rc, dt = run(cmd, out + ".log")
        return name, rc, dt
    boss = [f for f in files if is_boss(f)]
    other = [f for f in files if not is_boss(f)]
    parts = []
    total = 0.0
    for tag, fs, pf in (("boss", boss, "prod-boss.json"), ("other", other, "prod.json")):
        po = os.path.join(work, "bench", f"prod-{tag}.json")
        rc, dt = run([sts2, "bench", *fs, "--policy", os.path.join(POL_DIR, pf), "-o", po], po + ".log")
        total += dt
        with open(po, encoding="utf-8") as f:
            parts.append(json.load(f))
    merged = dict(parts[1])
    merged["roots"] = sorted(parts[0]["roots"] + parts[1]["roots"], key=lambda r: r["name"])
    merged["summary"] = summary_of(merged["roots"])
    merged["policyFile"] = f"{POL_DIR}/prod.json（首领根用 {POL_DIR}/prod-boss.json，maxTurns 40）"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return name, 0, total


def cmd_bench(a):
    os.makedirs(os.path.join(a.work_dir, "bench"), exist_ok=True)
    names = a.only.split(",") if a.only else list(CONFIGS)
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        futs = [ex.submit(bench_one, a.sts2, n, a.work_dir) for n in names]
        for fu in concurrent.futures.as_completed(futs):
            n, rc, dt = fu.result()
            print(f"{n}: 退出码 {rc}，{dt:.0f} s", flush=True)
    return 0


def cmd_refbase(a):
    base = {"formatVersion": 1, "generatedBy": "tools/divergence_audit.py refbase（临时参照骨架）",
            "generatedOn": time.strftime("%Y-%m-%d"), "search": {"beams": "见 merges"},
            "scenarioDir": SCEN_DIR, "metric": "见 tools/reference.py", "beams": [], "roots": []}
    os.makedirs(os.path.dirname(a.output) or ".", exist_ok=True)
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(base, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"已写入 {a.output}")
    return 0


def cmd_audit(a):
    with open(a.bench, encoding="utf-8") as f:
        bench = json.load(f)
    with open(a.reference, encoding="utf-8") as f:
        ref = {r["name"]: r for r in json.load(f)["roots"]}
    out_dir = os.path.join(a.work_dir, a.group)
    os.makedirs(out_dir, exist_ok=True)
    todo = []
    for r in bench["roots"]:
        if r.get("error") or r["name"] not in ref:
            continue
        rr = ref[r["name"]]
        regret = rr.get("best", rr)["adjustedFinalHp"] - r["adjustedFinalHp"]
        if regret > a.tolerance or a.all:
            todo.append((r["name"], regret))
    if a.only:
        keep = set(a.only.split(","))
        todo = [t for t in todo if t[0] in keep]
    print(f"{a.group}: 有遗憾的根 {len(todo)}，遗憾合计 {sum(x for _, x in todo)}", flush=True)
    normal, boss = AUDIT_POLICIES[a.policy]

    def one(item):
        name, _ = item
        scen = os.path.join(SCEN_DIR, name + ".json")
        out = os.path.join(out_dir, name + ".json")
        if a.reuse and os.path.exists(out):
            return name, 0, 0.0
        pol = boss if is_boss(scen) else normal
        cmd = [a.sts2, "audit-divergence", scen, *pol, "--reference", a.reference, "--name", name,
               "--tolerance", str(a.tolerance), "--json-out", out]
        if a.no_refine:
            cmd.append("--no-refine")
        rc, dt = run(cmd, os.path.join(out_dir, name + ".txt"))
        return name, rc, dt

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for name, rc, dt in ex.map(one, todo):
            print(f"  {name}: 退出码 {rc}，{dt:.0f} s", flush=True)
    print(f"完成，墙钟 {time.time() - t0:.0f} s")
    return 0


def cmd_table(a):
    """各配置成绩与相对参照的遗憾。"""
    with open(a.reference, encoding="utf-8") as f:
        ref = {r["name"]: r["best"] for r in json.load(f)["roots"]}
    rows = []
    for name in CONFIGS:
        path = os.path.join(a.work_dir, "bench", f"{name}.json")
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            roots = json.load(f)["roots"]
        ok = [r for r in roots if not r.get("error")]
        regrets = {r["name"]: ref[r["name"]]["adjustedFinalHp"] - r["adjustedFinalHp"] for r in ok}
        pos = sorted(v for v in regrets.values() if v > 0)
        rows.append({"config": name, "won": sum(r["won"] for r in ok), "lost": sum(not r["won"] for r in ok),
                     "errors": [r["name"] for r in roots if r.get("error")],
                     "adjustedTotal": sum(r["adjustedFinalHp"] for r in ok),
                     "regretTotal": sum(regrets.values()), "regretRoots": len(pos),
                     "regretDist": pos, "nodesTotal": sum(r["nodesExpanded"] for r in ok),
                     "refBest": sum(1 for r in ok if regrets[r["name"]] == 0)})
    print("配置 | 胜 | 负 | 出错 | 折算合计 | 遗憾合计 | 有遗憾根 | 节点合计")
    for r in rows:
        print(f"{r['config']} | {r['won']} | {r['lost']} | {len(r['errors'])} | {r['adjustedTotal']} | "
              f"{r['regretTotal']} | {r['regretRoots']} | {r['nodesTotal']}  {','.join(r['errors'])}")
    for r in rows:
        print(f"{r['config']} 遗憾分布: {r['regretDist']}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
    return 0


# ---------------------------------------------------------------- summary


def turn_bucket(turn, n_turns):
    if turn == 1:
        return "第1回合"
    if turn <= 3:
        return "第2-3回合"
    if turn >= n_turns - 1:
        return "末段（最后两回合）"
    return "中段"


def short_action(f):
    if not f:
        return "（无）"
    t = f["text"]
    if f.get("choiceEffect"):
        t += "（" + "；".join(f["choiceEffect"][:3]) + "）"
    return t


def cmd_summary(a):
    d = os.path.join(a.work_dir, a.group)
    rows = []
    for f in sorted(os.listdir(d)):
        if f.endswith(".json"):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                rows.append(json.load(fh))
    total = sum(r["regret"] for r in rows)
    print(f"{a.group}: {len(rows)} 根，遗憾合计 {total}，求解 {sum(r['solves'] for r in rows)} 次")
    pos, pos_eff, shape, cats, majors = {}, {}, {}, {}, {}
    short = {"短期更亏": [0, 0], "短期不亏": [0, 0]}
    nonmono = 0
    better = []
    table = []
    for r in rows:
        an = r["analysis"]
        shape[r["shape"]] = shape.get(r["shape"], 0) + 1
        nonmono += an["nonMonotone"]
        if r["bestF"] > r["referenceAdjustedFinalHp"]:
            better.append((r["name"], r["referenceAdjustedFinalHp"], r["bestF"], r["bestK"]))
        dv = r.get("divergence")
        if not dv:
            table.append({"name": r["name"], "regret": r["regret"], "turn": None})
            continue
        b = turn_bucket(dv["turn"], r["referenceTurns"])
        pos[b] = pos.get(b, 0) + 1
        dep = dv.get("departure")
        be = turn_bucket(dep["turn"] if dep else dv["turn"], r["referenceTurns"])
        pos_eff[be] = pos_eff.get(be, 0) + 1
        c = dv["category"]
        e = cats.setdefault(c, {"roots": 0, "regret": 0, "names": []})
        e["roots"] += 1
        e["regret"] += r["regret"]
        e["names"].append(r["name"])
        eff = c.split("→")[-1]
        m = eff.split("：")[0]
        me = majors.setdefault(m, {"roots": 0, "regret": 0})
        me["roots"] += 1
        me["regret"] += r["regret"]
        key = "短期更亏" if dv["shortTermCost"] else "短期不亏"
        short[key][0] += 1
        short[key][1] += r["regret"]
        table.append({
            "name": r["name"], "regret": r["regret"], "turn": dv["turn"], "actionInTurn": dv["actionInTurn"],
            "k": dv["k"], "n": r["referenceActions"], "turns": r["referenceTurns"], "category": c,
            "ref": short_action(dv["referenceAction"]), "search": short_action(dv.get("searchAction")),
            "fBefore": dv["fBefore"], "fAt": dv["fAt"], "shape": r["shape"], "stayFrom": an["stayFrom"],
            "shortTermCost": dv["shortTermCost"], "hpDelta": dv["shortTermHpDelta"],
            "departure": (f"{dep['turn']}-{dep['actionInTurn']}：参照 {short_action(dep.get('referenceAction'))}"
                          f" / 搜索 {short_action(dep.get('searchAction'))}") if dep else None,
            "enemyDelta": dv["shortTermEnemyHpDelta"],
        })
    print("曲线形状:", shape, "明显不单调:", nonmono)
    print("分歧位置（k* 所在回合）:", pos)
    print("分歧位置（第一步等价时取整条路线分开的回合）:", pos_eff)
    print("短期（根数, 遗憾）:", short)
    print("曲线最高点高于参照:", better)
    print(f"其中第一步与参照等价（类别按整条路线分开处归）: {sum(1 for t in table if t.get('category', '').startswith('等价首步'))} 根")
    print("大类（按实际分开处）:")
    for m, e in sorted(majors.items(), key=lambda x: -x[1]["regret"]):
        print(f"  {m}: {e['roots']} 根，遗憾 {e['regret']}")
    print("细类:")
    for c, e in sorted(cats.items(), key=lambda x: -x[1]["regret"]):
        print(f"  {c}: {e['roots']} 根，遗憾 {e['regret']}：{', '.join(e['names'])}")
    print("\n| 根 | 遗憾 | 分歧（回合-动作，k/n） | f 前→后 | 形状 | 类别 | 参照 | 搜索 | 参照短期 |")
    print("|---|---|---|---|---|---|---|---|---|")
    for t in sorted(table, key=lambda t: -t["regret"]):
        if t["turn"] is None:
            print(f"| `{t['name']}` | {t['regret']} | — | | | | | | |")
            continue
        st = f"{'更亏' if t['shortTermCost'] else '不亏'}（{t['hpDelta']:+} / 敌 {t['enemyDelta']:+}）"
        print(f"| `{t['name']}` | {t['regret']} | {t['turn']}-{t['actionInTurn']}（{t['k']}/{t['n']}） | "
              f"{t['fBefore']}→{t['fAt']} | {t['shape']} | {t['category']} | {t['ref']} | {t['search']} | {st} |")
        if t.get("departure"):
            print(f"|  ↳ 分开处 | | {t['departure']} | | | | | | |")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"shape": shape, "nonMonotone": nonmono, "position": pos, "positionEffective": pos_eff, "shortTerm": short,
                       "majors": majors, "categories": cats, "better": better, "table": table}, f,
                      ensure_ascii=False, indent=1)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sts2", default="target/release/sts2")
    ap.add_argument("--work-dir", default="target/audit")
    ap.add_argument("--jobs", type=int, default=6)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bench")
    b.add_argument("--only")
    rb = sub.add_parser("refbase")
    rb.add_argument("-o", "--output", required=True)
    au = sub.add_parser("audit")
    au.add_argument("--bench", required=True)
    au.add_argument("--reference", required=True)
    au.add_argument("--policy", required=True, choices=sorted(AUDIT_POLICIES))
    au.add_argument("--group", required=True)
    au.add_argument("--tolerance", type=int, default=0)
    au.add_argument("--no-refine", action="store_true")
    au.add_argument("--reuse", action="store_true")
    au.add_argument("--all", action="store_true",
                    help="不只审有遗憾的根；配合 --reference 用被审策略自己的 bench 结果，测「沿自己路线逐回合重解」的上限")
    au.add_argument("--only")
    tb = sub.add_parser("table")
    tb.add_argument("--reference", required=True)
    tb.add_argument("--json")
    su = sub.add_parser("summary")
    su.add_argument("--group", required=True)
    su.add_argument("--json")
    a = ap.parse_args()
    return {"bench": cmd_bench, "refbase": cmd_refbase, "audit": cmd_audit, "summary": cmd_summary, "table": cmd_table}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
