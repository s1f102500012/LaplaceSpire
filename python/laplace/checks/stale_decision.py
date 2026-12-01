"""回归自检：peek 进战斗房时挂起的开战决策点，在恢复快照后不能把同一进程之后的战斗房「吞掉」。

python3 -m laplace.checks.stale_decision --out DIR [--run IRONCLAD:STALE1]

复现的是束搜索试跑里查出的外壳问题（docs/plan/macro-beam-v0-results.md 第 3 节）：带 TOASTY_MITTENS（回合开始从手牌选一张消耗）
时在地图上 peek nodes，peek 进战斗房 → 回合开始挂起选牌 → peek 恢复快照时这个选牌只被置空、等它的旧任务一直挂着；
之后在同一进程里恢复别的快照、走进战斗房，房间直接被当成走完（界面回到地图，没有开战）。
做法：走完第一个房间 → 地图上快照 S0 → 调试命令拿 TOASTY_MITTENS → peek nodes → 恢复 S0 → 走进一个战斗格，必须是 combat 界面。
"""
import argparse
import json
import os

from ..host_client.client import Shell
from ..host_client import guard


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--run", default="IRONCLAD:STALE1")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    ch, seed = a.run.split(":")
    res = {}
    with guard.Guard("stale_decision") as g:
        with Shell(os.path.join(out, "shell.stderr.log")) as sh:
            r = sh.call("reset", character=ch, seed=seed, include_save=False)
            n = 0
            # 走到第一张地图，再走完一个房间（调试命令要求至少走过一格）
            while not (r["screen"] == "map" and r["observation"]["map"].get("current")) and n < 200:
                r = sh.call("solve_combat", preset="auto") if r["screen"] == "combat" else sh.call("step", action=r["legal_actions"][0]["key"])
                if r["screen"] == "map" and not r["observation"]["map"].get("current"):
                    r = sh.call("step", action=r["legal_actions"][0]["key"])
                n += 1
            sh.call("snapshot", slot="s0")
            nodes = sh.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])["results"][0]["nodes"]
            combat = [x["coord"] for x in nodes if x.get("roomType") in ("Monster", "Elite")]
            res["combat_nodes_before"] = combat
            sh.call("debug_grant_relic", relic="TOASTY_MITTENS")
            pk = sh.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])["results"][0]["nodes"]
            res["peek_with_mittens"] = [(x["coord"], x.get("roomType"), x.get("screen")) for x in pk]
            sh.call("restore", slot="s0")
            r = sh.call("step", action=f"map:{combat[0]}") if combat else None
            res["screen_after_move"] = r["screen"] if r else None
            res["ok"] = bool(combat) and r["screen"] == "combat"
            res["abandonedDecisions"] = sh.call("stats").get("abandonedDecisions")
    res["guard_ok"] = g.ok
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] and g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
