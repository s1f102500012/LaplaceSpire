#!/usr/bin/env python3
"""守门语料的 C# 老师路线：生成老师文件、与 Rust 批跑逐根对比、列普通战落后的根
（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

前置：对拍器跑过一次只含 C# 的同时间对比（全部 387 根，见 docs/GATEKEEPER-TEACHER-2026-12-01.md「复现」）：
  tools/lockstep-host/run.sh gk-teacher --timed-versus --gatekeeper <全部名单> --configs cs --budgets-ms 30000 \
      --repeats 1 --dop 4 --warmup 2 --sts2 <sts2> --out <RUN>
RUN 里有 results.jsonl、requests/<名>.json（当时的宿主请求）、routes/cs/<名>-b30000-r1.json（C# 路线的宿主轨迹）。

子命令：
  build    宿主轨迹 → Rust PlannedAction（sts2 teacher-convert，从入库宿主请求与入库根各一次），核对与 C# 自己裁判的
           结局一致；再用 sts2 evaluate 在 prepare-host 平铺出的根上回放 hostActions（reference.py merge 的同一条路），
           写老师文件（默认 corpus/gatekeeper/teacher-csharp.json，reference.py merge --teacher … --teacher-actions hostActions 直接吃）
  compare  老师文件与 Rust 批跑（sts2 bench 结果，可多份）逐根比 v2：按集、房间类型、角色、phase 分栏；
           保留集只给合计，逐根只列调试集与守门集
  targets  调试集里 C# 严格好于某份 Rust 结果的普通战根，按差距从大到小
"""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
from collections import defaultdict

POL_DIR = "tools/policy-lab/policies"
CHAR = {"IRONCLAD": "铁甲", "SILENT": "静默", "DEFECT": "故障", "REGENT": "储君", "NECROBINDER": "亡灵", "FOOL": "愚者"}
ROOM = {"Monster": "普通", "Elite": "精英", "Boss": "首领"}
# 宿主请求里与局面无关、每次生成都不同的字段
VOLATILE = {"requestId"}


def load_rows(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def strip_volatile(x):
    if isinstance(x, dict):
        return {k: strip_volatile(v) for k, v in x.items() if k not in VOLATILE}
    if isinstance(x, list):
        return [strip_volatile(v) for v in x]
    return x


def first_diff(a, b, path=""):
    if type(a) is not type(b):
        return path or "/"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return f"{path}/{k}"
            d = first_diff(a[k], b[k], f"{path}/{k}")
            if d:
                return d
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}[len]"
        for i, (x, y) in enumerate(zip(a, b)):
            d = first_diff(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    return None if a == b else (path or "/")


def run_json(cmd, out_path, timeout=300):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:2])} 退出 {p.returncode}: {p.stderr.strip()[:300]}")
    if out_path:
        return load_json(out_path)
    return json.loads(p.stdout)


def conv_summary(j, cs):
    """teacher-convert 的 JSON → 验证摘要（与 corpus/restored/teacher-csharp.json 的 root/host 同形）。"""
    fo = j.get("finalOutcome") or {}
    s = {
        "converted": j["ok"], "convertedSteps": j["converted"], "total": j["total"],
        "failStep": j.get("failStep"), "failReason": j.get("failReason"),
        "forcedChoices": j["forcedChoices"], "skippedPrompts": j["skippedPrompts"],
        "autoResolvedPrompts": j["autoResolvedPrompts"],
        "won": fo.get("metricWon"), "finalHp": fo.get("finalHp"), "potionsUsed": fo.get("potionsUsed"),
        "adjustedFinalHp": fo.get("adjustedFinalHp"),
        "adjustedFinalHpV2": round(fo["metricV2"]["adjustedCenti"] / 100, 2) if fo.get("metricV2") else None,
        "replayOk": (fo.get("replay") or {}).get("ok"),
    }
    s["matchesCsharp"], s["mismatch"] = outcome_match(s, cs)
    return s


def outcome_match(s, cs):
    """Rust 回放与 C# 自己裁判（胜负、终局生命、用药）是否一致；不一致时给原因。"""
    if not s.get("converted", True):
        return False, f"转换失败：第 {(s.get('failStep') or 0) + 1} 步 {s.get('failReason')}"
    if s.get("replayOk") is False:
        return False, "Rust 回放核对不通过"
    if cs.get("judgeWon") is None:
        return False, "C# 没有裁判结局"
    diffs = []
    if bool(s["won"]) != bool(cs["judgeWon"]):
        diffs.append(f"胜负 Rust {'胜' if s['won'] else '负'} / C# {'胜' if cs['judgeWon'] else '负'}")
    if cs["judgeWon"] and s["won"] and s["finalHp"] != cs["judgeHp"]:
        diffs.append(f"终局生命 Rust {s['finalHp']} / C# {cs['judgeHp']}")
    if s["potionsUsed"] != cs["judgePotions"]:
        diffs.append(f"用药 Rust {s['potionsUsed']} / C# {cs['judgePotions']}")
    return (not diffs), ("；".join(diffs) or None)


def build_one(a, name, row, man):
    tag = row["tag"]
    cs = {
        "status": row.get("status"), "judgeWon": row.get("csJudgeWon"), "judgeHp": row.get("csJudgeHp"),
        "judgePotions": row.get("csJudgePotions"), "nodes": row.get("nodes"),
        "escalationStage": row.get("escalationStage"), "limitReason": row.get("limitReason"),
        "boundary": row.get("boundary"), "hardStopped": row.get("hardStopped"),
        "judgeStatus": row.get("judgeStatus"), "judgeError": row.get("judgeError"),
    }
    out = {"tag": tag, "name": name, "character": man["character"], "encounter": man["encounter"],
           "roomType": man["roomType"], "phase": man["phase"], "startHp": row.get("startHp"),
           "startPotions": row.get("startPotions"), "csharp": cs, "hotReplayOk": None,
           "verified": False, "hostVerified": False, "actions": None, "hostActions": None}
    trace = os.path.join(a.run, "routes", "cs", f"{tag}-b30000-r1.json")
    host_req = os.path.join(a.corpus, "host-requests", name + ".json")
    root = os.path.join(a.corpus, "roots", name + ".json")
    run_req = os.path.join(a.run, "requests", name + ".json")
    if os.path.exists(run_req):
        d = first_diff(strip_volatile(load_json(run_req)), strip_volatile(load_json(host_req)))
        out["requestMatchesCorpus"] = d is None
        if d:
            out["requestFirstDiff"] = d
    if cs["status"] != "ok" or not os.path.exists(trace):
        out["failReason"] = f"C# 状态 {cs['status']}，裁判 {cs['judgeStatus']} {cs.get('judgeError') or ''}".strip()
        return out
    os.makedirs(a.work, exist_ok=True)
    pol = os.path.join(POL_DIR, "prod.json")
    for key, src, field in (("host", host_req, "hostActions"), ("root", root, "actions")):
        jp = os.path.join(a.work, f"{name}.{key}.json")
        try:
            j = run_json([a.sts2, "teacher-convert", src, trace, "--policy", pol, "--json-out", jp], jp)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            out[key] = {"converted": False, "failReason": str(e)[:300], "matchesCsharp": False,
                        "mismatch": "teacher-convert 出错"}
            continue
        out[key] = conv_summary(j, cs)
        if j["ok"]:
            out[field] = j["actions"]
    out["verified"] = bool(out.get("root", {}).get("matchesCsharp"))
    out["hostVerified"] = bool(out.get("host", {}).get("matchesCsharp"))
    # reference.py merge 的路：prepare-host 平铺的根 + 旁置策略，sts2 evaluate 回放 hostActions
    if out["hostActions"] is not None:
        scen = os.path.join(a.hostroots, name + ".json")
        ap = os.path.join(a.work, f"{name}.hostActions.json")
        with open(ap, "w", encoding="utf-8") as f:
            json.dump(out["hostActions"], f)
        cmd = [a.sts2, "evaluate", scen, "--actions", ap]
        side = scen[:-5] + ".policy.json"
        if os.path.exists(side):
            cmd += ["--policy", side]
        try:
            e = run_json(cmd, None)
            m = {"won": e["metricWon"], "finalHp": e["finalHp"], "potionsUsed": e["potionsUsed"],
                 "adjustedFinalHpV2": round(e["metricV2"]["adjustedCenti"] / 100, 2),
                 "replayOk": e["replay"]["ok"]}
            m["matchesCsharp"], m["mismatch"] = outcome_match(m, cs)
            m["v2SameAsHost"] = m["adjustedFinalHpV2"] == out["host"].get("adjustedFinalHpV2")
        except (RuntimeError, subprocess.TimeoutExpired, KeyError) as e:
            m = {"matchesCsharp": False, "mismatch": f"sts2 evaluate 出错 {str(e)[:200]}"}
        out["hostRoot"] = m
        out["hostVerified"] = out["hostVerified"] and bool(m.get("matchesCsharp"))
    if out.get("host", {}).get("adjustedFinalHpV2") is not None:
        out["csharpV2"] = out["host"]["adjustedFinalHpV2"]
    return out


def cmd_build(a):
    man = {e["name"]: e for e in load_json(os.path.join(a.corpus, "manifest.json"))["entries"]}
    rows = {}
    for r in load_rows(os.path.join(a.run, "results.jsonl")):
        if r.get("cfg") == "cs":
            rows[r["tag"]] = r
    missing = sorted(set(man) - set(rows))
    todo = [(n, rows[n], man[n]) for n in sorted(rows) if n in man]
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(lambda t: build_one(a, *t), todo))
    for n in missing:
        res.append({"name": n, "tag": n, "character": man[n]["character"], "encounter": man[n]["encounter"],
                    "roomType": man[n]["roomType"], "phase": man[n]["phase"], "verified": False,
                    "hostVerified": False, "actions": None, "hostActions": None, "failReason": "对拍器没有这一根的结果"})
    res.sort(key=lambda r: r["name"])
    summ = {
        "fights": len(man),
        "csharpOk": sum(1 for r in res if (r.get("csharp") or {}).get("status") == "ok"),
        "csharpHardStopped": sum(1 for r in res if (r.get("csharp") or {}).get("hardStopped")),
        "requestMatchesCorpus": sum(1 for r in res if r.get("requestMatchesCorpus")),
        "hostConverted": sum(1 for r in res if r.get("hostActions") is not None),
        "hostVerified": sum(1 for r in res if r["hostVerified"]),
        "verified": sum(1 for r in res if r["verified"]),
        "hostRootV2SameAsHost": sum(1 for r in res if (r.get("hostRoot") or {}).get("v2SameAsHost")),
    }
    doc = {
        "schemaVersion": 1,
        "notes": [
            "每根：C# 求解器（HotSearchCoordinator，模组默认设置，并行度 4、预算 30 秒，经对拍器 --timed-versus 在真游戏状态上求解）的路线，转成 Rust 内核的 PlannedAction 序列。",
            "hostActions 以 corpus/gatekeeper/host-requests/<name>.json 导入的根为准（= batch_bench.py prepare-host 平铺出的根，柄号相同）；actions 以 corpus/gatekeeper/roots/<name>.json 为准。守门语料一律走宿主请求：reference.py merge --teacher 本文件 --teacher-actions hostActions --scenarios <prepare-host 目录>。",
            "host / root：sts2 teacher-convert 从宿主请求 / 入库根导入后逐动作转换回放的结果；hostRoot：在 prepare-host 平铺的根（带旁置策略）上用 sts2 evaluate 回放 hostActions 的结果（merge 走的同一条路）。matchesCsharp = 胜负、终局生命（胜时）、用药都与 C# 自己的裁判结局一致。",
            "hostVerified = host 与 hostRoot 都一致；verified = root 一致。csharpV2 = hostActions 回放的 v2（默认口径，计价策略 prod.json + 请求的 isNonFinalAct3Boss）。",
            "不记求解耗时：生成时机器上另有批跑任务，耗时不可信。",
            "生成：tools/gatekeeper_teacher.py build（见 docs/GATEKEEPER-TEACHER-2026-12-01.md）。",
        ],
        "source": {"budgetS": 30, "dop": 4, "warmup": "2 次 × 3 秒", "csharp": "HotSearchCoordinator（模组默认设置）",
                   "host": "tools/lockstep-host --timed-versus --configs cs", "rustKernel": "本分支 sts2 teacher-convert"},
        "summary": summ,
        "roots": res,
    }
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    print(json.dumps(summ, ensure_ascii=False))
    bad = [r for r in res if not r["hostVerified"]]
    for r in bad:
        why = r.get("failReason") or (r.get("host") or {}).get("mismatch") or (r.get("hostRoot") or {}).get("mismatch")
        print(f"  未通过 {r['name']} {r['roomType']}: {why}")
    print(f"已写 {a.output}（{os.path.getsize(a.output)} 字节）")
    return 0


# ---------------- 对比 ----------------

def bench_v2(path):
    b = load_json(path)
    out = {}
    for r in b["roots"]:
        if r.get("error"):
            out[r["name"]] = None
            continue
        out[r["name"]] = {"v2": round(r["metricV2"]["adjustedCenti"] / 100, 2), "won": bool(r["metricWon"]),
                          "finalHp": r["finalHp"], "potions": r["potionsUsed"], "nodes": r.get("nodesExpanded")}
    return out


def teacher_v2(path):
    t = load_json(path)
    out = {}
    for r in t["roots"]:
        if r.get("hostVerified") and r.get("csharpV2") is not None:
            out[r["name"]] = {"v2": r["csharpV2"], "won": r["host"]["won"], "finalHp": r["host"]["finalHp"],
                              "potions": r["host"]["potionsUsed"]}
    return out


def split_sets(path):
    s = load_json(path)
    m = {}
    for k, label in (("debug", "调试集"), ("holdout", "保留集"), ("gatekeeper", "守门集")):
        names = s.get(k) or (s.get("sets") or {}).get(k) or []
        for n in names:
            m[n] = label
    return m


def tally(pairs):
    """pairs: [(cs, rust)] → (Rust 好, C# 好, 相同, 合计差 Rust−C#, C# 合计, Rust 合计)"""
    rb = sum(1 for c, r in pairs if r > c + 1e-9)
    cb = sum(1 for c, r in pairs if c > r + 1e-9)
    return rb, cb, len(pairs) - rb - cb, round(sum(r - c for c, r in pairs), 2), round(sum(c for c, _ in pairs), 2), round(sum(r for _, r in pairs), 2)


def cmd_compare(a):
    man = {e["name"]: e for e in load_json(a.manifest)["entries"]}
    sets = split_sets(a.split)
    cs = teacher_v2(a.teacher)
    runs = []
    for arg in a.bench:
        label, path = arg.split("=", 1)
        runs.append((label, bench_v2(path)))
    out = {"teacherRoots": len(cs), "runs": {}}
    lines = []
    for label, rv in runs:
        common = [n for n in sorted(cs) if rv.get(n)]
        lines.append(f"\n## {label}（两边都有结果 {len(common)} 根；Rust 出错 {sum(1 for n in cs if n in rv and rv[n] is None)}，C# 没通过验证 {len(man) - len(cs)}）\n")
        dims = (("集", lambda n: sets.get(n, "?")), ("房间类型", lambda n: ROOM.get(man[n]["roomType"], man[n]["roomType"])),
                ("角色", lambda n: CHAR.get(man[n]["character"], man[n]["character"])), ("phase", lambda n: man[n]["phase"]))
        tables = {}
        for dname, key in dims:
            groups = defaultdict(list)
            for n in common:
                groups[key(n)].append((cs[n]["v2"], rv[n]["v2"]))
            groups["合计"] = [(cs[n]["v2"], rv[n]["v2"]) for n in common]
            lines.append(f"| {dname} | 根 | C# 胜 / Rust 胜 | C# v2 | Rust v2 | Rust 好 / C# 好 / 相同 | 合计差（Rust−C#） |")
            lines.append("|---|---|---|---|---|---|---|")
            tables[dname] = {}
            for g in sorted(groups, key=lambda x: (x == "合计", x)):
                ns = [n for n in common if key(n) == g] if g != "合计" else common
                rb, cb, eq, diff, ct, rt = tally(groups[g])
                cw = sum(1 for n in ns if cs[n]["won"])
                rw = sum(1 for n in ns if rv[n]["won"])
                tables[dname][g] = {"n": len(ns), "csWon": cw, "rustWon": rw, "cs": ct, "rust": rt,
                                    "rustBetter": rb, "csBetter": cb, "same": eq, "diff": diff}
                lines.append(f"| {g} | {len(ns)} | {cw} / {rw} | {ct:.2f} | {rt:.2f} | {rb} / {cb} / {eq} | {diff:+.2f} |")
            lines.append("")
        # 房间类型 × 集（保留集只合计）
        lines.append("| 集 × 房间类型 | 根 | Rust 好 / C# 好 / 相同 | 合计差 |")
        lines.append("|---|---|---|---|")
        cross = {}
        for st in ("调试集", "保留集", "守门集"):
            for rm in ("普通", "精英", "首领"):
                ps = [(cs[n]["v2"], rv[n]["v2"]) for n in common if sets.get(n) == st and ROOM.get(man[n]["roomType"]) == rm]
                if not ps:
                    continue
                rb, cb, eq, diff, _, _ = tally(ps)
                cross[f"{st}/{rm}"] = {"n": len(ps), "rustBetter": rb, "csBetter": cb, "same": eq, "diff": diff}
                lines.append(f"| {st} {rm} | {len(ps)} | {rb} / {cb} / {eq} | {diff:+.2f} |")
        lines.append("")
        per = []
        for n in common:
            if sets.get(n) == "保留集":
                continue
            d = round(rv[n]["v2"] - cs[n]["v2"], 2)
            if abs(d) > 1e-9:
                per.append({"name": n, "set": sets.get(n), "room": man[n]["roomType"], "character": man[n]["character"],
                            "phase": man[n]["phase"], "cs": cs[n]["v2"], "rust": rv[n]["v2"], "diff": d,
                            "csWon": cs[n]["won"], "rustWon": rv[n]["won"]})
        per.sort(key=lambda x: x["diff"])
        out["runs"][label] = {"common": len(common), "tables": tables, "cross": cross, "perRootDebugGatekeeper": per}
    text = "\n".join(lines)
    print(text)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    return 0


def cmd_targets(a):
    man = {e["name"]: e for e in load_json(a.manifest)["entries"]}
    sets = split_sets(a.split)
    cs = teacher_v2(a.teacher)
    rv = bench_v2(a.bench)
    rows = []
    for n, c in cs.items():
        if sets.get(n) != "调试集" or man[n]["roomType"] not in a.rooms.split(","):
            continue
        r = rv.get(n)
        if r and c["v2"] > r["v2"] + 1e-9:
            rows.append((round(c["v2"] - r["v2"], 2), n, c, r))
    rows.sort(key=lambda x: (-x[0], x[1]))
    for gap, n, c, r in rows:
        print(f"{n}\t{man[n]['roomType']}\t{man[n]['character']}\t{man[n]['encounter']}\tC# {c['v2']}（{c['finalHp']} 血 {c['potions']} 瓶）\t"
              f"Rust {r['v2']}（{r['finalHp']} 血 {r['potions']} 瓶）\t差 {gap}")
    print(f"共 {len(rows)} 根，差合计 {round(sum(x[0] for x in rows), 2)}", file=sys.stderr)
    return 0


def gate_of(loss):
    """trace-ref 的丢失描述 → 关口分类。"""
    if not loss:
        return "保住到底（参照终局没作为候选出现）"
    if "作为终局候选出现" in loss:
        return "终局候选出现（保住了，终选没选）"
    if "回合内束截断" in loss:
        return "回合内截断"
    if "短名单" in loss:
        return "回合边界短名单"
    if "回合边界最终截断" in loss:
        return "回合边界最终截断"
    if "没有生成" in loss:
        return "没生成"
    if "置换表" in loss:
        return "置换表"
    if "现任解" in loss:
        return "现任解剪枝"
    if "节点额度" in loss:
        return "回合节点额度"
    return "其他"


def patched_policies(a):
    """生产策略（prod / prod-boss），--patch 给出 JSON 时合并进两份（对照用，写到工作目录）。"""
    prod, boss = os.path.join(POL_DIR, "prod.json"), os.path.join(POL_DIR, "prod-boss.json")
    if not a.patch:
        return prod, boss
    extra = json.loads(a.patch)
    out = []
    for src in (prod, boss):
        d = load_json(src)
        d.update(extra)
        dst = os.path.join(a.work, "patched-" + os.path.basename(src))
        with open(dst, "w", encoding="utf-8") as f:
            json.dump(d, f)
        out.append(dst)
    return tuple(out)


def trace_one(a, name, room):
    scen = os.path.join(a.hostroots, name + ".json")
    os.makedirs(a.work, exist_ok=True)
    prod, boss = patched_policies(a)
    pol = boss if room == "Boss" else prod
    out = {"name": name, "room": room}
    # 1) 自适应分级追踪（生产配置不重解，同批跑）
    bo = os.path.join(a.work, f"{name}.bench.json")
    env = dict(os.environ, STS2_ADAPTIVE_TRACE="1")
    p = subprocess.run([a.sts2, "bench", scen, "--policy", prod, "--boss-policy", boss, "--dop", "1", "-o", bo] + a.extra,
                       capture_output=True, text=True, env=env, timeout=a.timeout)
    if p.returncode != 0:
        out["benchError"] = p.stderr.strip()[-300:]
    else:
        ev = [json.loads(l.split(" ", 1)[1]) for l in p.stderr.splitlines() if l.startswith("[adaptive] ")]
        r = load_json(bo)["roots"][0]
        passes = [e for e in ev if e["ev"] == "pass"]
        st1 = next((e for e in ev if e["ev"] == "stage1"), {})
        st2 = next((e for e in ev if e["ev"] == "stage2"), {})
        out["adaptive"] = {
            "tiers": sum(1 for e in passes if e["tag"].startswith("A")),
            "stage1": {k: st1.get(k) for k in ("effLoss", "paid", "clean", "meetsTarget", "earlyExit", "exitByLe3", "termination")},
            "stage2": {k: st2.get(k) for k in ("won", "effLoss", "paid", "clean", "needStage3")} if st2 else None,
            "passes": [{k: e[k] for k in ("tag", "width", "nodes", "termination", "won", "hp", "effLoss", "paid", "bestTurn")} for e in passes],
            "tierEvents": [e for e in ev if e["ev"] == "tier"],
            "final": next((e for e in ev if e["ev"] == "final"), None),
        }
        out["rust"] = {"v2": round(r["metricV2"]["adjustedCenti"] / 100, 2), "won": r["metricWon"], "finalHp": r["finalHp"],
                       "potions": r["potionsUsed"], "nodes": r.get("nodesExpanded"), "actions": len(r.get("actions") or [])}
    if a.no_trace:
        return out
    # 2) 以 C# 路线为参照的丢路追踪
    tj = os.path.join(a.work, f"{name}.trace.json")
    p = subprocess.run([a.sts2, "trace-ref", scen, "--policy", pol, "--reference", a.teacher, "--name", name,
                        "--json-out", tj] + a.extra, capture_output=True, text=True, timeout=a.timeout)
    out["traceText"] = p.stdout
    if p.returncode != 0 or not os.path.exists(tj):
        out["traceError"] = p.stderr.strip()[-300:]
        return out
    t = load_json(tj)
    out["refTurns"] = t["referenceTurns"] + 1
    out["refLen"] = t["referenceLen"]
    ps = []
    for x in t["passes"]:
        ce = x.get("cutEvent") or {}
        ps.append({"pass": x["pass"], "label": x["label"], "keptThroughTurn": None if x["keptThroughTurn"] is None else x["keptThroughTurn"] + 1,
                   "gate": gate_of(x.get("loss")), "loss": x.get("loss"), "explain": x.get("explain"),
                   "cut": {k: ce.get(k) for k in ("stage", "turnLayer", "depth", "k", "rank", "total", "width", "keptCount",
                                                  "score", "cutoff", "best", "potionCount")} if ce else None})
    out["passes"] = ps
    return out


def cmd_trace(a):
    man = {e["name"]: e for e in load_json(a.manifest)["entries"]}
    names = [n.strip() for n in open(a.names, encoding="utf-8") if n.strip() and not n.startswith("#")] \
        if os.path.exists(a.names) else a.names.split(",")
    names = [n.split()[0] for n in names]
    res = {}
    if a.output and os.path.exists(a.output):
        res = load_json(a.output)
    for n in names:
        if n in res and not a.force:
            continue
        res[n] = trace_one(a, n, man[n]["roomType"])
        x = res[n]
        print(f"{n}: 级 {x.get('adaptive', {}).get('tiers')} stage1 {x.get('adaptive', {}).get('stage1')} "
              f"| " + "; ".join(f"[{p['label']}] 保住到 {p['keptThroughTurn']} {p['gate']}" for p in x.get("passes", [])), flush=True)
        with open(a.output, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build")
    p.add_argument("--run", required=True, help="--timed-versus --configs cs 的 --out 目录")
    p.add_argument("--sts2", default="target/release/sts2")
    p.add_argument("--corpus", default="corpus/gatekeeper")
    p.add_argument("--hostroots", default="target/gk/hostroots", help="batch_bench.py prepare-host 的输出目录")
    p.add_argument("--work", default="target/gkteacher/convert")
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("-o", "--output", default="corpus/gatekeeper/teacher-csharp.json")
    p = sub.add_parser("compare")
    p.add_argument("bench", nargs="+", help="标签=sts2 bench 结果 JSON")
    p.add_argument("--teacher", default="corpus/gatekeeper/teacher-csharp.json")
    p.add_argument("--manifest", default="corpus/gatekeeper/manifest.json")
    p.add_argument("--split", default="corpus/gatekeeper/split.json")
    p.add_argument("--json")
    p = sub.add_parser("targets")
    p.add_argument("bench")
    p.add_argument("--teacher", default="corpus/gatekeeper/teacher-csharp.json")
    p.add_argument("--manifest", default="corpus/gatekeeper/manifest.json")
    p.add_argument("--split", default="corpus/gatekeeper/split.json")
    p.add_argument("--rooms", default="Monster")
    p = sub.add_parser("trace")
    p.add_argument("names", help="根名逗号分隔，或每行一个根名的文件（targets 的输出可直接用）")
    p.add_argument("--sts2", default="target/release/sts2")
    p.add_argument("--teacher", default="corpus/gatekeeper/teacher-csharp.json")
    p.add_argument("--manifest", default="corpus/gatekeeper/manifest.json")
    p.add_argument("--hostroots", default="target/gk/hostroots")
    p.add_argument("--work", default="target/gkteacher/trace")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--force", action="store_true")
    p.add_argument("--patch", help="合并进生产策略的 JSON（如 '{\"postVictoryExtraTurns\": 99}'），对照用")
    p.add_argument("--no-trace", action="store_true", help="只跑自适应分级追踪，不跑 trace-ref")
    p.add_argument("--extra", nargs=argparse.REMAINDER, default=[], help="追加给 sts2 bench / trace-ref 的参数（对照用）")
    p.add_argument("-o", "--output", required=True)
    a = ap.parse_args()
    return {"build": cmd_build, "compare": cmd_compare, "targets": cmd_targets, "trace": cmd_trace}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
