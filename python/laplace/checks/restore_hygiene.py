"""回归自检：restore 前后的日志与状态串扰、close_logs、战斗日志的敌人 / 回合字段（docs/plan/integration-dec02.md 的 C / D / E 条）。

python3 -m laplace.checks.restore_hygiene --out DIR [--run IRONCLAD:HYG1] [--run2 SILENT:HYG2]

一个外壳进程里依次查：
  D  步号随快照还原：地图上快照 S0（观测 step = k）→ 再走几步 → 恢复 S0 → 观测 step 回到 k；导出 / 导入的快照数据带 stepNo。
  C1 restore 清掉 peek 记录：S0 上 peek → 恢复 S0 → step，这一步的局外轨迹记录 peek_used 为假。
  E  战斗日志有 end_enemies / end_enemy_hp / end_enemy_max_hp / end_enemy_hp_ratio / turns_played、is_non_final_act3_boss（非首领为假）。
  C2 close_logs 写尾记并关文件：之后再 step，日志文件大小不变；另开一局（带 log_dir）再 restore 成第一局的导出数据，
     第二局的日志被关掉（有尾记），之后的 step 不再写进第二局的文件。
"""
import argparse
import json
import os

from ..host_client.client import Shell
from ..host_client import guard


def walk_to_map_after_room(sh, r, limit=200):
    n = 0
    while not (r["screen"] == "map" and r["observation"]["map"].get("current")) and n < limit:
        r = sh.call("solve_combat", preset="auto") if r["screen"] == "combat" else sh.call("step", action=r["legal_actions"][0]["key"])
        if r["screen"] == "map" and not r["observation"]["map"].get("current"):
            r = sh.call("step", action=r["legal_actions"][0]["key"])
        n += 1
    return r


def lines(p):
    with open(p) as f:
        return [json.loads(x) for x in f if x.strip()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--run", default="IRONCLAD:HYG1")
    ap.add_argument("--run2", default="SILENT:HYG2")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    ch, seed = a.run.split(":")
    ch2, seed2 = a.run2.split(":")
    logs1, logs2 = os.path.join(out, "logs1"), os.path.join(out, "logs2")
    res, checks = {}, {}
    with guard.Guard("restore_hygiene") as g:
        with Shell(os.path.join(out, "shell.stderr.log")) as sh:
            r = sh.call("reset", character=ch, seed=seed, include_save=False, run_id="R1", log_dir=logs1)
            r = walk_to_map_after_room(sh, r)
            k = r["observation"]["step"]
            snap = sh.call("snapshot", slot="s0", export=True)
            checks["D_export_has_stepNo"] = snap["data"].get("stepNo") == k
            # C1：peek 之后恢复，再 step
            sh.call("peek", queries=[{"kind": "nodes", "combat_rewards": False}])
            r = sh.call("restore", slot="s0")
            checks["D_restore_step_equal"] = r["observation"]["step"] == k
            r = sh.call("step", action=r["legal_actions"][0]["key"])
            m1 = os.path.join(logs1, "R1.macro.jsonl")
            last = [x for x in lines(m1) if x.get("kind") == "step"][-1]
            checks["C1_no_stale_peek"] = last["peek_used"] is False and last["step"] == k
            # D：多走几步再恢复，步号回到 k
            for _ in range(3):
                if r["screen"] == "combat":
                    r = sh.call("solve_combat", preset="auto")
                else:
                    r = sh.call("step", action=r["legal_actions"][0]["key"])
            res["step_before_restore"] = r["observation"]["step"]
            r = sh.call("restore", slot="s0")
            checks["D_restore_after_steps"] = r["observation"]["step"] == k and res["step_before_restore"] > k
            # E：再打一场，看战斗日志的新字段
            n = 0
            while r["screen"] != "combat" and n < 40:
                r = sh.call("step", action=r["legal_actions"][0]["key"])
                n += 1
            if r["screen"] == "combat":
                cl = sh.call("solve_combat", preset="auto")["combat_log"]
                res["combat_fields"] = {x: cl.get(x) for x in ("end_enemy_hp", "end_enemy_max_hp", "end_enemy_hp_ratio", "turns_played",
                                                              "is_non_final_act3_boss", "live_won")}
                res["end_enemies"] = cl.get("end_enemies")
                checks["E_fields"] = (isinstance(cl.get("end_enemies"), list) and isinstance(cl.get("turns_played"), int)
                                      and cl["turns_played"] >= 1 and isinstance(cl.get("end_enemy_hp_ratio"), (int, float))
                                      and cl.get("is_non_final_act3_boss") is False)
            else:
                checks["E_fields"] = False
            # C2：close_logs
            cr = sh.call("close_logs")
            sz = os.path.getsize(m1)
            tail = lines(m1)[-1]
            r = sh.call("restore", slot="s0")
            r = sh.call("step", action=r["legal_actions"][0]["key"])
            checks["C2_close_logs"] = cr.get("closed") is True and tail.get("kind") == "end" and os.path.getsize(m1) == sz
            # C2：另一局 + 恢复成第一局的导出数据 → 第二局的日志关掉
            r = sh.call("reset", character=ch2, seed=seed2, include_save=False, run_id="R2", log_dir=logs2)
            r = sh.call("step", action=r["legal_actions"][0]["key"])
            m2 = os.path.join(logs2, "R2.macro.jsonl")
            r = sh.call("restore", data=snap["data"])
            sz2 = os.path.getsize(m2)
            tail2 = lines(m2)[-1]
            r = sh.call("step", action=r["legal_actions"][0]["key"])
            checks["C2_cross_run_restore_closes"] = tail2.get("kind") == "end" and os.path.getsize(m2) == sz2
            res["step_after_data_restore_and_step"] = r["observation"]["step"]
            checks["D_cross_process_data_step"] = r["observation"]["step"] == k + 1
            res["handle"] = sh.call("stats").get("handle")
    res["checks"] = checks
    res["ok"] = all(checks.values())
    res["guard_ok"] = g.ok
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] and g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
