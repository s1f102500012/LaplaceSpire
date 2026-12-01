"""核对束搜索结果有没有被「进了战斗房却没开战」污染（docs/plan/macro-beam-v0-results.md 第 3 节、docs/host/event-sweep.md 第 3.3 节）。

python3 -m laplace.search.audit DIR [DIR...]

逐颗种子、逐条分支（含被淘汰的）：地图动作进的是战斗房（peek 报的房型 Monster / Elite / Boss）就必须有一场战斗；
另外统计按中止处理的「走进地图格直接回到地图」（map_move_no_room）、开战选牌（战斗之前紧挨着的 card_select）
与带 CHOICES_PARADOX 的分支，以及最终轨迹重走是否与搜索时一致。
"""
import glob
import json
import os
import sys

COMBAT_ROOMS = ("Monster", "Elite", "Boss")


def audit_seed(sd):
    L = [json.loads(l) for l in open(os.path.join(sd, "layers.jsonl"))]
    s = json.load(open(os.path.join(sd, "summary.json")))
    rooms = no_combat = aborted_no_room = opening_select = paradox = died_on_entry = 0
    bad = []
    for r in L:
        for x in r["survivors"] + r["pruned"] + r["won"]:
            acts = x.get("room_actions") or []
            if x.get("map_room_type") in COMBAT_ROOMS:
                rooms += 1
                di = x.get("death_info") or {}
                if "combat:solve" not in acts and di.get("reason") != "map_move_no_room":
                    if di.get("status") == "dead" and di.get("room") == "CombatRoom":
                        died_on_entry += 1       # 进房开战前就死了（残血时开战效果致死），不是没开战
                    else:
                        no_combat += 1
                        bad.append(x["branch_id"])
            if (x.get("death_info") or {}).get("reason") == "map_move_no_room":
                aborted_no_room += 1
            for i, k in enumerate(acts[:-1]):
                if k.startswith("card_select:") and acts[i + 1] == "combat:solve":
                    opening_select += 1
                    break
            if "CHOICES_PARADOX" in ((x.get("state_after") or {}).get("relics") or []):
                paradox += 1
    return {"seed": os.path.relpath(sd), "combat_rooms": rooms, "combat_rooms_without_combat": no_combat, "bad_branches": bad[:10],
            "map_move_no_room": aborted_no_room, "died_on_combat_entry": died_on_entry, "branches_with_opening_select": opening_select,
            "branches_with_choices_paradox": paradox, "trajectory_replay_ok": (s.get("trajectory_replay") or {}).get("ok"),
            "clean": no_combat == 0 and aborted_no_room == 0 and bool((s.get("trajectory_replay") or {}).get("ok"))}


def main():
    allok = True
    for d in sys.argv[1:]:
        for sp in sorted(glob.glob(os.path.join(d, "*", "*", "*", "summary.json"))):
            r = audit_seed(os.path.dirname(sp))
            allok &= r["clean"]
            print(json.dumps(r, ensure_ascii=False))
    print(json.dumps({"all_clean": allok}))
    return 0 if allok else 1


if __name__ == "__main__":
    sys.exit(main())
