"""快照一致性自检：在若干房间边界（地图界面）做「快照 → 走原路 A → 恢复 → 走另一分支 B → 恢复 → 照 A 的动作再走 A'」，
比较 A 与 A' 每一步之后的整份存档指纹逐字相同；另做跨进程：进程 1 导出快照数据 → 进程 2 载入 → 照 A 的动作走，指纹逐字相同。

python3 -m laplace.checks.snapshot_consistency --out DIR [--runs IRONCLAD:SNAP1,SILENT:SNAP2] [--boundaries 20] [--steps 12]
"""
import argparse
import json
import os

from ..host_client.client import Shell
from ..host_client import guard
from ..policies.simple import SimplePolicy
from .common import walk, done, clone, advance, fp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", default="IRONCLAD:SNAP1,SILENT:SNAP2,DEFECT:SNAP3,REGENT:SNAP4,NECROBINDER:SNAP5,FOOL:SNAP6")
    ap.add_argument("--boundaries", type=int, default=20)
    ap.add_argument("--steps", type=int, default=12)
    ap.add_argument("--every", type=int, default=3, help="每隔几个地图界面取一个边界")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    runs = [tuple(x.split(":", 1)) for x in a.runs.split(",")]
    per_run = max(1, -(-a.boundaries // len(runs)))
    results = []
    with guard.Guard("snapshot_consistency") as g:
        sh = Shell(os.path.join(out, "shell-a.stderr.log"))
        sh2 = Shell(os.path.join(out, "shell-b.stderr.log"))
        try:
            for ch, seed in runs:
                pol = SimplePolicy()
                resp = sh.call("reset", character=ch, seed=seed, ascension=10, include_save=False)
                maps = taken = 0
                while not done(resp) and taken < per_run and len(results) < a.boundaries:
                    if resp["screen"] == "map":
                        maps += 1
                        if maps % a.every == 0:
                            snap = sh.call("snapshot", slot="b", export=True)
                            f0 = fp(sh)
                            pol_a = clone(pol)
                            ra, traj_a = walk(sh, resp, pol_a, a.steps)
                            sh.call("restore", slot="b")
                            ok0 = fp(sh) == f0
                            # 分支 B：地图选另一格（有的话），之后照策略走
                            legal = sh.call("legal_actions")["legal_actions"]
                            alt = [x["key"] for x in legal if x["kind"] == "map"]
                            pol_b = clone(pol)
                            rbb = sh.call("observe")
                            rbb["legal_actions"] = legal
                            rbb["screen"] = "map"
                            traj_b = []
                            if len(alt) > 1:
                                rbb = sh.call("step", action=alt[-1])
                                traj_b.append(("map", alt[-1], fp(sh)))
                            rbb, more = walk(sh, rbb, pol_b, a.steps - len(traj_b))
                            traj_b += more
                            r1 = sh.call("restore", slot="b")
                            ra2, traj_a2 = walk(sh, r1, clone(pol), len(traj_a), keys=traj_a)
                            same = [x[2] for x in traj_a] == [x[2] for x in traj_a2]
                            # 跨进程
                            r2 = sh2.call("restore", data=snap["data"])
                            ok2 = fp(sh2) == f0
                            _, traj_x = walk(sh2, r2, clone(pol), len(traj_a), keys=traj_a)
                            same_x = [x[2] for x in traj_a] == [x[2] for x in traj_x]
                            row = {"run": f"{ch}:{seed}", "map_index": maps, "steps": len(traj_a), "restore_identical": ok0,
                                   "branch_diverged": [x[2] for x in traj_b] != [x[2] for x in traj_a], "replay_identical": same,
                                   "cross_process_restore_identical": ok2, "cross_process_identical": same_x,
                                   "first_diff": next((i for i, (x, y) in enumerate(zip(traj_a, traj_a2)) if x != y), None)}
                            results.append(row)
                            taken += 1
                            print(json.dumps(row, ensure_ascii=False), flush=True)
                            # 回到边界，接着照策略往下走
                            resp = sh.call("restore", slot="b")
                    resp, _ = advance(sh, resp, pol)
        finally:
            sh.close()
            sh2.close()
    ok = all(r["restore_identical"] and r["replay_identical"] and r["cross_process_identical"] and r["cross_process_restore_identical"] for r in results)
    summ = {"boundaries": len(results), "all_identical": ok, "guard_ok": g.ok,
            "replay_identical": sum(r["replay_identical"] for r in results), "cross_process_identical": sum(r["cross_process_identical"] for r in results)}
    json.dump({"summary": summ, "rows": results, "guard": g.report}, open(os.path.join(out, "snapshot-consistency.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False))
    return 0 if ok and g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
