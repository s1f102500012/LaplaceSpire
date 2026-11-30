"""M1：把全部卡牌提升成 IR，写 target/transpile-pilot/ir/cards.json，并输出覆盖率统计。

用法：python3 extract.py <ast 目录> <输出目录>
"""
import collections
import json
import os
import sys

import astlib as A
import lift

POOL_NAMES = {
    "IroncladCardPool": "Ironclad", "SilentCardPool": "Silent", "DefectCardPool": "Defect",
    "RegentCardPool": "Regent", "NecrobinderCardPool": "Necrobinder", "FoolCardPool": "Fool",
    "ColorlessCardPool": "Colorless", "CurseCardPool": "Curse", "StatusCardPool": "Status",
    "EventCardPool": "Event", "TokenCardPool": "Token", "QuestCardPool": "Quest", "DeprecatedCardPool": "Deprecated",
}


def pools(ast_dir):
    d = A.load(os.path.join(ast_dir, "cardpools.json"))
    out = {}
    for c in d["classes"]:
        m = A.find_method(c, "GenerateAllCards")
        if not m:
            continue
        for n in A.walk(m["body"]):
            if n.get("k") == "call" and n["f"].get("n") == "Card" and n["f"].get("targs"):
                out[n["f"]["targs"][0]] = POOL_NAMES.get(c["name"], c["name"])
    return out


def main():
    ast_dir, out_dir = sys.argv[1], sys.argv[2]
    os.makedirs(out_dir, exist_ok=True)
    pm = pools(ast_dir)
    cards = A.load(os.path.join(ast_dir, "cards.json"))["classes"]
    out = []
    for c in cards:
        if "abstract" in c["modifiers"]:
            continue
        out.append(lift.lift_card(c, pm.get(c["name"], "?")))
    with open(os.path.join(out_dir, "cards.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    pots_path = os.path.join(ast_dir, "potions.json")
    if os.path.exists(pots_path):
        pots = [lift.lift_potion(c) for c in A.load(pots_path)["classes"] if "abstract" not in c["modifiers"]]
        with open(os.path.join(out_dir, "potions.json"), "w", encoding="utf-8") as f:
            json.dump(pots, f, ensure_ascii=False, indent=1)
        has = [x for x in pots if x["on_play"] is not None]
        print(f"potions {len(pots)}, with OnUse {len(has)}, structurally complete {sum(1 for x in has if not x['issues'])}")
    by_pool = collections.defaultdict(lambda: [0, 0])
    cats = collections.Counter()
    cat_cards = collections.defaultdict(set)
    for c in out:
        ok = not c["issues"]
        by_pool[c["pool"]][0] += 1
        by_pool[c["pool"]][1] += ok
        for i in c["issues"]:
            key = f"{i['cat']}｜{i['detail']}"
            cats[key] += 1
            cat_cards[i["cat"]].add(c["id"])
    tot = sum(v[0] for v in by_pool.values())
    okn = sum(v[1] for v in by_pool.values())
    print(f"cards {tot}, structurally complete {okn} ({okn / tot:.1%})")
    for p, (n, k) in sorted(by_pool.items(), key=lambda x: -x[1][0]):
        print(f"  {p:12s} {k:4d}/{n:4d}")
    print("failure categories (cards):")
    for cat, s in sorted(cat_cards.items(), key=lambda x: -len(x[1])):
        print(f"  {len(s):4d} {cat}")
    if "-v" in sys.argv:
        for k, v in cats.most_common():
            print(f"    {v:4d} {k}")


if __name__ == "__main__":
    main()
