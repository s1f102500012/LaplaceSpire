"""回归自检：「进了战斗房却没开战」与「旧回合循环没结束」时外壳明确中止，而不是回到地图（docs/host/event-sweep.md 第 3.3 节的兜底）。

python3 -m laplace.checks.combat_not_started --out DIR [--run IRONCLAD:CNS1]

用调试命令 debug_stall_turn_loop 模拟老问题的机理（战斗管理器记的上一场回合循环永远不结束，之后每场战斗都在
WaitForPreviousTurnLoopToFinish 里等），一个进程一个场景：
  control   不模拟：走进战斗格是 combat 界面（对照，兜底不能误报）
  enter     模拟后走进战斗格：中止，类别 combat_not_started（不是 map）
  restore   模拟后恢复地图快照：中止，类别 stale_turn_loop；之后 step 报 run_aborted
  peek      模拟后在地图上 peek nodes：peek 报 run_aborted，这一局中止（combat_not_started 或 stale_turn_loop）
  reset     模拟后同进程 reset 新局：新局开局即中止，类别 stale_turn_loop（回合循环是进程级的，换局也带着）
"""
import argparse
import json
import os

from ..host_client.client import Shell, ShellError
from ..host_client import guard


def walk_first_room(sh, ch, seed):
    r = sh.call("reset", character=ch, seed=seed, include_save=False)
    n = 0
    while not (r["screen"] == "map" and r["observation"]["map"].get("current")) and n < 200:
        r = sh.call("solve_combat", preset="auto") if r["screen"] == "combat" else sh.call("step", action=r["legal_actions"][0]["key"])
        if r["screen"] == "map" and not r["observation"]["map"].get("current"):
            r = sh.call("step", action=r["legal_actions"][0]["key"])
        n += 1
    return r


def combat_key(r):
    for a in r["legal_actions"]:
        if a.get("pointType") in ("Monster", "Elite"):
            return a["key"]
    return None


def scenario(out, name, ch, seed):
    res = {"scenario": name}
    with Shell(os.path.join(out, f"shell-{name}.stderr.log")) as sh:
        r = walk_first_room(sh, ch, seed)
        key = combat_key(r)
        res["combat_key"] = key
        if key is None:
            res["ok"] = False
            res["note"] = "第二格没有战斗格可走，换种子"
            return res
        sh.call("snapshot", slot="s0")
        if name != "control":
            sh.call("debug_stall_turn_loop")
        try:
            if name in ("control", "enter"):
                r = sh.call("step", action=key)
                res["screen"] = r["screen"]
                res["abort_category"] = r.get("abort_category")
                res["ok"] = r["screen"] == "combat" if name == "control" else (r["screen"] == "aborted" and r.get("abort_category") == "combat_not_started")
            elif name == "restore":
                r = sh.call("restore", slot="s0")
                res["screen"] = r["screen"]
                res["abort_category"] = r.get("abort_category")
                code = None
                try:
                    sh.call("step", action=key)
                except ShellError as e:
                    code = e.code
                res["step_after"] = code
                res["ok"] = r["screen"] == "aborted" and r.get("abort_category") == "stale_turn_loop" and code == "run_aborted"
            elif name == "peek":
                code = None
                try:
                    sh.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])
                except ShellError as e:
                    code = e.code
                    res["message"] = e.message[:300]
                o = sh.call("observe")
                end = o["observation"].get("end") or {}
                res["peek_error"] = code
                res["screen"] = o["screen"]
                res["abort_category"] = end.get("abortCategory")
                res["ok"] = code == "run_aborted" and o["screen"] == "aborted" and res["abort_category"] in ("combat_not_started", "stale_turn_loop")
            elif name == "reset":
                r = sh.call("reset", character=ch, seed=seed + "B", include_save=False)
                res["screen"] = r["screen"]
                res["abort_category"] = r.get("abort_category")
                res["ok"] = r["screen"] == "aborted" and r.get("abort_category") == "stale_turn_loop"
        except ShellError as e:
            res["error"] = f"{e.code}: {e.message[:300]}"
            res["ok"] = False
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--run", default="IRONCLAD:CNS1")
    ap.add_argument("--only", default=None, help="只跑名字里含这个子串的场景")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    ch, seed = a.run.split(":")
    rows = []
    with guard.Guard("combat_not_started") as g:
        for name in ("control", "enter", "restore", "peek", "reset"):
            if a.only and a.only not in name:
                continue
            row = scenario(out, name, ch, seed)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            rows.append(row)
    res = {"ok": all(r["ok"] for r in rows) and g.ok, "passed": sum(r["ok"] for r in rows), "total": len(rows), "guard_ok": g.ok, "rows": rows}
    json.dump(res, open(os.path.join(out, "combat_not_started.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps({k: res[k] for k in ("ok", "passed", "total", "guard_ok")}, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
