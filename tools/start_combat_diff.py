#!/usr/bin/env python3
"""开战差分对拍：只在开战期间（锁步第 0 步之前）生效的遗物，比较「带 / 不带这件遗物」两局开战后状态的差。

锁步对拍从真游戏开战后的状态 S_0 出发，开战效果已经在 S_0 里，Rust 内核的开战实现（CombatEngine::start_combat
里的 BeforeCombatStart / AfterRoomEntered / 第 1 回合开始）从来没被比过。这里：

  真游戏：同一建局种子、同一牌组与遭遇，各开一局「带遗物 R」与「不带 R」，取两局的 S_0（--export-roots 导出）；
  Rust：  用「不带 R」那局 S_0 里的牌组、遗物、药水、敌人生命构造 `sts2 new` 场景（内核自己开战），
          再加上 R 构造一次，得到 R_with / R_wo；
  比较：  Δlive = S0_with − S0_wo 与 Δrust = R_with − R_wo 在一组实质特征上是否相同。

特征（与锁步的实质层同口径的子集）：玩家生命/最大生命/格挡/能量/星/金币、玩家能力 {ID: 层数}、手牌/抽牌/弃牌/消耗堆
的牌数与牌 ID 多重集合、充能球、药水栏、每个敌人的生命/最大生命/格挡/能力、敌人个数。
差分抵消掉两边建局的共同差异（RNG 起点、手牌顺序等），只剩遗物本身的开战效果。随机效果（随机给牌等）的牌 ID 可能因
RNG 起点不同而不同，单独标出。

  python3 -I tools/start_combat_diff.py pairs  --catalog docs/RELIC-CATALOG-2026-12-01.json -o target/coverage/sc-pairs.json
  （跑宿主：--targeted target/coverage/sc-pairs.json --export-roots DIR --max-turns 1）
  python3 -I tools/start_combat_diff.py compare --roots DIR --sts2 target/release/sts2 -o target/coverage/sc-diff.json
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import lockstep_coverage as lc  # noqa: E402

CHARS = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER"]
ENCS = ["SLIMES_NORMAL", "CULTISTS_NORMAL", "NIBBITS_NORMAL", "INKLETS_NORMAL", "BOWLBUGS_NORMAL", "MYTES_NORMAL"]


def enum_maps():
    src = open(lc.IDS, encoding="utf-8").read()
    m = {}
    for enum in ("CardId", "RelicId", "PotionId", "MonsterId", "CharacterId"):
        m[enum] = {e: v for v, e in lc.parse_enum(src, enum)}
    return m


# 开战条件（读码）：只在首领/精英房生效、要私有计数、要特定牌的遗物
COND = {
    "BATH_ROBES": {"encounter": "CEREMONIAL_BEAST_BOSS"},
    "PANTOGRAPH": {"encounter": "CEREMONIAL_BEAST_BOSS"},
    "SLING_OF_COURAGE": {"encounter": "KNIGHTS_ELITE"},
    "TORMENTOUS_COLLAR": {"encounter": "BYRDONIS_ELITE"},
    "GIRYA": {"relicInts": {"GIRYA": {"_timesLifted": 2}}, "rustFields": {"Girya._timesLifted": 2}},
    "POWER_CELL": {"char": "IRONCLAD", "cards": [{"id": "ANGER", "copies": 3}]},
    "RUNIC_CAPACITOR": {"char": "DEFECT"},
    "VENERABLE_TEA_SET": {"relicBools": {"VENERABLE_TEA_SET": {"GainEnergyInNextCombat": True}},
                          "rustFields": {"VenerableTeaSet._isArmed": True}},
    "FAKE_VENERABLE_TEA_SET": {"relicBools": {"FAKE_VENERABLE_TEA_SET": {"GainEnergyInNextCombat": True}},
                               "rustFields": {"FakeVenerableTeaSet._isArmed": True}},
    "JEWELED_MASK": {"cards": [{"id": "INFLAME", "copies": 2}], "char": "IRONCLAD"},
    "BOOMING_CONCH": {"encounter": "KNIGHTS_ELITE"},
    # 初始遗物重复：「带」局在真游戏里会被去重，Rust 场景会放两件，避开以该遗物为初始遗物的角色
    "RING_OF_THE_SNAKE": {"char": "IRONCLAD"},
    "BURNING_BLOOD": {"char": "SILENT"},
    "CRACKED_CORE": {"char": "IRONCLAD"},
}


def pairs(catalog, only=None, chars=None):
    """每件开战期遗物两组（不同角色/遭遇）× 带/不带。"""
    scen = []
    rows = [r for r in catalog["relics"] if (r["id"] in only) if only is not None] if only is not None else \
        [r for r in catalog["relics"] if r.get("preS0Only")]
    for n, r in enumerate(rows):
        cond = COND.get(r["id"], {})
        for v in range(2):
            ch = (chars or CHARS)[(n + v) % len(chars or CHARS)]
            if "char" in cond:
                ch = cond["char"]
            enc = ENCS[(n * 2 + v) % len(ENCS)]
            seed = f"SC{r['id'][:10]}{v}"
            base = {"char": ch, "encounter": enc, "seedStr": seed, "hp": 60, "maxHp": 100, "maxTurns": 1,
                    "act": 0, "keepStarter": True, "potions": ["FIRE_POTION", "BLOCK_POTION"]}
            base.update({k: x for k, x in cond.items() if k not in ("relicInts", "relicBools", "rustFields")})
            w = {**base, "tag": f"sc_{r['id']}_{v}_with", "relics": [r["id"]]}
            for k in ("relicInts", "relicBools"):
                if k in cond:
                    w[k] = cond[k]
            scen.append(w)
            scen.append({**base, "tag": f"sc_{r['id']}_{v}_wo", "relics": []})
    return {"scenarios": scen}


def scenario_from_root(s, maps, extra_relic=None):
    ent = lambda x: x.split(".", 1)[1] if x and "." in x else x  # noqa: E731
    cards = {c["handle"]: c for c in s["cards"]}
    p = s["player"]
    deck = []
    for h in p["deckHandles"]:
        c = cards[h]
        o = {"id": maps["CardId"][ent(c["cardId"])]}
        if c.get("upgradeLevel"):
            o["upgrades"] = c["upgradeLevel"]
        deck.append(o)
    relics = [maps["RelicId"][ent(r["relicId"])] for r in s["relics"]]
    if extra_relic:
        rf = COND.get(extra_relic, {}).get("rustFields")
        relics.append({"id": maps["RelicId"][extra_relic], "privateFields": rf} if rf else maps["RelicId"][extra_relic])
    potions = [maps["PotionId"][ent(x["potionId"])] if isinstance(x, dict) and x.get("potionId") else
               (maps["PotionId"][ent(x)] if isinstance(x, str) else None) for x in p["potionSlots"]]
    enemies = []
    for h in s["enemyHandles"]:
        c = next(c for c in s["creatures"] if c.get("handle") == h)
        enemies.append({"id": maps["MonsterId"][ent(c["monsterId"])], "hp": c["currentHp"], "maxHp": c["maxHp"]})
    pc = next(c for c in s["creatures"] if not c.get("monsterId"))
    return {
        "seed": s["runRngSeed"], "character": maps["CharacterId"][ent(s["characterId"])], "roomType": s.get("roomType", "Monster"),
        "ascension": s.get("ascension", 0), "encounterId": ent(s.get("encounterId")),
        "actIndex": 0, "totalFloor": s.get("totalFloor", 1), "currentHp": pc["currentHp"], "maxHp": pc["maxHp"],
        "maxEnergy": p["maxEnergy"], "gold": p["gold"], "deck": deck, "relics": relics,
        "potions": potions, "potionSlots": len(p["potionSlots"]), "enemies": enemies,
    }


def features(s):
    ent = lambda x: x.split(".", 1)[1] if x and "." in x else x  # noqa: E731
    cards = {c["handle"]: c for c in s["cards"]}
    p = s["player"]
    pc = next(c for c in s["creatures"] if not c.get("monsterId"))
    f = {"hp": pc["currentHp"], "maxHp": pc["maxHp"], "block": pc["block"], "energy": p["energy"],
         "stars": p.get("stars", 0), "gold": p["gold"], "orbCapacity": p.get("orbCapacity", 0), "maxEnergy": p.get("maxEnergy"),
         "pets": [next((c["currentHp"], c["maxHp"], ent(c.get("monsterId"))) for c in s["creatures"] if c.get("handle") == h)
                  for h in s.get("petHandles", [])],
         "powers": {ent(x["powerId"]): x["amount"] for x in pc["powers"]},
         "orbs": [ent(o.get("orbId")) for o in p.get("orbs", [])],
         "potions": [ent(x.get("potionId")) if isinstance(x, dict) else ent(x) for x in p["potionSlots"]]}
    for pile in ("hand", "draw", "discard", "exhaust"):
        ids = [ent(cards[h]["cardId"]) + ("+" if cards[h].get("upgradeLevel") else "") for h in p[pile + "Handles"]]
        f[pile + "N"] = len(ids)
        f[pile] = dict(Counter(ids))
    # 牌上的外加关键词与临时费用（GhostSeed 的虚无、JeweledMask 的本场免费等）
    allh = [h for pile in ("hand", "draw", "discard", "exhaust") for h in p[pile + "Handles"]]
    kw, cost = Counter(), Counter()
    for h in allh:
        c = cards[h]
        for k in c.get("keywordsAddedFromOutside") or []:
            kw[f"{ent(c['cardId'])}:{k}"] += 1
        for k in ("temporaryFreeThisTurn", "temporaryFreeUntilPlayed", "temporaryFreeThisCombat"):
            if c.get(k):
                cost[f"{ent(c['cardId'])}:{k}"] += 1
        # temporaryCostOverride* 是费用修正的另一种表示（锁步的 ignore.txt 也忽略），只比本地费用修正本身
        if c.get("localEnergyModifiers"):
            # FreeThisCombat 与 SetThisCombat(0) 是同一修正的两种写法（都是本场绝对 0 费；原版 SetToFreeThisCombat = SetThisCombat(0)）
            mods = [({**m, "kind": "SetThisCombat"} if m.get("kind") == "FreeThisCombat" else m) for m in c["localEnergyModifiers"]]
            cost[f"{ent(c['cardId'])}:localMods={json.dumps(mods, sort_keys=True)}"] += 1
    f["keywordsAdded"] = dict(kw)
    f["costMods"] = dict(cost)
    en = []
    for h in s["enemyHandles"]:
        c = next(c for c in s["creatures"] if c.get("handle") == h)
        en.append({"id": ent(c["monsterId"]), "hp": c["currentHp"], "maxHp": c["maxHp"], "block": c["block"],
                   "powers": {ent(x["powerId"]): x["amount"] for x in c["powers"]}})
    f["enemies"] = en
    return f


def delta(a, b, path=""):
    """a − b：数值相减，字典逐键（缺键当 0/空），列表按位置。只返回非零差。"""
    out = {}
    if isinstance(a, dict) or isinstance(b, dict):
        a, b = a or {}, b or {}
        for k in sorted(set(a) | set(b)):
            d = delta(a.get(k, 0 if isinstance(b.get(k), (int, float)) or isinstance(a.get(k), (int, float)) else None),
                      b.get(k, 0 if isinstance(a.get(k), (int, float)) or isinstance(b.get(k), (int, float)) else None), f"{path}.{k}")
            out.update(d)
        return out
    if isinstance(a, list) or isinstance(b, list):
        a, b = a or [], b or []
        if all(isinstance(x, (dict,)) for x in a + b):
            for i in range(max(len(a), len(b))):
                out.update(delta(a[i] if i < len(a) else None, b[i] if i < len(b) else None, f"{path}[{i}]"))
            return out
        return {} if a == b else {path: [a, b]}
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return {} if a == b else {path: a - b}
    return {} if a == b else {path: [a, b]}


def run_new(sts2, sc):
    with tempfile.TemporaryDirectory() as td:
        ip, op = os.path.join(td, "sc.json"), os.path.join(td, "out.json")
        json.dump(sc, open(ip, "w"))
        r = subprocess.run([sts2, "new", ip, "-o", op], capture_output=True, text=True)
        if r.returncode != 0:
            return None, (r.stderr or r.stdout).strip()[:300]
        return json.load(open(op)), None


def compare(roots, sts2):
    maps = enum_maps()
    files = sorted(glob.glob(os.path.join(roots, "*.json")))
    by = {}
    for f in files:
        m = re.search(r"explicit_\d+_sc_(.+)_(\d)_(with|wo)\.json$", os.path.basename(f))
        if m:
            by.setdefault((m.group(1).upper(), m.group(2)), {})[m.group(3)] = f
    res = []
    for (rid, v), d in sorted(by.items()):
        row = {"relic": rid, "variant": v}
        if "with" not in d or "wo" not in d:
            row["status"] = "缺一局"
            res.append(row)
            continue
        sw, so = json.load(open(d["with"])), json.load(open(d["wo"]))
        dl = delta(features(sw), features(so))
        sc_wo = scenario_from_root(so, maps)
        # 「带」局的遗物清单 = 「不带」局 + 目标遗物（初始遗物两局相同）
        sc_w = scenario_from_root(so, maps, extra_relic=rid)
        rw, e1 = run_new(sts2, sc_w)
        ro, e2 = run_new(sts2, sc_wo)
        if e1 or e2:
            row.update(status="Rust 建局失败", error=e1 or e2, liveDelta=dl)
            res.append(row)
            continue
        dr = delta(features(rw), features(ro))
        base = delta(features(ro), features(so))
        # 牌堆里的牌 ID 受 RNG 起点影响：只比牌数，ID 差另列
        pile_id = lambda k: re.match(r"\.(hand|draw|discard|exhaust)\.", k)  # noqa: E731
        core_l = {k: x for k, x in dl.items() if not pile_id(k)}
        core_r = {k: x for k, x in dr.items() if not pile_id(k)}
        row.update(liveDelta=dl, rustDelta=dr, baselineDiff=base,
                   status="一致" if core_l == core_r and dl == dr else
                   ("一致（牌 ID 不同）" if core_l == core_r else ("真游戏无变化" if not dl and dr else "不一致")))
        if not dl and not dr:
            row["status"] = "两边都无变化"
        res.append(row)
    return res


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pairs"); p.add_argument("--catalog", required=True); p.add_argument("--only"); p.add_argument("-o", required=True)
    c = sub.add_parser("compare"); c.add_argument("--roots", required=True); c.add_argument("--sts2", required=True); c.add_argument("-o", required=True)
    a = ap.parse_args()
    if a.cmd == "pairs":
        res = pairs(json.load(open(a.catalog)), set(a.only.split(",")) if a.only else None)
        json.dump(res, open(a.o, "w"), ensure_ascii=False, indent=1)
        print(f"scenarios={len(res['scenarios'])}")
    else:
        res = compare(a.roots, a.sts2)
        json.dump(res, open(a.o, "w"), ensure_ascii=False, indent=1)
        print(json.dumps(Counter(r["status"] for r in res), ensure_ascii=False))


if __name__ == "__main__":
    main()
