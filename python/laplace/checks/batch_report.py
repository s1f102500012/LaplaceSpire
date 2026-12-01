"""汇总一批 runner 运行：逐局结局、战斗终局摘要一致率、对不上的类、发散 / 重解次数、分项耗时、非求解占比。

python3 -m laplace.checks.batch_report DIR
"""
import collections
import glob
import json
import os
import sys


def main():
    d = sys.argv[1]
    b = json.load(open(os.path.join(d, "batch-summary.json")))
    rows = b["runs"]
    print("| 角色 | 种子 | 结局 | 幕-层 | 死因 | 战斗 | 对不上场次 | 发散场次 | 中止 / 错误 | 墙钟 s | 求解 s | 回放 s | 局外步 s | RSS MB |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        end = "通关" if r.get("won") else ("中止" if r.get("aborted") or r.get("error") or r.get("crash") else ("死亡" if r.get("screen") == "game_over" else r.get("screen")))
        print(f"| {r.get('character')} | {r.get('seed')} | {end} | {r.get('act')}-{r.get('floor')} | {r.get('death') or ''} | {r.get('combats')} | {r.get('mismatch_combats')} | {r.get('divergent_combats')} | {(r.get('aborted') or r.get('error') or r.get('crash') or '')[:80]} | {r.get('wall_s')} | {round((r.get('solve_ms') or 0)/1000,2)} | {round((r.get('replay_ms') or 0)/1000,2)} | {round((r.get('macro_ms') or 0)/1000,2)} | {r.get('rss_mb')} |")
    lab = collections.Counter()
    n = ok = div = res = cont = 0
    aborts = []
    t = collections.Counter()
    for f in glob.glob(os.path.join(d, "logs", "*.combat.jsonl")):
        for line in open(f):
            c = json.loads(line)
            n += 1
            ok += bool(c.get("terminal_summary_ok"))
            div += bool(c.get("divergence"))
            res += c.get("resolves") or 0
            cont += c.get("lost_continuations") or 0
            for m in c.get("mismatch", []):
                lab[m] += 1
            if c.get("abort"):
                aborts.append((c["combat_id"], c["abort"][:200]))
            for k, v in (c.get("t") or {}).items():
                t[k] += v
    wall = sum(r.get("wall_s") or 0 for r in rows)
    solve = sum(r.get("solve_ms") or 0 for r in rows) / 1000
    print()
    print(json.dumps({"runs": len(rows), "combats": n, "terminal_summary_ok": ok, "terminal_summary_rate": round(ok / n, 4) if n else None,
                      "divergent_combats": div, "resolves": res, "lost_continuations": cont, "mismatch_classes": lab,
                      "combat_aborts": aborts, "wall_s_sum": round(wall, 1), "solve_s_sum": round(solve, 1),
                      "non_solve_share": round(1 - solve / wall, 4) if wall else None,
                      "mean_wall_s_per_run": round(wall / len(rows), 2) if rows else None,
                      "combat_time_ms": {k: round(v, 1) for k, v in t.items()}, "batch": b["summary"]}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
