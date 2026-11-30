#!/usr/bin/env python3
"""现任解剪枝（closure / incumbent pruning）小规模实测。

只调用已编好的 `sts2 solve --json`，不改内核。Python 3 标准库，`python3 -I` 可运行。

子命令：
  run    逐场求解（同一时间只跑一个进程，dop=1，每场墙钟上限），结果写 target/bound/<变体>/<场景名>.json
  table  汇总两种变体（prod / noclosure）的统计、逐场对比动作序列与 V

变体：
  prod       tools/policy-lab/policies/prod.json（首领场用 prod-boss.json，按文件名含 "-boss" 判断）
  noclosure  同上，再覆盖 {"accelerations": {"enableClosurePruning": false}}

示例：
  python3 -I tools/bound_analysis.py run --variant prod corpus/community/scenarios
  python3 -I tools/bound_analysis.py run --variant noclosure --only-list target/bound/pick.txt corpus/community/scenarios
  python3 -I tools/bound_analysis.py table
"""
import argparse
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "target", "bound")
POL = os.path.join(ROOT, "tools", "policy-lab", "policies")
STS2 = os.path.join(ROOT, "target", "release", "sts2")


def free_gb():
    """vm_stat 的空闲 + 非活跃（GB）；拿不到返回 None。"""
    try:
        txt = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    page = 16384
    vals = {}
    for line in txt.splitlines():
        if "page size of" in line:
            page = int(line.split("page size of")[1].split()[0])
        if ":" in line:
            k, v = line.split(":", 1)
            v = v.strip().rstrip(".")
            if v.isdigit():
                vals[k.strip()] = int(v)
    return (vals.get("Pages free", 0) + vals.get("Pages inactive", 0)) * page / 1e9


def policy_file(variant, boss):
    base = os.path.join(POL, "prod-boss.json" if boss else "prod.json")
    if variant == "prod":
        return base
    with open(base) as f:
        pol = json.load(f)
    if variant == "noclosure":
        pol["accelerations"] = {"enableClosurePruning": False}
    else:
        raise SystemExit(f"未知变体 {variant}")
    os.makedirs(os.path.join(OUT, "policies"), exist_ok=True)
    path = os.path.join(OUT, "policies", f"{variant}{'-boss' if boss else ''}.json")
    with open(path, "w") as f:
        json.dump(pol, f)
    return path


def list_inputs(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += [os.path.join(p, n) for n in sorted(os.listdir(p)) if n.endswith(".json")]
        else:
            out.append(p)
    return out


def cmd_run(a):
    files = list_inputs(a.paths)
    if a.only_list:
        with open(a.only_list) as f:
            keep = {l.strip() for l in f if l.strip() and not l.startswith("#")}
        files = [p for p in files if os.path.splitext(os.path.basename(p))[0] in keep]
    odir = os.path.join(OUT, a.variant)
    os.makedirs(odir, exist_ok=True)
    for i, path in enumerate(files):
        name = os.path.splitext(os.path.basename(path))[0]
        dst = os.path.join(odir, name + ".json")
        if os.path.exists(dst) and not a.force:
            continue
        while True:
            g = free_gb()
            if g is None or g >= a.min_free_gb:
                break
            print(f"空闲+非活跃 {g:.1f} GB < {a.min_free_gb}，等 30 秒", file=sys.stderr)
            time.sleep(30)
        pol = policy_file(a.variant, "-boss" in name)
        cmd = [STS2, "solve", path, "--policy", pol, "--dop", "1", "--json"]
        t0 = time.time()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=a.timeout)
            wall = time.time() - t0
            if r.returncode != 0:
                rec = {"error": r.stderr.strip()[-500:], "wallS": wall}
            else:
                rec = json.loads(r.stdout)
                rec["wallS"] = wall
        except subprocess.TimeoutExpired:
            rec = {"error": "timeout", "wallS": a.timeout}
        rec["input"] = os.path.relpath(path, ROOT)
        rec["policyFile"] = os.path.relpath(pol, ROOT)
        with open(dst, "w") as f:
            json.dump(rec, f)
        st = rec.get("stats", {})
        print(f"[{i + 1}/{len(files)}] {name} {rec.get('nodesExpanded', '-')} 节点 "
              f"inc={st.get('incumbentBranchesPruned', '-')} term={st.get('termination', rec.get('error'))} "
              f"{wall:.1f}s", file=sys.stderr)


def load_variant(v):
    d = os.path.join(OUT, v)
    res = {}
    if not os.path.isdir(d):
        return res
    for n in sorted(os.listdir(d)):
        if n.endswith(".json"):
            with open(os.path.join(d, n)) as f:
                res[n[:-5]] = json.load(f)
    return res


def v_of(rec):
    fo = rec.get("finalOutcome") or {}
    m = fo.get("metricV2") or {}
    return m.get("solverObjectiveCenti"), m.get("adjustedCenti")


def kind(name):
    for k in ("boss", "elite", "normal", "weak", "event"):
        if name.endswith("-" + k) or f"-{k}-" in name:
            return k
    return "?"


def cmd_table(a):
    base = load_variant("prod")
    off = load_variant("noclosure")
    rows = []
    for name, r in base.items():
        if "error" in r:
            rows.append({"name": name, "error": r["error"]})
            continue
        st = r["stats"]
        row = {
            "name": name,
            "kind": kind(name),
            "nodes": r["nodesExpanded"],
            "trans": st["transitionCount"],
            "inc": st["incumbentBranchesPruned"],
            "tt": st["ttBranchesPruned"],
            "por": st["porBranchesPruned"],
            "heal": st["closureHealingCertified"],
            "growth": st["closureGrowthZeroCertified"],
            "term": st["termination"],
            "won": st["won"],
            "hpLost": st["hpLost"],
            "potions": st["potionCount"],
            "V": v_of(r)[0],
            "Vadj": v_of(r)[1],
            "ms": st["elapsedMs"],
        }
        o = off.get(name)
        if o and "error" not in o:
            row["offNodes"] = o["nodesExpanded"]
            row["offInc"] = o["stats"]["incumbentBranchesPruned"]
            row["offV"] = v_of(o)[0]
            row["sameActions"] = o["actions"] == r["actions"]
            row["offTerm"] = o["stats"]["termination"]
        rows.append(row)
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    hdr = ("场景", "类", "节点", "转移", "现任剪", "转置剪", "等价剪", "愈证", "长证", "终止", "胜", "掉血", "药",
           "V", "关后节点", "关后V", "动作同")
    print("| " + " | ".join(hdr) + " |")
    print("|" + "---|" * len(hdr))
    for r in rows:
        if "error" in r:
            print(f"| {r['name']} | 错误 {r['error'][:40]} |")
            continue
        print("| " + " | ".join(str(x) for x in (
            r["name"], r["kind"], r["nodes"], r["trans"], r["inc"], r["tt"], r["por"],
            "Y" if r["heal"] else "N", "Y" if r["growth"] else "N", r["term"], "Y" if r["won"] else "N",
            r["hpLost"], r["potions"], r["V"], r.get("offNodes", "-"), r.get("offV", "-"),
            {True: "同", False: "异"}.get(r.get("sameActions"), "-"))) + " |")
    ok = [r for r in rows if "error" not in r]
    if not ok:
        return
    tot = lambda k: sum(r[k] for r in ok)
    print()
    print(f"场数 {len(ok)}；节点合计 {tot('nodes')}；转移 {tot('trans')}；现任剪 {tot('inc')}；"
          f"转置剪 {tot('tt')}；等价剪 {tot('por')}")
    print(f"愈证成立 {sum(r['heal'] for r in ok)}；长证成立 {sum(r['growth'] for r in ok)}；"
          f"两证都成立 {sum(r['heal'] and r['growth'] for r in ok)}；现任剪>0 {sum(r['inc'] > 0 for r in ok)}")
    terms = {}
    for r in ok:
        terms[r["term"]] = terms.get(r["term"], 0) + 1
    print("终止原因", terms)
    pr = [r for r in ok if "offNodes" in r]
    if pr:
        print(f"关闭闭包剪枝对照 {len(pr)} 场：节点 {sum(r['nodes'] for r in pr)} → {sum(r['offNodes'] for r in pr)}；"
              f"动作序列不同 {sum(not r['sameActions'] for r in pr)}；V 不同 {sum(r['V'] != r['offV'] for r in pr)}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("paths", nargs="+")
    r.add_argument("--variant", default="prod", choices=["prod", "noclosure"])
    r.add_argument("--only-list")
    r.add_argument("--timeout", type=float, default=120)
    r.add_argument("--min-free-gb", type=float, default=3.0)
    r.add_argument("--force", action="store_true")
    t = sub.add_parser("table")
    t.add_argument("--json", action="store_true")
    a = ap.parse_args()
    {"run": cmd_run, "table": cmd_table}[a.cmd](a)


if __name__ == "__main__":
    main()
