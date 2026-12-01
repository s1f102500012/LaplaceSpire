"""peek 一致性自检：peek 读到的未来信息与随后实走看到的完全一致。

- 地图界面：peek nodes（含强制结束战斗读奖励），然后照策略实走：进房后的房间信息（房型、遭遇、事件与选项、商店货架、宝箱遗物、休息处选项）
  与 peek 里那一格逐项比较；是战斗就实打（solve_combat），战后奖励组与 peek 的奖励比较（强制结束战斗的已知差别：逃跑 / 偷钱 / 看战斗过程的遗物）。
- 事件界面：peek event_options，然后照策略选一个，实走后的生命 / 金币 / 牌组 / 遗物 / 药水与 peek 里那个选项的 after 比较。
- 每次 peek 之后外壳自己核对恢复后的整份存档与 peek 前逐字相同（restoredIdentical）。

python3 -m laplace.checks.peek_consistency --out DIR [--runs ...] [--max-peeks 40]
"""
import argparse
import json
import os

from ..host_client.client import Shell
from ..host_client import guard
from ..policies.simple import SimplePolicy
from .common import done, advance


def brief(obs):
    p = obs["player"]
    deck = [c["id"] + (f"+{c['upgrades']}" if c["upgrades"] else "") for c in p["deck"]]
    return {"hp": p["hp"], "maxHp": p["maxHp"], "gold": p["gold"], "deck": deck,
            "relics": [r["id"] for r in p["relics"]], "potions": p["potionSlots"]}


def norm_rewards(rs):
    out = []
    for r in rs:
        r = dict(r)
        r.pop("taken", None)
        out.append(r)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", default="IRONCLAD:PEEK1,SILENT:PEEK2,DEFECT:PEEK3,REGENT:PEEK4,NECROBINDER:PEEK5,FOOL:PEEK6")
    ap.add_argument("--max-peeks", type=int, default=40)
    ap.add_argument("--max-steps", type=int, default=400)
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    rows = []
    with guard.Guard("peek_consistency") as g:
        with Shell(os.path.join(out, "shell.stderr.log")) as sh:
            for ch, seed in [tuple(x.split(":", 1)) for x in a.runs.split(",")]:
                pol = SimplePolicy()
                resp = sh.call("reset", character=ch, seed=seed, ascension=10, include_save=False)
                steps = 0
                while not done(resp) and steps < a.max_steps and len(rows) < a.max_peeks:
                    screen = resp["screen"]
                    if screen == "map":
                        pk = sh.call("peek", queries=[{"kind": "nodes", "combat_rewards": True}])
                        nodes = {n["coord"]: n for n in pk["results"][0]["nodes"]}
                        key = pol.act(resp)
                        coord = key.split(":", 1)[1]
                        resp = sh.call("step", action=key)
                        steps += 1
                        actual = {"screen": resp["screen"], "room": resp["observation"]["run"]["room"],
                                  "roomType": resp["observation"]["run"]["roomType"]}
                        sc = resp["observation"]["screen"]
                        exp = nodes.get(coord, {})
                        diffs = []
                        for k in ("screen", "room", "roomType"):
                            if exp.get(k) != actual[k]:
                                diffs.append(f"{k}: peek {exp.get(k)} 实走 {actual[k]}")
                        if sc.get("encounter") and exp.get("encounter") != sc.get("encounter"):
                            diffs.append(f"encounter: peek {exp.get('encounter')} 实走 {sc.get('encounter')}")
                        if sc.get("event") and exp.get("event") != sc.get("event"):
                            diffs.append(f"event: peek {exp.get('event')} 实走 {sc.get('event')}")
                        if sc["kind"] == "shop" and exp.get("shop") != sc.get("shop"):
                            diffs.append("shop 货架不同")
                        if sc["kind"] == "treasure" and exp.get("treasureRelics") != sc.get("relics"):
                            diffs.append(f"treasure: peek {exp.get('treasureRelics')} 实走 {sc.get('relics')}")
                        row = {"run": f"{ch}:{seed}", "kind": "nodes", "coord": coord, "screen": actual["screen"],
                               "restored": pk.get("restoredIdentical"), "diffs": diffs}
                        if resp["screen"] == "combat" and "combatRewards" in exp:
                            resp = sh.call("solve_combat", preset="auto")
                            steps += 1
                            rew = resp["observation"]["screen"].get("rewards") if resp["screen"] == "rewards" else []
                            pr = exp["combatRewards"].get("rewards", [])
                            if resp["screen"] == "game_over":
                                row["combat_rewards_skipped"] = "实打时死亡，没有奖励可比"
                            else:
                                row["combat_rewards_equal"] = norm_rewards(pr) == norm_rewards(rew or [])
                            if row.get("combat_rewards_equal") is False:
                                row["combat_rewards"] = {"peek": pr, "actual": rew, "encounter": sc.get("encounter")}
                        rows.append(row)
                        print(json.dumps(row, ensure_ascii=False), flush=True)
                        continue
                    if screen == "event" and sum(1 for x in resp["legal_actions"] if x["kind"] == "event") > 1:
                        try:
                            pk = sh.call("peek", queries=[{"kind": "event_options"}])
                        except Exception as e:
                            rows.append({"run": f"{ch}:{seed}", "kind": "event_options", "error": str(e)})
                            resp, _ = advance(sh, resp, pol)
                            steps += 1
                            continue
                        opts = {o["action"]: o for o in pk["results"][0]["options"]}
                        key = pol.act(resp)
                        resp = sh.call("step", action=key)
                        steps += 1
                        got = brief(resp["observation"])
                        exp = opts.get(key, {}).get("after")
                        row = {"run": f"{ch}:{seed}", "kind": "event_options", "event": resp["observation"].get("screen", {}).get("event"),
                               "action": key, "restored": pk.get("restoredIdentical"), "equal": exp == got,
                               "screen_equal": opts.get(key, {}).get("screen") == resp["screen"]}
                        if not row["equal"]:
                            row["peek"] = exp
                            row["actual"] = got
                        rows.append(row)
                        print(json.dumps(row, ensure_ascii=False), flush=True)
                        continue
                    resp, _ = advance(sh, resp, pol)
                    steps += 1
    node_rows = [r for r in rows if r["kind"] == "nodes"]
    ev_rows = [r for r in rows if r["kind"] == "event_options" and "error" not in r]
    summ = {
        "peeks": len(rows), "nodes": len(node_rows), "node_room_equal": sum(1 for r in node_rows if not r["diffs"]),
        "combat_rewards_checked": sum(1 for r in node_rows if "combat_rewards_equal" in r),
        "combat_rewards_skipped_died": sum(1 for r in node_rows if "combat_rewards_skipped" in r),
        "combat_rewards_equal": sum(1 for r in node_rows if r.get("combat_rewards_equal")),
        "event_options": len(ev_rows), "event_equal": sum(1 for r in ev_rows if r["equal"]),
        "event_errors": sum(1 for r in rows if r["kind"] == "event_options" and "error" in r),
        "restored_identical": sum(1 for r in rows if r.get("restored")), "guard_ok": g.ok,
    }
    json.dump({"summary": summ, "rows": rows, "guard": g.report}, open(os.path.join(out, "peek-consistency.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False))
    return 0 if g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
