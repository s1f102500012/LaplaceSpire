"""汇总 M0 基线评测：按策略、按策略 × 角色输出 Markdown 表。

python3 -m laplace.eval.summarize DIR [DIR ...] [--json OUT.json]

读 DIR 下（递归）全部 runs-*.jsonl；同一（角色, 种子, 策略）有多条时取最后一条。
- 结局分三类：通关、死亡、中止（外壳中止 / 协议错误 / 驱动崩溃）。中止的局不算死亡也不算通关；
  其中 route_replay_mismatch（求解器路线回放对不上，另一个任务在修）单独计数。
- 通关率给两种分母：全部局、去掉中止的局。
- 死亡位置：幕 × 房型（精英 / 首领 / 普通 / 事件）。
"""
import argparse
import collections
import glob
import json
import os
import sys

ROOM_ZH = {"Elite": "精英", "Boss": "首领", "Monster": "普通", "Event": "事件"}


def load(dirs):
    rows = {}
    for d in dirs:
        for f in sorted(glob.glob(os.path.join(d, "**", "runs-*.jsonl"), recursive=True)):
            for line in open(f):
                r = json.loads(line)
                rows[(r.get("character"), r.get("seed"), r.get("policy"))] = r
    return list(rows.values())


def outcome(r):
    if r.get("crash"):
        return "aborted"
    if r.get("won"):
        return "won"
    if r.get("aborted") or r.get("error") or r.get("abort_category"):
        return "aborted"
    if r.get("screen") == "game_over":
        return "died"
    return "aborted"


def abort_reason(r):
    txt = " ".join(str(r.get(k) or "") for k in ("abort_category", "aborted", "error", "crash"))
    if "route_replay_mismatch" in txt:
        return "route_replay_mismatch"
    if (r.get("steps") or 0) >= 4000 and not txt.strip():
        return "max_steps（驱动步数上限，策略死循环）"
    return (r.get("abort_category") or (r.get("error") or "").split(":")[0] or ("crash" if r.get("crash") else "")
            or str(r.get("aborted") or "")[:60] or "unknown")


def death_where(r):
    room = ROOM_ZH.get(r.get("death_room_type"), r.get("death_room_type") or "?")
    return f"第{r.get('act')}幕-{room}"


def stats(rows):
    n = len(rows)
    oc = collections.Counter(outcome(r) for r in rows)
    ab = collections.Counter(abort_reason(r) for r in rows if outcome(r) == "aborted")
    rrm = ab.get("route_replay_mismatch", 0)
    fin = [r for r in rows if outcome(r) != "aborted"]
    mean = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    return {
        "runs": n, "won": oc["won"], "died": oc["died"], "aborted": oc["aborted"], "rrm": rrm,
        "win_rate": round(oc["won"] / n, 3) if n else None,
        "win_rate_excl_abort": round(oc["won"] / len(fin), 3) if fin else None,
        "mean_floor": mean([r.get("floor") or 0 for r in fin]),
        "mean_combats": mean([r.get("combats") or 0 for r in fin]),
        "mean_deck": mean([r.get("deck_size") or 0 for r in fin]),
        "mean_wall_s": mean([r.get("wall_s") or 0 for r in rows if r.get("wall_s")]),
        "deaths": collections.Counter(death_where(r) for r in rows if outcome(r) == "died"),
        "abort_reasons": ab,
        "fallbacks": sum((collections.Counter(r.get("policy_stats") or {}) for r in rows), collections.Counter()),
    }


def table(groups, title_cols):
    head = "| " + " | ".join(title_cols) + " | 局数 | 通关 | 死亡 | 中止（其中路线回放对不上） | 通关率 | 通关率（去掉中止） | 平均层数 | 平均战斗数 | 终局牌组 | 平均墙钟 s |"
    sep = "|" + "---|" * (len(title_cols) + 10)
    lines = [head, sep]
    for key, s in groups:
        key = key if isinstance(key, tuple) else (key,)
        lines.append("| " + " | ".join(str(k) for k in key) +
                     f" | {s['runs']} | {s['won']} | {s['died']} | {s['aborted']}（{s['rrm']}） | {pct(s['win_rate'])} | {pct(s['win_rate_excl_abort'])}"
                     f" | {s['mean_floor']} | {s['mean_combats']} | {s['mean_deck']} | {s['mean_wall_s']} |")
    return "\n".join(lines)


def pct(x):
    return "-" if x is None else f"{x * 100:.1f}%"


POL_ORDER = ["Balanced", "GreedyElite", "ThinDeck", "EpsilonExplore", "simple-v1"]
CHAR_ORDER = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"]


def order(xs, ref):
    return sorted(xs, key=lambda x: (ref.index(x) if x in ref else len(ref), str(x)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    rows = load(a.dirs)
    by_pol = collections.defaultdict(list)
    by_pc = collections.defaultdict(list)
    for r in rows:
        by_pol[r.get("policy")].append(r)
        by_pc[(r.get("policy"), r.get("character"))].append(r)
    pols = order(by_pol, POL_ORDER)
    out = {}
    print("### 按策略\n")
    print(table([(p, stats(by_pol[p])) for p in pols], ["策略"]))
    print("\n### 按策略 × 角色\n")
    keys = sorted(by_pc, key=lambda k: (order(pols, POL_ORDER).index(k[0]), CHAR_ORDER.index(k[1]) if k[1] in CHAR_ORDER else 99))
    print(table([(k, stats(by_pc[k])) for k in keys], ["策略", "角色"]))
    print("\n### 死亡位置（局数）\n")
    places = sorted({w for p in pols for w in stats(by_pol[p])["deaths"]})
    print("| 策略 | " + " | ".join(places) + " |")
    print("|---|" + "---|" * len(places))
    for p in pols:
        d = stats(by_pol[p])["deaths"]
        print(f"| {p} | " + " | ".join(str(d.get(w, 0)) for w in places) + " |")
    print("\n### 中止原因与策略兜底计数\n")
    for p in pols:
        s = stats(by_pol[p])
        out[p] = {k: (dict(v) if isinstance(v, collections.Counter) else v) for k, v in s.items()}
        rrm_share = s["rrm"] / s["runs"] if s["runs"] else 0
        flag = "  **（路线回放对不上超过一成）**" if rrm_share > 0.1 else ""
        print(f"- {p}：中止 {dict(s['abort_reasons'])}{flag}；兜底 / 扰动 / 护栏 {dict(sorted(s['fallbacks'].items()))}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"by_policy": out,
                       "by_policy_char": {f"{k[0]}|{k[1]}": {kk: (dict(v) if isinstance(v, collections.Counter) else v)
                                                              for kk, v in stats(by_pc[k]).items()} for k in keys}},
                      f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
