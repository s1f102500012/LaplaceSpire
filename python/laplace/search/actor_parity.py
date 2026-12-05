"""--policy-actor 的逐步对账：束宽 1、--no-fork 的束搜索最终分支 vs 策略单趟 tau=0（laplace/rl/rollout.play_game）。

    python3 -m laplace.search.actor_parity --beam-dir <cli run 的 --out> --ckpt <检查点目录> \\
        --seed DRX-DEFECT-101 [--character DEFECT --mode Dread --asc 10] --out <输出目录>

做法：在 guard.Guard 的存档保护里起 1 个外壳，用 play_game 原样打一局（外壳包一层，只记下每一步发出的动作：
step 记动作键、solve_combat 记 "combat:solve"）；束搜索那边从 layers.jsonl 沿 summary.final_branch_id 的父链拼出
整局动作序列（每个节点的 room_actions，含进房的地图动作与 combat:solve）。逐步比较动作序列，另比较结局（通关、层数）。
策略输入 v4 的检查点（wants_peek）单趟带 peek=True（与束搜索一样在 PEEK_SCREENS 的策略步取外壳预看）。
结果写 <out>/parity.json 并打印；第一个不同的位置记 first_diff。
"""
from __future__ import annotations

import argparse
import json
import os
import sys


class RecShell:
    """外壳代理：转发全部调用，记下每一步发出的动作。"""

    def __init__(self, sh):
        self.sh = sh
        self.actions = []

    def call(self, cmd, **kw):
        if cmd == "step":
            self.actions.append(kw.get("action"))
        elif cmd == "solve_combat":
            self.actions.append("combat:solve")
        return self.sh.call(cmd, **kw)


def beam_chain_actions(beam_seed_dir):
    """束搜索单颗种子的输出目录 → (动作序列, summary)。沿 final_branch_id 的父链拼各节点的 room_actions。"""
    with open(os.path.join(beam_seed_dir, "summary.json")) as f:
        summ = json.load(f)
    recs = {}
    with open(os.path.join(beam_seed_dir, "layers.jsonl")) as f:
        for line in f:
            L = json.loads(line)
            for grp in ("survivors", "won", "pruned"):
                for r in L.get(grp) or []:
                    recs[r["branch_id"]] = r
    chain = []
    bid = summ.get("final_branch_id")
    while bid is not None:
        r = recs[bid]
        chain.append(r)
        bid = r.get("parent_id")
    acts = []
    for r in reversed(chain):
        acts += r.get("room_actions") or []
    return acts, summ


def first_diff(a, b):
    for i in range(max(len(a), len(b))):
        x = a[i] if i < len(a) else None
        y = b[i] if i < len(b) else None
        if x != y:
            return {"index": i, "beam": x, "rollout": y, "beam_ctx": a[max(0, i - 3):i + 2], "rollout_ctx": b[max(0, i - 3):i + 2]}
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--beam-dir", required=True, help="cli run 的 --out（种子目录在 <mode>/<character>/<seed> 下）")
    ap.add_argument("--ckpt", required=True, help="检查点目录（含 policy.npz）或导出前缀")
    ap.add_argument("--seed", required=True)
    ap.add_argument("--character", default="DEFECT")
    ap.add_argument("--mode", default="Dread")
    ap.add_argument("--asc", type=int, default=10)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    from ..data import holdout
    holdout.check([a.seed], "actor_parity 种子")
    from ..host_client import guard
    from ..host_client.runner import _close_quietly, _new_shell
    from ..rl.rollout import play_game
    from .policy_actor import get_model, resolve_prefix, wants_peek

    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    seed_dir = os.path.join(os.path.abspath(a.beam_dir), a.mode, a.character, a.seed)
    beam_acts, summ = beam_chain_actions(seed_dir)
    prefix = resolve_prefix(os.path.abspath(a.ckpt))
    with open(os.path.join(os.path.abspath(a.beam_dir), "catalog.json")) as f:
        catalog = json.load(f)       # 与束搜索同一份静态目录
    peek = wants_peek(get_model(prefix, catalog))
    with guard.Guard(f"actor-parity {out}") as g:
        sh = _new_shell(out, 0)
        try:
            rs = RecShell(sh)
            game, _ = play_game(rs, a.seed, prefix, 0.0, catalog, mode=a.mode, asc=a.asc, record=False, character=a.character,
                                peek=peek)
        finally:
            _close_quietly(sh)
    roll_acts = rs.actions
    res = {"seed": a.seed, "beam_steps": len(beam_acts), "rollout_steps": len(roll_acts),
           "actions_identical": beam_acts == roll_acts, "first_diff": first_diff(beam_acts, roll_acts),
           "beam": {"won": summ.get("won"), "act": summ.get("best_act"), "floor": summ.get("best_floor"),
                    "final_status": summ.get("final_status"), "combats_solved": summ.get("total_combats_solved"),
                    "peek": (summ.get("policy_beam") or {}).get("peek")},
           "rollout": {k: game.get(k) for k in ("won", "act", "floor", "max_floor", "combats", "policy_steps", "error", "aborted",
                                                 "wall_s", "peek_n", "peek_err")},
           "guard_ok": g.ok}
    res["outcome_identical"] = (bool(res["beam"]["won"]), res["beam"]["floor"]) == (bool(game.get("won")), game.get("floor"))
    with open(os.path.join(out, "parity.json"), "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False))
    if not g.ok:
        print("存档比对有差异：\n" + "\n".join(g.report), file=sys.stderr)
        return 2
    return 0 if res["actions_identical"] and res["outcome_identical"] else 1


if __name__ == "__main__":
    sys.exit(main())
