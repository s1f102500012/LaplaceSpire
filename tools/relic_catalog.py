#!/usr/bin/env python3
"""遗物分类表：按原版（反编译）源码把每件遗物的覆写钩子归类，给出「效果确实发生了」的判定信号。

  python3 -I tools/relic_catalog.py --decompiled <反编译源码根目录> -o docs/RELIC-CATALOG-2026-12-01.json

只读源码、只输出事实性元数据（遗物 ID、覆写的钩子名、计数字段名、被别处引用的模块名、分类与判定信号），
不摘录源码。分类规则见 docs/RELIC-COVERAGE-2026-12-01.md 第 1 节。
"""
import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IDS = os.path.join(ROOT, "sts2-types", "src", "generated_ids.rs")

# 钩子 → 类别。类别名（中文表头见文档）：
#   start 战斗开始  turn_start 回合开始  turn_end 回合结束  card 出牌  pile 抽牌/弃牌/消耗/洗牌/生成
#   damage 受伤/掉血/格挡/击杀  passive 被动数值修正（Modify*/Try*/Should*）  event 其他战斗内事件（药水、能力、充能球、星……）
#   end 战斗结束时（胜利/结算）  out 战斗外（商店、休息处、奖励、地图、拾取）
HOOKS = {
    "start": ["BeforeCombatStart", "BeforeCombatStartLate", "AfterCreatureAddedToCombat"],
    "turn_start": ["AfterSideTurnStart", "AfterSideTurnStartLate", "BeforeSideTurnStart", "AfterPlayerTurnStart",
                   "AfterPlayerTurnStartEarly", "AfterPlayerTurnStartLate", "AfterEnergyReset", "AfterEnergyResetLate",
                   "BeforeHandDraw", "BeforeHandDrawLate", "AfterAutoPrePlayPhaseEntered",
                   "AfterAutoPrePlayPhaseEnteredEarly", "AfterAutoPrePlayPhaseEnteredLate"],
    "turn_end": ["BeforeSideTurnEnd", "BeforeSideTurnEndEarly", "BeforeSideTurnEndVeryEarly", "AfterSideTurnEnd",
                 "AfterSideTurnEndLate", "BeforeFlush", "BeforeFlushLate", "AfterFlush", "AfterTakingExtraTurn",
                 "AfterAutoPostPlayPhaseEntered"],
    "card": ["BeforeCardPlayed", "AfterCardPlayed", "AfterCardPlayedLate", "BeforeCardAutoPlayed", "AfterEnergySpent",
             "AfterStarsSpent"],
    "pile": ["AfterCardDrawn", "AfterCardDrawnEarly", "AfterCardDiscarded", "AfterCardExhausted", "AfterShuffle",
             "AfterHandEmptied", "AfterCardChangedPiles", "AfterCardChangedPilesLate", "AfterCardGeneratedForCombat",
             "AfterCardEnteredCombat"],
    "damage": ["BeforeDamageReceived", "AfterDamageReceived", "AfterDamageReceivedLate", "AfterDamageGiven",
               "AfterAttack", "BeforeAttack", "AfterCurrentHpChanged", "AfterDeath", "BeforeDeath", "AfterDiedToDoom",
               "AfterBlockBroken", "AfterBlockCleared", "AfterBlockGained", "BeforeBlockGained", "AfterOstyRevived",
               "AfterSummon"],
    "event": ["AfterPotionUsed", "BeforePotionUsed", "AfterPowerAmountChanged", "BeforePowerAmountChanged",
              "AfterOrbChanneled", "AfterOrbEvoked", "AfterStarsGained", "AfterArrowDislodged", "AfterArrowImpaled",
              "AfterArrowShot", "AfterForge"],
    "end": ["AfterCombatEnd", "AfterCombatVictory", "AfterCombatVictoryEarly", "BeforeCombatRewardOffered"],
    "out": ["AfterObtained", "AfterRemoved", "AfterActEntered", "BeforeActEntered", "AfterMapGenerated",
            "AfterItemPurchased", "AfterRestSiteHeal", "AfterRestSiteSmith", "AfterRewardTaken", "BeforeRoomEntered",
            "ModifyCardRewardCreationOptions", "ModifyCardRewardCreationOptionsLate", "ModifyCardRewardUpgradeOdds",
            "ModifyExtraRestSiteHealText", "ModifyExtraRestSiteMendText", "ModifyGeneratedMap",
            "ModifyGeneratedMapLate", "ModifyMerchantCardCreationResults", "ModifyMerchantCardPool",
            "ModifyMerchantCardRarity", "ModifyMerchantPrice", "ModifyNextEvent",
            "ModifyOddsIncreaseForUnrolledRoomType", "ModifyRestSiteHealAmount", "ModifyUnknownMapPointRoomTypes",
            "ShouldAddToDeck", "ShouldAllowAncient", "ShouldAllowFreeTravel", "ShouldAllowMerchantCardRemoval",
            "ShouldAllowSelectingMoreCardRewards", "ShouldDisableRemainingRestSiteOptions", "ShouldForcePotionReward",
            "ShouldGenerateTreasure", "ShouldProceedToNextMapPoint", "ShouldRefillMerchantEntry",
            "TryModifyCardBeingAddedToDeck", "TryModifyCardBeingAddedToDeckLate", "TryModifyCardRewardAlternatives",
            "TryModifyCardRewardOptions", "TryModifyCardRewardOptionsLate", "TryModifyRestSiteHealRewards",
            "TryModifyRestSiteOptions", "TryModifyRewards", "TryModifyRewardsLate", "TryReplaceDefaultRoomRewards",
            "AfterAddToDeckPrevented", "BeforeCardRemoved", "AfterModifyingRewards", "AfterModifyingCardRewardOptions",
            "AfterPotionDiscarded", "AfterCloned"],
}
# 既可能在战斗内也可能在战斗外（看方法体）：金币、拿到药水、进房间、ShouldProcurePotion、ModifyGoldGained
MIXED = {"AfterGoldGained", "AfterPotionProcured", "AfterRoomEntered", "ShouldProcurePotion", "ModifyGoldGained",
         "AfterModifyingGoldGained"}
# 不算效果的样板覆写（UI、本地化、存档、比较）
IGNORE = {"CompareTo", "AfterTargetingBlockedVfx", "IsAllowedAtNeow", "ToString", "Equals", "GetHashCode"}
HOOK2CAT = {h: c for c, hs in HOOKS.items() for h in hs}
# 读码后手工改判（自动规则判错的）：ID → (战斗内是否有效果, 主类, 理由)
MANUAL = {
    "BING_BONG": (False, "out", "AfterCardChangedPiles 只认进入牌组（Deck）的牌；战斗内没有往牌组加牌的效果（读码：牌/能力/怪物/药水里没有 CardPileCmd.Add(…, Deck)），只在奖励/事件/商店生效"),
    "DARKSTONE_PERIAPT": (False, "out", "同上：只在诅咒进入牌组时生效，战斗内没有往牌组加牌的效果"),
    "LUCKY_FYSH": (False, "out", "同上：只在牌进入牌组时生效"),
    "BOOK_OF_FIVE_RINGS": (False, "out", "同上：数进入牌组的牌，战斗内没有往牌组加牌的效果"),
    "VENERABLE_TEA_SET": (True, "turn_start", "休息处之后的下一场战斗第一次能量重置（第 1 回合开始）给能量，之后清标志；只在锁步第 0 步之前生效", True),
    "FAKE_VENERABLE_TEA_SET": (True, "turn_start", "同 VENERABLE_TEA_SET", True),
}
COMBAT_CATS = ["card", "pile", "damage", "turn_start", "turn_end", "start", "passive", "event"]
PRIMARY_ORDER = COMBAT_CATS + ["end", "out"]


def relic_ids():
    src = open(IDS, encoding="utf-8").read()
    m = re.search(r"pub enum RelicId \{(.*?)\n\}", src, re.S)
    variants = re.findall(r"^\s+(\w+)\s*=\s*\d+,", m.group(1), re.M)
    im = re.search(r"impl RelicId \{.*?fn model_entry\(self\).*?match self \{(.*?)\n        \}", src, re.S)
    entries = dict(re.findall(r'Self::(\w+) => "([^"]+)"', im.group(1)))
    return [(v, entries[v]) for v in variants]


def methods(src):
    """覆写方法：名字 → 方法体文本（只在本脚本内存里用于判定，不输出）。"""
    out = {}
    for m in re.finditer(r"(?:public|protected|internal)\s+override\s+(?:async\s+)?[\w<>\[\],.? ()]+?\s+(\w+)\s*\(", src):
        name = m.group(1)
        i = src.find("{", m.end())
        j = src.find(";", m.end())
        if i < 0 or (0 <= j < i and "=>" in src[m.end():j]):
            out[name] = src[m.end():j] if j >= 0 else ""
            continue
        depth, k = 0, i
        while k < len(src):
            if src[k] == "{":
                depth += 1
            elif src[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        out[name] = src[i:k + 1]
    # 属性覆写（ShowCounter / DisplayAmount 等）
    props = set(re.findall(r"public\s+override\s+[\w<>?]+\s+(\w+)\s*(?:=>|\{\s*get)", src))
    return out, props


def first_turn_guard(body):
    """方法体只在第 1 回合生效：正向「TurnNumber <= 1 / == 1」条件，或「TurnNumber > 1 / != 1 → return」提前退出。"""
    pos = re.search(r"(TurnNumber|RoundNumber)\s*(<=\s*1|==\s*1)\b", body)
    neg = re.search(r"(TurnNumber|RoundNumber)\s*(>\s*1|!=\s*1)\b[^;{]*\)\s*\{?\s*return\b", body)
    skip1 = re.search(r"(TurnNumber|RoundNumber)\s*(<=\s*1|==\s*1)\s*\)\s*\{?\s*return\b", body)
    if skip1:
        return False  # 「第 1 回合 → return」是跳过第 1 回合
    other = re.search(r"(TurnNumber|RoundNumber)\s*(>\s*[02-9]|>=|<\s*[2-9]|==\s*[2-9]|%)", body)
    return bool(pos or neg) and not other


def mixed_is_combat(name, body):
    if name == "AfterRoomEntered":
        return bool(re.search(r"CombatRoom|IsCombat|RoomType\.(Monster|Elite|Boss)|CombatState", body))
    return bool(re.search(r"CombatState|InCombat|CombatManager", body))


def external_refs(decomp, classes):
    """反编译源码里在遗物类自身、遗物池、ModelDb、解锁/图鉴/UI 以外引用遗物类型的模块（例如牌或能力里查是否持有某遗物）。"""
    skip = re.compile(r"Models\.Relics$|RelicPools|Nodes\.|Timeline|Unlock|Achievements|Localization|Saves|Multiplayer\.Serialization|Debug|DevConsole")
    pat = re.compile(r"\b(?:GetRelic|HasRelic|OfType|RelicModel)\s*<\s*(\w+)\s*>|\bis\s+(\w+)\b|\bModelDb\.Relic<(\w+)>")
    refs = {c: set() for c in classes}
    for d in os.listdir(decomp):
        p = os.path.join(decomp, d)
        if not os.path.isdir(p) or skip.search(d) or not d.startswith("MegaCrit.Sts2.Core"):
            continue
        for f in os.listdir(p):
            if not f.endswith(".cs"):
                continue
            try:
                s = open(os.path.join(p, f), encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for m in pat.finditer(s):
                c = next(g for g in m.groups() if g)
                if c in refs and f[:-3] != c:
                    refs[c].add(f"{d.replace('MegaCrit.Sts2.Core.', '')}/{f[:-3]}")
    return refs


def classify(decomp):
    rdir = os.path.join(decomp, "MegaCrit.Sts2.Core.Models.Relics")
    ids = relic_ids()
    classes = [v for v, _ in ids]
    refs = external_refs(decomp, set(classes))
    rows = []
    for v, entry in ids:
        p = os.path.join(rdir, v + ".cs")
        row = {"id": entry, "class": v}
        if not os.path.exists(p):
            row.update(primary="no_source", tags=[], hooks=[], combat=False)
            rows.append(row)
            continue
        src = open(p, encoding="utf-8", errors="replace").read()
        ms, props = methods(src)
        cats, hooks, unknown = {}, [], []
        first_turn_only = []
        for name, body in ms.items():
            if name in IGNORE:
                continue
            if name in MIXED:
                cat = "start" if name == "AfterRoomEntered" and mixed_is_combat(name, body) else (
                    "event" if mixed_is_combat(name, body) else "out")
            elif name in HOOK2CAT:
                cat = HOOK2CAT[name]
            elif re.match(r"(Modify|TryModify|Should)\w+", name) or name.startswith("AfterModifying") or name.startswith("AfterPreventing"):
                cat = "passive"
            elif re.match(r"(After|Before)\w+", name):
                cat = "event"
                unknown.append(name)
            else:
                continue  # 非钩子覆写（属性/工具方法）
            hooks.append(name)
            cats.setdefault(cat, []).append(name)
            if cat in ("turn_start", "passive", "card", "pile") and first_turn_guard(body):
                first_turn_only.append(name)
        fields = sorted(set(re.findall(r"^\s*private\s+(?!const|static|readonly)(?:int|bool|decimal|float|long)\??\s+(_\w+)", src, re.M)))
        counter = ("ShowCounter" in props or "DisplayAmount" in props) and bool(fields)
        tags = sorted(cats, key=PRIMARY_ORDER.index)
        combat_tags = [t for t in tags if t in COMBAT_CATS]
        ext = sorted(refs.get(v, ()))
        # 战斗内有效果：有战斗内钩子，或被战斗内代码（牌/能力/命令/战斗）按类型查询
        ext_combat = [r for r in ext if re.match(r"(Models\.(Cards|Powers|Monsters|Orbs|Potions|Enchantments)|Commands|Combat|Entities\.(Creatures|Cards|Players|Powers)|Hooks|GameActions)", r)]
        combat = bool(combat_tags) or bool(ext_combat)
        # 只在锁步第 0 步之前生效（战斗开始 / 第 1 回合开始），锁步从开战后的真游戏状态出发，比不到这部分
        later = [t for t in combat_tags if t not in ("start",)]
        # 战斗内的非开战钩子全部只在第 1 回合生效 → 只在锁步第 0 步之前生效
        later_hooks = [h for t in later for h in cats[t]]
        only_turn1 = bool(later_hooks) and set(later_hooks) <= set(first_turn_only)
        pre_s0_only = combat and not ext_combat and (not later or only_turn1)
        primary = combat_tags[0] if combat_tags else ("ext" if ext_combat else (tags[0] if tags else "none"))
        manual = None
        if entry in MANUAL:
            combat, primary, manual = MANUAL[entry][:3]
            pre_s0_only = MANUAL[entry][3] if len(MANUAL[entry]) > 3 else False
        row.update(manual=manual, primary=primary, tags=tags, hooks=sorted(hooks), combat=combat, counter=counter,
                   counterFields=fields if counter else [], flashes="Flash(" in src,
                   firstTurnOnly=sorted(first_turn_only), preS0Only=pre_s0_only, externalRefs=ext,
                   unknownHooks=unknown)
        rows.append(row)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--decompiled", required=True)
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    rows = classify(a.decompiled)
    from collections import Counter
    summary = {
        "total": len(rows),
        "combat": sum(r["combat"] for r in rows),
        "preS0Only": sum(bool(r.get("preS0Only")) for r in rows),
        "byPrimary": dict(Counter(r["primary"] for r in rows).most_common()),
        "byTag": dict(Counter(t for r in rows for t in r["tags"]).most_common()),
        "counter": sum(bool(r.get("counter")) for r in rows),
    }
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump({"format": "relic-catalog-v1", "summary": summary, "relics": rows}, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False))
    unk = sorted({h for r in rows for h in r.get("unknownHooks", [])})
    if unk:
        print("未归类钩子（按 event 处理）:", unk, file=sys.stderr)


if __name__ == "__main__":
    main()
