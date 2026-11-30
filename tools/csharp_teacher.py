#!/usr/bin/env python3
"""以 C# 求解器的路线为老师：对比汇总、老师路线转换与验证、关键分歧步审计的批量脚本
（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

前置：宿主跑过一次 --versus --bundles（含 cs 与 rust-prod），--out 目录（下称 RUN）里有
  results.jsonl、teacher/<场>.json（C# 路线轨迹 + HotKernel 逐步摘要）、
  rustroute/rust-prod/<场>.json（Rust 路线轨迹 + HotKernel 逐步摘要）、requests/rust-prod/<场>.json（宿主求解请求）。

子命令：
  versus    新旧两次 --versus 并排：自然搜完/撞上限、胜场、折算合计、同场三项计数、Rust 被拒/失败/超时，逐场变化
  convert   C# 路线 → Rust PlannedAction（sts2 teacher-convert，根状态与宿主请求各一次），核对与 C# 裁判一致，
            写老师文件（默认 corpus/restored/teacher-csharp.json，格式可直接给 sts2 audit-divergence 当 --reference）
  rustroute Rust 自己的路线在 Rust 与 HotKernel 上逐步比较，找第一处状态分歧（故障 2 用）
  fidelity  每场「从根状态求解」与「走宿主请求求解」（同一生产策略、不限时）是否相同
  audit     对 C# 更好的场以老师路线为参照跑 sts2 audit-divergence（被审 = 生产配置，不限时）
  curves    汇总审计：前 N 步照 C# 走就能追上的 N 分布、位置等（类别表用 divergence_audit.py summary）
  rustbetter Rust 更好的场：两条路线（都在 HotKernel 上回放过）第一处不同的位置与粗分类

用法见 docs/CSHARP-TEACHER-2026-11-30.md「复现」。
"""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time

POTION = 9
POL_DIR = "tools/policy-lab/policies"


def load_rows(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def manifest_names(path="corpus/restored/manifest.json"):
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    out = {}
    for e in m["entries"]:
        out[e["source"]["batch"] + "-" + e["source"]["entry"]] = e
    return out


def metric(won, hp, potions, start_potions):
    return hp - POTION * potions if won else -POTION * start_potions


def judged(row, cfg):
    d = row.get(cfg)
    if not d or d.get("status") != "ok" or d.get("judgeWon") is None:
        return None
    w, hp, p = d["judgeWon"], d["judgeHp"], d["judgePotions"]
    return (w, hp if w else 0, p, metric(w, hp, p, row["startPotions"]))


def hit_time(row, cfg):
    d = row.get(cfg) or {}
    ms = d.get("searchMs")
    if ms is None:
        return False
    if cfg == "cs" and d.get("boundary") == "TimeLimit":
        return True
    return ms >= 0.95 * row["budgetS"] * 1000


def rust_status(row):
    d = row.get("rust-prod") or {}
    st = d.get("status", "-")
    if st == "rejected":
        return f"rejected:{d.get('rejectCode')}"
    if st == "rust_failed":
        return f"failed:{d.get('failureCode')}"
    return st


# ---------------------------------------------------------------- versus


def summarize(rows):
    s = {"n": 0, "csBetter": 0, "rustBetter": 0, "same": 0, "csFold": 0, "rustFold": 0, "csWins": 0, "rustWins": 0,
         "timeBound": [], "rustNoJudge": {}}
    for r in rows:
        if r.get("error"):
            continue
        c, u = judged(r, "cs"), judged(r, "rust-prod")
        if c is None or u is None:
            if u is None:
                s["rustNoJudge"].setdefault(rust_status(r), []).append(r["tag"])
            continue
        if hit_time(r, "cs") or hit_time(r, "rust-prod"):
            s["timeBound"].append(r["tag"])
            continue
        s["n"] += 1
        s["csFold"] += c[3]
        s["rustFold"] += u[3]
        s["csWins"] += c[0]
        s["rustWins"] += u[0]
        if c[3] > u[3]:
            s["csBetter"] += 1
        elif u[3] > c[3]:
            s["rustBetter"] += 1
        else:
            s["same"] += 1
    return s


def cmd_versus(a):
    new, old = load_rows(a.new), load_rows(a.old)
    sn, so = summarize(new), summarize(old)
    print("| 视角 | 上次 | 本次 |\n|---|---|---|")
    for k, lab in [("n", "两边自然搜完且都有裁判结局"), ("csBetter", "C# 更好"), ("rustBetter", "Rust 更好"), ("same", "相同"),
                   ("csWins", "胜场 C#"), ("rustWins", "胜场 Rust"), ("csFold", "折算合计 C#"), ("rustFold", "折算合计 Rust")]:
        print(f"| {lab} | {so[k]} | {sn[k]} |")
    print(f"| 撞时间上限（不计） | {len(so['timeBound'])} {so['timeBound']} | {len(sn['timeBound'])} {sn['timeBound']} |")
    for lab, s in [("上次", so), ("本次", sn)]:
        print(f"{lab} Rust 无裁判结局：", {k: v for k, v in s["rustNoJudge"].items()})
    om = {r["tag"]: r for r in old}
    print("\n逐场变化（Rust 状态或任一方折算结局变了的场）：")
    print("| 场 | Rust 状态 上次→本次 | C# 折算 上次→本次 | Rust 折算 上次→本次 | C# 耗时 ms | Rust 耗时 ms |\n|---|---|---|---|---|---|")
    changed = []
    for r in new:
        o = om.get(r["tag"])
        if o is None or r.get("error"):
            continue
        c0, c1 = judged(o, "cs"), judged(r, "cs")
        u0, u1 = judged(o, "rust-prod"), judged(r, "rust-prod")
        st0, st1 = rust_status(o), rust_status(r)
        f = lambda j: "—" if j is None else str(j[3])
        if st0 != st1 or f(c0) != f(c1) or f(u0) != f(u1):
            changed.append(r["tag"])
            print(f"| {r['tag']} | {st0} → {st1} | {f(c0)} → {f(c1)} | {f(u0)} → {f(u1)} | "
                  f"{(o.get('cs') or {}).get('searchMs')} → {(r.get('cs') or {}).get('searchMs')} | "
                  f"{(o.get('rust-prod') or {}).get('searchMs')} → {(r.get('rust-prod') or {}).get('searchMs')} |")
    print(f"共 {len(changed)} 场")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"old": so, "new": sn, "changed": changed}, fh, ensure_ascii=False, indent=1)
    return 0


# ---------------------------------------------------------------- convert


def run_convert(sts2, root, traces, out):
    p = subprocess.run([sts2, "teacher-convert", root, traces, "--json-out", out], capture_output=True, text=True)
    if p.returncode != 0 or not os.path.exists(out):
        return {"ok": False, "failReason": (p.stderr or p.stdout).strip()}
    with open(out, encoding="utf-8") as f:
        return json.load(f)


def first_divergence(hot, rust):
    """逐步比较两边的局面摘要；手牌按多重集合比（HotKernel 回放时会规范化手牌顺序）。返回 (步, 字段差异) 或 None。"""
    keys = ["turn", "hp", "maxHp", "block", "energy", "stars", "draw", "discard", "exhaust", "potions", "ended"]
    for i, (h, r) in enumerate(zip(hot, rust)):
        diffs = {}
        both_ended = h.get("ended") and r.get("ended")
        for k in keys:
            if both_ended and k in ("draw", "discard", "exhaust"):
                continue  # 战斗结束那一步，最后打出的牌两边落堆的时点不同，不算分歧
            if h.get(k) != r.get(k):
                diffs[k] = [h.get(k), r.get(k)]
        if not both_ended and sorted(h.get("hand", [])) != sorted(r.get("hand", [])):
            diffs["hand"] = [h.get("hand"), r.get("hand")]
        he = sorted(e for e in h.get("enemies", []) if not e.split(":")[1].startswith("0/"))
        re_ = sorted(e for e in r.get("enemies", []) if not e.split(":")[1].startswith("0/"))
        if he != re_:
            diffs["enemies"] = [he, re_]
        if diffs:
            return i, diffs
    return None


def cmd_convert(a):
    rows = {r["tag"]: r for r in load_rows(os.path.join(a.run, "results.jsonl"))}
    names = manifest_names()
    work = os.path.join(a.work_dir, "conv")
    os.makedirs(work, exist_ok=True)
    tags = sorted(t for t in rows if os.path.exists(os.path.join(a.run, "teacher", t + ".json")))

    def one(tag):
        tf = os.path.join(a.run, "teacher", tag + ".json")
        with open(tf, encoding="utf-8") as f:
            teacher = json.load(f)
        row = rows[tag]
        cs = row.get("cs") or {}
        e = names.get(tag)
        rec = {"tag": tag, "name": e["name"] if e else None, "character": row.get("character"), "encounter": row.get("encounter"),
               "roomType": row.get("roomType"), "startHp": row.get("startHp"), "startPotions": row.get("startPotions"),
               "csharp": {k: cs.get(k) for k in ["judgeWon", "judgeHp", "judgePotions", "judgeActions", "judgeTurn", "searchMs", "nodes",
                                                   "escalationStage", "limitReason", "boundary", "teacherStatus"]},
               "csharpFolded": None, "hotReplayOk": cs.get("teacherStatus") == "ok"}
        j = judged(row, "cs")
        if j:
            rec["csharpFolded"] = j[3]
        if not teacher.get("traces"):
            rec["error"] = teacher.get("error", "无轨迹")
            return rec
        res = {}
        for kind, root in [("root", os.path.join("corpus/restored", e["root"]) if e and e.get("root") else None),
                           ("host", os.path.join("corpus/restored", e["hostRequest"]) if e and e.get("hostRequest") else None)]:
            if root is None or not os.path.exists(root):
                res[kind] = {"ok": False, "failReason": "没有根文件"}
                continue
            res[kind] = run_convert(a.sts2, root, tf, os.path.join(work, f"{tag}.{kind}.json"))
        for kind, r in res.items():
            fo = r.get("finalOutcome")
            v = {"converted": r.get("ok", False), "convertedSteps": r.get("converted"), "total": r.get("total"),
                 "failStep": r.get("failStep"), "failReason": r.get("failReason"),
                 "forcedChoices": r.get("forcedChoices"), "skippedPrompts": r.get("skippedPrompts"),
                 "autoResolvedPrompts": r.get("autoResolvedPrompts")}
            if fo:
                v.update({"won": fo["metricWon"], "finalHp": fo["finalHp"], "potionsUsed": fo["potionsUsed"],
                          "adjustedFinalHp": fo["adjustedFinalHp"], "replayOk": fo["replay"]["ok"]})
                v["matchesCsharp"] = bool(j) and fo["metricWon"] == j[0] and fo["finalHp"] == j[1] and fo["potionsUsed"] == j[2]
            else:
                v["matchesCsharp"] = False
            if r.get("steps") is not None and teacher.get("hotSteps"):
                fd = first_divergence(teacher["hotSteps"], r["steps"])
                if fd:
                    v["firstStateDivergence"] = {"step": fd[0], "diffs": fd[1], "trace": teacher["traces"][fd[0]]}
            rec[kind] = v
        rec["verified"] = bool(rec.get("root", {}).get("matchesCsharp")) and rec["hotReplayOk"]
        rec["hostVerified"] = bool(rec.get("host", {}).get("matchesCsharp"))
        if res.get("root", {}).get("ok"):
            rec["actions"] = res["root"]["actions"]
        if res.get("host", {}).get("ok"):
            rec["hostActions"] = res["host"]["actions"]
        return rec

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        recs = list(ex.map(one, tags))
    ok = sum(1 for r in recs if r.get("verified"))
    hok = sum(1 for r in recs if r.get("hostVerified"))
    print(f"C# 有裁判结局 {len(recs)} 场；HotKernel 轨迹回放一致 {sum(r['hotReplayOk'] for r in recs)}；"
          f"Rust 回放一致（根状态）{ok}；（宿主请求）{hok}")
    for r in recs:
        if not r.get("verified") or not r.get("hostVerified"):
            for kind in ["root", "host"]:
                v = r.get(kind, {})
                print(f"  {r['tag']} [{kind}] 转换 {v.get('converted')} 一致 {v.get('matchesCsharp')} "
                      f"Rust={v.get('won')}/{v.get('finalHp')}/p{v.get('potionsUsed')} C#={r['csharp']['judgeWon']}/{r['csharp']['judgeHp']}/p{r['csharp']['judgePotions']} "
                      f"{v.get('failReason') or ''} {json.dumps(v.get('firstStateDivergence'), ensure_ascii=False)[:600] if v.get('firstStateDivergence') else ''}")
    out = {
        "schemaVersion": 1,
        "notes": ["每场：C# 求解器（HotSearchCoordinator，模组默认设置，30 秒、并行度 4）的路线，转成 Rust 内核的 PlannedAction 序列。",
                  "actions 以 corpus/restored/roots/<name>.json 导入的根为准（柄号同 sts2 audit-divergence）；verified = HotKernel 轨迹回放与 Rust 回放的结局（胜负、终局生命、用药）都与 C# 裁判一致。",
                  "root/host：分别从根状态、从宿主求解请求导入后转换回放的结果；firstStateDivergence 为与 HotKernel 逐步摘要第一处不同的步。",
                  "生成：tools/csharp_teacher.py convert（见 docs/CSHARP-TEACHER-2026-11-30.md）。"],
        "source": {"budgetS": 30, "dop": 4, "csharp": "HotSearchCoordinator（模组默认设置）", "rustKernel": "本分支 sts2 teacher-convert"},
        "summary": {"fights": len(recs), "hotReplayOk": sum(r["hotReplayOk"] for r in recs), "verified": ok, "hostVerified": hok},
        "roots": recs,
    }
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"写入 {a.output}")
    return 0


# ---------------------------------------------------------------- rustroute


def cmd_rustroute(a):
    rows = {r["tag"]: r for r in load_rows(os.path.join(a.run, "results.jsonl"))}
    work = os.path.join(a.work_dir, "rustroute")
    os.makedirs(work, exist_ok=True)
    tags = a.only.split(",") if a.only else sorted(rows)
    for tag in tags:
        rf = os.path.join(a.run, "rustroute", "rust-prod", tag + ".json")
        req = os.path.join(a.run, "requests", "rust-prod", tag + ".json")
        if not os.path.exists(rf):
            continue
        with open(rf, encoding="utf-8") as f:
            rr = json.load(f)
        d = rows[tag].get("rust-prod") or {}
        res = run_convert(a.sts2, req, rf, os.path.join(work, tag + ".json"))
        fd = first_divergence(rr["hotSteps"], res.get("steps") or []) if res.get("steps") else None
        n_hot, n_rust = len(rr["hotSteps"]), len(res.get("steps") or [])
        flag = d.get("status") != "ok" or fd is not None
        if a.only or flag:
            print(f"== {tag}: 状态 {rust_status(rows[tag])}；Rust 回放 {n_rust}/{len(rr['traces'])} 步，HotKernel 走到 {n_hot} 步"
                  f"{'；' + res.get('failReason') if res.get('failReason') else ''}")
            t = rr["terminal"]
            print(f"   Rust 自称终局 hp={t['playerHp']} 胜={t['allEnemiesDead']} 敌血={t['enemyHp']}；裁判回放 {d.get('replayWon')}/{d.get('replayHp')}；"
                  f"拒绝 {d.get('rejectCode')}: {(d.get('rejectDetail') or '')[:200]}")
            if fd:
                i, diffs = fd
                print(f"   第一处状态分歧：第 {i + 1} 步（{rr['traces'][i]['kind']} {rr['traces'][i]['cardId'] or rr['traces'][i]['potionId']}，回合 {rr['traces'][i]['turn']}）")
                for k, v in diffs.items():
                    print(f"     {k}: HotKernel={v[0]}  Rust={v[1]}")
                if i > 0:
                    print(f"   前一步一致的局面：{json.dumps(rr['hotSteps'][i - 1], ensure_ascii=False)}")
            elif n_hot < len(rr["traces"]):
                print(f"   逐步摘要在 HotKernel 走到的 {n_hot} 步内一致；HotKernel 在第 {n_hot + 1} 步停下（{d.get('replayFail')}）")
                if n_hot < len(rr["traces"]):
                    print(f"   该步轨迹：{json.dumps(rr['traces'][n_hot], ensure_ascii=False)[:500]}")
    return 0


# ---------------------------------------------------------------- fidelity


def policy_for(room_type):
    return os.path.join(POL_DIR, "prod-boss.json" if room_type == "Boss" else "prod.json")


def cmd_fidelity(a):
    rows = {r["tag"]: r for r in load_rows(os.path.join(a.run, "results.jsonl"))}
    names = manifest_names()
    work = os.path.join(a.work_dir, "fidelity")
    os.makedirs(work, exist_ok=True)
    tags = a.only.split(",") if a.only else sorted(rows)

    def one(tag):
        e = names.get(tag)
        req = os.path.join("corpus/restored", e["hostRequest"]) if e and e.get("hostRequest") else ""
        if not e or not e.get("root") or not os.path.exists(req):
            return tag, None
        out = os.path.join(work, tag + ".json")
        if not (a.reuse and os.path.exists(out)):
            p = subprocess.run([a.sts2, "teacher-convert", "--fidelity", os.path.join("corpus/restored", e["root"]), req,
                                "--policy", policy_for(rows[tag].get("roomType")), "--json-out", out], capture_output=True, text=True)
            if p.returncode != 0:
                return tag, {"error": p.stderr.strip()}
        with open(out, encoding="utf-8") as f:
            return tag, json.load(f)

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        res = dict(ex.map(one, tags))
    same = [t for t, v in res.items() if v and v.get("sameOutcome")]
    diff = [t for t, v in res.items() if v and "error" not in v and not v.get("sameOutcome")]
    err = [t for t, v in res.items() if v and "error" in v]
    print(f"fidelity: {len(same) + len(diff)} 场可比；结局相同 {len(same)}（其中路线完全相同 {sum(1 for t in same if res[t]['sameRoute'])}），不同 {len(diff)}，出错 {len(err)}；墙钟 {time.time() - t0:.0f} s")
    acts = {}
    for t, v in res.items():
        if v and "error" not in v:
            acts.setdefault((v["root"]["actIndex"], v["host"]["actIndex"]), []).append(t)
    print("幕序号（根状态, 宿主请求）分布：", {f"{k}": len(v) for k, v in acts.items()})
    for t in diff:
        v = res[t]
        print(f"  {t}: 根 {v['root']['adjustedFinalHp']}（{v['root']['won']}）/ 宿主 {v['host']['adjustedFinalHp']}（{v['host']['won']}）幕 {v['root']['actIndex']}→{v['host']['actIndex']}")
    for t in err:
        print(f"  {t}: 出错 {res[t]['error'][:200]}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    return 0


# ---------------------------------------------------------------- audit


def cmd_audit(a):
    with open(a.teacher, encoding="utf-8") as f:
        teacher = json.load(f)
    rows = {r["tag"]: r for r in load_rows(os.path.join(a.run, "results.jsonl"))}
    out_dir = os.path.join(a.work_dir, a.group)
    os.makedirs(out_dir, exist_ok=True)
    todo = []
    for r in teacher["roots"]:
        if not r.get("verified") or not r.get("actions"):
            continue
        row = rows[r["tag"]]
        u = judged(row, "rust-prod")
        gap = r["csharpFolded"] - u[3] if u else None
        if gap is not None and gap <= 0 and not a.all:
            continue
        todo.append((r, gap))
    todo.sort(key=lambda x: -(x[1] if x[1] is not None else 999))
    if a.only:
        keep = set(a.only.split(","))
        todo = [t for t in todo if t[0]["tag"] in keep or t[0]["name"] in keep]
    skip = set(x for x in a.skip.split(",") if x)
    todo = [t for t in todo if t[0]["tag"] not in skip]
    print(f"{a.group}: 待审 {len(todo)} 场（C# 折算更高，或 Rust 无裁判结局）", flush=True)

    refine_names = {t[0]["name"] for t in todo[:a.refine_top]}

    def one(item):
        r, gap = item
        name = r["name"]
        out = os.path.join(out_dir, name + ".json")
        if a.reuse and os.path.exists(out):
            return name, gap, 0, 0.0
        refine = name in refine_names
        # 有宿主请求、且在宿主请求导入的状态上也验证过的场，从宿主请求审计（保留幕序号与地图位置）；否则从根状态。
        req = os.path.join("corpus/restored/host-requests", name + ".json")
        root = req if (r.get("hostVerified") and r.get("hostActions") and os.path.exists(req) and not a.from_root) \
            else os.path.join("corpus/restored/roots", name + ".json")
        cmd = [a.sts2, "teacher-convert", "--audit", root, a.teacher, "--name", name, "--policy", policy_for(r["roomType"]),
               "--json-out", out]
        if not refine or a.no_refine:
            cmd.append("--no-refine")
        t0 = time.time()
        with open(os.path.join(out_dir, name + ".txt"), "w", encoding="utf-8") as log:
            p = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)
        return name, gap, p.returncode, time.time() - t0

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for name, gap, rc, dt in ex.map(one, todo):
            print(f"  {name}（30 秒档差 {gap}）: 退出码 {rc}，{dt:.0f} s", flush=True)
    print(f"完成，墙钟 {time.time() - t0:.0f} s")
    return 0


def cmd_curves(a):
    d = os.path.join(a.work_dir, a.group)
    rows = []
    for f in sorted(os.listdir(d)):
        if f.endswith(".json"):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                rows.append(json.load(fh))
    print(f"{a.group}: {len(rows)} 场；遗憾（参照 − 不限时生产配置）合计 {sum(r['regret'] for r in rows)}")
    no_regret = [r for r in rows if r["regret"] <= 0]
    print(f"不限时生产配置已追平或超过 C# 的场：{len(no_regret)}（{', '.join(r['name'] for r in no_regret)}）")
    print("| 场 | 遗憾 | 参照动作数/回合数 | 第一次达到 k*（回合） | 此后保持（回合） | 曲线最高点 f（k） | 形状 |")
    print("|---|---|---|---|---|---|---|")
    ns = []
    for r in sorted(rows, key=lambda r: -r["regret"]):
        if r["regret"] <= 0:
            continue
        an = r["analysis"]
        pts = {p["k"]: p for p in r["points"]}
        fr, st = an["firstReach"], an["stayFrom"]
        trn = lambda k: pts[k]["turn"] if k in pts else "?"
        print(f"| `{r['name']}` | {r['regret']} | {r['referenceActions']}/{r['referenceTurns']} | {fr}（{trn(fr)}） | {st}（{trn(st)}） | "
              f"{r['bestF']}（{r['bestK']}） | {r['shape']} |")
        ns.append((r["name"], fr, trn(fr), st, trn(st), r["referenceActions"], r["regret"]))
    buckets = {"第1回合内": 0, "第2-3回合": 0, "第4-6回合": 0, "更晚": 0, "只有整条照走": 0}
    for name, fr, tfr, st, tst, n, reg in ns:
        if fr >= n:
            buckets["只有整条照走"] += 1
        elif tfr == 1:
            buckets["第1回合内"] += 1
        elif tfr <= 3:
            buckets["第2-3回合"] += 1
        elif tfr <= 6:
            buckets["第4-6回合"] += 1
        else:
            buckets["更晚"] += 1
    print("「前 N 步照 C# 走就能第一次追上」的 N 所在回合：", buckets)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"rows": ns, "buckets": buckets}, f, ensure_ascii=False, indent=1)
    return 0


# ---------------------------------------------------------------- rustbetter


def act_text(t):
    if t["kind"] == "EndTurn":
        return "结束回合"
    if t["kind"] == "UsePotion":
        return f"药水 {t['potionId']}" + (f" → #{t['targetCombatId']}" if t.get("targetCombatId") else "")
    card = t["cardId"] + ("+" if t["cardUpgradeLevel"] else "")
    ch = "；".join(",".join(c["cardId"] for c in p["cards"]) for p in t["choices"] if p["cards"])
    return f"{card}" + (f" → #{t['targetCombatId']}" if t.get("targetCombatId") else "") + (f" 选[{ch}]" if ch else "")


def turn_slice(traces, turn):
    return [t for t in traces if t["turn"] == turn]


def classify_simple(ct, rt, cturn, rturn):
    if ct["kind"] == "UsePotion" or rt["kind"] == "UsePotion" or \
            sum(t["kind"] == "UsePotion" for t in cturn) != sum(t["kind"] == "UsePotion" for t in rturn):
        return "用药时机"
    if ct["kind"] == "EndTurn" or rt["kind"] == "EndTurn":
        return "结束回合时机"
    if ct["cardId"] == rt["cardId"]:
        if ct.get("targetCombatId") != rt.get("targetCombatId"):
            return "目标选择"
        return "选牌类决策"
    played = lambda ts: sorted(t["cardId"] for t in ts if t["kind"] == "PlayCard")
    if played(cturn) == played(rturn):
        return "出牌顺序"
    return "出牌取舍（攻防/资源/能力，未细分）"


def cmd_rustbetter(a):
    rows = load_rows(os.path.join(a.run, "results.jsonl"))
    out = []
    for r in rows:
        c, u = judged(r, "cs"), judged(r, "rust-prod")
        if not c or not u or u[3] <= c[3] or hit_time(r, "cs") or hit_time(r, "rust-prod"):
            continue
        tag = r["tag"]
        with open(os.path.join(a.run, "teacher", tag + ".json"), encoding="utf-8") as f:
            te = json.load(f)
        with open(os.path.join(a.run, "rustroute", "rust-prod", tag + ".json"), encoding="utf-8") as f:
            ru = json.load(f)
        ctr, rtr = te["traces"], ru["traces"]
        i = next((k for k, (x, y) in enumerate(zip(ctr, rtr)) if act_text(x) != act_text(y)), min(len(ctr), len(rtr)))
        if i >= min(len(ctr), len(rtr)):
            out.append((tag, u[3] - c[3], None))
            continue
        turn = ctr[i]["turn"]
        cturn, rturn = turn_slice(ctr, turn), turn_slice(rtr, turn)
        # 该回合敌人回合后（下一回合第一个动作前）的摘要：取该回合最后一个动作之后
        def after_turn(steps, traces):
            idx = max(k for k, t in enumerate(traces) if t["turn"] == turn)
            s = steps[idx] if idx < len(steps) else steps[-1]
            ehp = sum(int(e.split(":")[1].split("/")[0]) for e in s["enemies"])
            return s["hp"], ehp, sum(1 for t in traces[:idx + 1] if t["kind"] == "UsePotion")
        ch, ce, cp = after_turn(te["hotSteps"], ctr)
        rh, re_, rp = after_turn(ru["hotSteps"], rtr)
        cat = classify_simple(ctr[i], rtr[i], cturn, rturn)
        out.append((tag, u[3] - c[3], {"turn": turn, "k": i + 1, "cs": act_text(ctr[i]), "rust": act_text(rtr[i]), "category": cat,
                                        "csTurnEnd": [ch, ce, cp], "rustTurnEnd": [rh, re_, rp],
                                        "csTurn": [act_text(t) for t in cturn], "rustTurn": [act_text(t) for t in rturn]}))
    print("| 场 | Rust 多出 | 第一处不同（回合，第 k 步） | 类别 | C# | Rust | 该回合后 生命/敌血/累计用药 C# vs Rust |")
    print("|---|---|---|---|---|---|---|")
    cats = {}
    for tag, gain, d in sorted(out, key=lambda x: -x[1]):
        if d is None:
            print(f"| {tag} | {gain} | 路线相同前缀到底 | | | | |")
            continue
        cats.setdefault(d["category"], [0, 0])
        cats[d["category"]][0] += 1
        cats[d["category"]][1] += gain
        print(f"| {tag} | {gain} | {d['turn']}（{d['k']}） | {d['category']} | {d['cs']} | {d['rust']} | "
              f"{d['csTurnEnd'][0]}/{d['csTurnEnd'][1]}/{d['csTurnEnd'][2]} vs {d['rustTurnEnd'][0]}/{d['rustTurnEnd'][1]}/{d['rustTurnEnd'][2]} |")
    print("类别（场数, Rust 多出合计）：", cats)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sts2", default="target/release/sts2")
    ap.add_argument("--run", default="target/lockstep/teacher-t30", help="--versus 的 --out 目录")
    ap.add_argument("--work-dir", default="target/teacher")
    ap.add_argument("--jobs", type=int, default=4)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("versus")
    v.add_argument("--new", default="target/lockstep/teacher-t30/results.jsonl")
    v.add_argument("--old", default="target/lockstep/versus-restored-t30/results.jsonl")
    v.add_argument("--json")
    c = sub.add_parser("convert")
    c.add_argument("-o", "--output", default="corpus/restored/teacher-csharp.json")
    r = sub.add_parser("rustroute")
    r.add_argument("--only")
    fi = sub.add_parser("fidelity")
    fi.add_argument("--only")
    fi.add_argument("--reuse", action="store_true")
    fi.add_argument("--json")
    au = sub.add_parser("audit")
    au.add_argument("--teacher", default="corpus/restored/teacher-csharp.json")
    au.add_argument("--group", default="audit")
    au.add_argument("--all", action="store_true", help="也审 C# 不比 Rust 好的场")
    au.add_argument("--only")
    au.add_argument("--reuse", action="store_true")
    au.add_argument("--no-refine", action="store_true")
    au.add_argument("--from-root", action="store_true", help="一律从根状态审计（与 sts2 audit-divergence 相同的根）")
    au.add_argument("--skip", default="Q010-O041,Q011-O046",
                    help="不审的场：Q010-O041 不限时求解不会结束（故障 1），Q011-O046 的 C# 撞了时间上限")
    au.add_argument("--refine-top", type=int, default=15, help="按 30 秒档差值排序，前几场在关键回合内逐动作细化，其余只算回合边界")
    rb = sub.add_parser("rustbetter", help="Rust 更好的场：两条路线第一处不同的回合与粗分类（不做审计）")
    rb.add_argument("--json")
    cu = sub.add_parser("curves")
    cu.add_argument("--group", default="audit")
    cu.add_argument("--json")
    a = ap.parse_args()
    return {"versus": cmd_versus, "convert": cmd_convert, "rustroute": cmd_rustroute, "fidelity": cmd_fidelity,
            "audit": cmd_audit, "curves": cmd_curves, "rustbetter": cmd_rustbetter}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
