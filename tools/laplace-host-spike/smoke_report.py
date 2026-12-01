#!/usr/bin/env python3
"""整局冒烟的汇总：读 OUT/runs.jsonl、OUT/fights.jsonl、OUT/roots/，打印三张汇总表（按角色、按战斗、对不上的清单），
写 OUT/roots/manifest.json（语料清单）与 OUT/report.json。

用法: python3 -I tools/laplace-host-spike/smoke_report.py target/laplace-smoke
"""
import collections
import json
import os
import statistics
import sys


def load(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def main(out):
    runs = load(os.path.join(out, "runs.jsonl"))
    # 同一局有多条时取最后一条（续跑补的「宿主崩溃」不会与真结果并存）
    runs = list({r["runId"]: r for r in runs}.values())
    fights = load(os.path.join(out, "fights.jsonl"))
    rep = {}

    # ---- 按角色 ----
    print("## 按角色\n")
    print("| 角色 | 局数 | 结束方式 | 走到（幕-层，按局） | 平均房间 | 平均用时 s |")
    print("|---|---|---|---|---|---|")
    by_char = collections.defaultdict(list)
    for r in runs:
        by_char[r.get("character") or r["runId"].split("-")[1]].append(r)
    for ch, rs in sorted(by_char.items()):
        ends = collections.Counter(r["end"] for r in rs)
        reach = ", ".join(f"{r.get('act','?')}-{r.get('actFloor','?')}" for r in sorted(rs, key=lambda r: r["runId"]))
        rooms = statistics.mean([r.get("rooms", 0) for r in rs])
        sec = statistics.mean([r.get("sec", 0) for r in rs])
        print(f"| {ch} | {len(rs)} | {', '.join(f'{k} {v}' for k, v in ends.most_common())} | {reach} | {rooms:.1f} | {sec:.1f} |")
    print("\n### 逐局\n")
    print("| 局 | 结束 | 幕 | 本幕层 | 总层 | 房间 | 战斗（胜） | 原因 / 死因 | 开战生命 | 用时 s |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in sorted(runs, key=lambda r: r["runId"]):
        print(f"| {r['runId']} | {r['end']} | {r.get('act','')} | {r.get('actFloor','')} | {r.get('floor','')} | {r.get('rooms','')} | "
              f"{r.get('fights','')}（{r.get('fightsWon','')}） | {(r.get('reason') or '')[:120]} | {r.get('lastFightStartHp','')} | {r.get('sec','')} |")
    rep["runs"] = len(runs)
    rep["ends"] = collections.Counter(r["end"] for r in runs)

    # ---- 按战斗 ----
    print("\n## 按战斗\n")
    print(f"总场数 {len(fights)}；终局摘要比较了的 {sum(1 for f in fights if f.get('terminalCompared'))} 场；"
          f"有在线重解的 {sum(1 for f in fights if (f.get('resolves') or 0) > 0)} 场。\n")
    print("| 房间类型 | 场数 | 真游戏胜 | 胜率 | 求解器自称胜 | 求解耗时中位 ms | 90 分位 | 最大 | 节点中位 |")
    print("|---|---|---|---|---|---|---|---|---|")
    by_rt = collections.defaultdict(list)
    for f in fights:
        by_rt[f["roomType"]].append(f)
    for rt in ["Monster", "Elite", "Boss"] + [k for k in by_rt if k not in ("Monster", "Elite", "Boss")]:
        fs = by_rt.get(rt)
        if not fs:
            continue
        won = sum(1 for f in fs if f.get("liveWon"))
        claim = sum(1 for f in fs if f.get("claimWon"))
        ms = [f["solveMs"] for f in fs if "solveMs" in f]
        nodes = [f["nodes"] for f in fs if isinstance(f.get("nodes"), int)]
        print(f"| {rt} | {len(fs)} | {won} | {won / len(fs):.1%} | {claim} | {pct(ms, .5)} | {pct(ms, .9)} | {max(ms) if ms else ''} | {pct(nodes, .5)} |")
    by_act = collections.Counter((f["act"], f["roomType"]) for f in fights)
    print("\n按幕：" + "；".join(f"第{a}幕 {rt} {n}" for (a, rt), n in sorted(by_act.items())))
    nowin = [f for f in fights if f.get("claimWon") is False]
    print(f"\n### 求解器找不到胜路的场次（{len(nowin)}）\n")
    print("| 局 | 幕 | 层 | 房间 | 遭遇 | 开战生命 | 真游戏结局 | 求解 ms | 节点 |")
    print("|---|---|---|---|---|---|---|---|---|")
    for f in nowin:
        print(f"| {f['runId']} | {f['act']} | {f['floor']} | {f['roomType']} | {f['encounter']} | {f.get('startHp')}/{f.get('startMaxHp')} | "
              f"{f.get('live', f.get('status'))} | {f.get('solveMs')} | {f.get('nodes')} |")
    rep["fights"] = len(fights)

    # ---- 对不上的清单 ----
    print("\n## 内核与真游戏对不上\n")
    cls = collections.defaultdict(list)
    for f in fights:
        for m in f.get("mismatch") or []:
            cls[m].append(f)
    if not cls:
        print("（没有）")
    for c, fs in sorted(cls.items(), key=lambda kv: -len(kv[1])):
        ex = fs[0]
        seg = next((s for s in ex.get("segments", []) if c in (s.get("mismatch") or []) or f"回放:{s.get('status')}" == c), None)
        detail = ""
        if seg:
            detail = json.dumps(seg.get("terminalDiffs") or {"stop": seg.get("stop"), "stopStep": seg.get("stopStep")}, ensure_ascii=False)[:300]
        mdir = os.path.join(out, "mismatch", ex["runId"])
        repro = ""
        if os.path.isdir(mdir):
            cands = sorted(d for d in os.listdir(mdir) if d.startswith(f"{ex['floor']:02d}-{ex['encounter']}"))
            if cands:
                repro = os.path.join("mismatch", ex["runId"], cands[0])
        print(f"- **{c}**：{len(fs)} 场；例 {ex['runId']} 第{ex['act']}幕 {ex['floor']} 层 {ex['encounter']}；复现 `{repro}`；{detail}")
    rep["mismatch"] = {c: len(fs) for c, fs in cls.items()}

    # ---- 外壳 ----
    print("\n## 外壳层面\n")
    for r in sorted(runs, key=lambda r: r["runId"]):
        if r["end"] not in ("死亡", "通关"):
            print(f"- {r['runId']}：{r['end']} — {r.get('reason')}")
    ev = collections.Counter(e for r in runs for e in r.get("events") or [])
    print(f"\n见过的事件（{len(ev)} 种）：" + "、".join(f"{k}×{v}" for k, v in sorted(ev.items())))
    untracked = collections.Counter(x.split("=")[0] for f in fights for x in f.get("relicCountersUntracked") or [])
    if untracked:
        print("\n未追踪的遗物跨战计数：" + "、".join(f"{k}×{v}" for k, v in untracked.most_common()))
    cmpstats = [f["cmpStats"] for f in fights if f.get("cmpStats")]
    if cmpstats:
        print(f"\n比较量：跑局级流消耗合计 {sum(c['rngRunConsumed'] for c in cmpstats)}（{sum(1 for c in cmpstats if c['rngRunConsumed'] > 0)} 场非零），"
              f"玩家级流消耗非零 {sum(1 for c in cmpstats if c['rngPlayerConsumed'] > 0)} 场，遗物计数比较项 {sum(c['relicCounters'] for c in cmpstats)}，"
              f"牌组私有数值比较项 {sum(c['deckFields'] for c in cmpstats)}，牌组牌合计 {sum(c['deck'] for c in cmpstats)} 张")

    # ---- 语料 ----
    roots_dir = os.path.join(out, "roots")
    entries = []
    if os.path.isdir(roots_dir):
        for run in sorted(os.listdir(roots_dir)):
            d = os.path.join(roots_dir, run)
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".meta.json"):
                    meta = json.load(open(os.path.join(d, fn), encoding="utf-8"))
                    meta["path"] = f"{run}/{fn[:-len('.meta.json')]}.json"
                    entries.append(meta)
    fight_by_root = {f.get("root"): f for f in fights if f.get("root")}
    for e in entries:
        f = fight_by_root.get(f"roots/{e['path']}")
        if f:
            e["liveWon"] = f.get("liveWon")
            e["claim"] = f.get("claim")
            e["mismatch"] = f.get("mismatch")
    agg = {
        "total": len(entries),
        "byCharacter": collections.Counter(e["character"] for e in entries),
        "byAct": collections.Counter(str(e["act"]) for e in entries),
        "byRoomType": collections.Counter(e["roomType"] for e in entries),
        "byCharacterActRoom": collections.Counter(f"{e['character']}/{e['act']}/{e['roomType']}" for e in entries),
        "distinctEncounters": len({e["encounter"] for e in entries}),
    }
    manifest = {
        "description": "整局冒烟的战斗根语料：每局每场战斗开战第 1 回合可操作时抓的根状态（可直接 sts2 bench / step-host），v0.114.0、进阶 10。",
        "gameVersion": "0.114.0", "summary": agg, "roots": entries,
    }
    if os.path.isdir(roots_dir):
        with open(os.path.join(roots_dir, "manifest.json"), "w", encoding="utf-8") as fo:
            json.dump(manifest, fo, ensure_ascii=False, indent=1)
    print(f"\n## 语料\n\n战斗根 {agg['total']} 个，不同遭遇 {agg['distinctEncounters']} 种。")
    print("按角色：" + "、".join(f"{k} {v}" for k, v in sorted(agg["byCharacter"].items())))
    print("按幕：" + "、".join(f"第{k}幕 {v}" for k, v in sorted(agg["byAct"].items())))
    print("按房间类型：" + "、".join(f"{k} {v}" for k, v in sorted(agg["byRoomType"].items())))
    print("\n| 角色 | 第1幕 普/精/首 | 第2幕 普/精/首 | 第3幕 普/精/首 |")
    print("|---|---|---|---|")
    for ch in sorted(agg["byCharacter"]):
        cells = []
        for a in (1, 2, 3):
            cells.append("/".join(str(agg["byCharacterActRoom"].get(f"{ch}/{a}/{rt}", 0)) for rt in ("Monster", "Elite", "Boss")))
        print(f"| {ch} | {' | '.join(cells)} |")
    rep["corpus"] = agg
    with open(os.path.join(out, "report.json"), "w", encoding="utf-8") as fo:
        json.dump(rep, fo, ensure_ascii=False, indent=1, default=dict)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "target/laplace-smoke")
