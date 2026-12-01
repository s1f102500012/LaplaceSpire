#!/usr/bin/env python3
"""锁步对拍的实体覆盖统计：合并、对全集算覆盖率、生成定向补漏目标、汇总差异。

  python3 -I tools/lockstep_coverage.py merge  -o target/coverage/merged.json target/lockstep/cov-*/coverage.json
  python3 -I tools/lockstep_coverage.py report target/coverage/merged.json -o target/coverage/report.json [--md target/coverage/report.md]
  python3 -I tools/lockstep_coverage.py targets target/coverage/merged.json -o target/coverage/targets.json
  python3 -I tools/lockstep_coverage.py diverge -o target/coverage/divergences.json target/lockstep/cov-*/
  python3 -I tools/lockstep_coverage.py triggers --catalog docs/RELIC-CATALOG-2026-12-01.json -o target/coverage/triggers.json 'target/lockstep/rc-*/'

全集取自 sts2-types/src/generated_ids.rs（内核 ID 枚举）；怪物招式的全集取自反编译源码
.local/decompiled/MegaCrit.Sts2.Core.Models.Monsters/<怪物类>.cs 里的 `new MoveState("<ID>"`（没有反编译源码时跳过）。
coverage.json 由 tools/lockstep-host（--lockstep）写出，格式见 LockstepCoverage.cs。
"""
import argparse
import glob
import json
import os
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IDS = os.path.join(ROOT, "sts2-types", "src", "generated_ids.rs")
# 反编译源码根目录：默认工作副本的 .local/decompiled，可用环境变量 STS2_DECOMPILED 指到别处（只读）
DECOMP = os.environ.get("STS2_DECOMPILED") or os.path.join(ROOT, ".local", "decompiled")
DECOMP_MON = os.path.join(DECOMP, "MegaCrit.Sts2.Core.Models.Monsters")
DECOMP_CARDS = os.path.join(DECOMP, "MegaCrit.Sts2.Core.Models.Cards")
# 上游 HotCoverageAuditor.MultiplayerOnlyPowers（多人专属能力）
MP_ONLY_POWERS = {"BEACON_OF_HOPE_POWER", "COVERED_POWER", "COVERING_FIRE_POWER", "ENSEMBLE_POWER", "FADE_POWER",
                  "GUARDED_POWER", "IMITATION_LEARNING_POWER", "INTERCEPT_POWER", "KNOCKDOWN_POWER", "LEADERSHIP_POWER",
                  "ONE_FOR_ALL_POWER", "SNEAKY_POWER", "TANK_POWER", "UNDERWORLD_POWER"}


# ---------------- 全集 ----------------

def parse_enum(src, name):
    m = re.search(r"pub enum %s \{(.*?)\n\}" % name, src, re.S)
    variants = re.findall(r"^\s+(\w+)\s*=\s*\d+,", m.group(1), re.M)
    im = re.search(r"impl %s \{.*?fn model_entry\(self\).*?match self \{(.*?)\n        \}" % name, src, re.S)
    entries = dict(re.findall(r'Self::(\w+) => "([^"]+)"', im.group(1)))
    return [(v, entries[v]) for v in variants]


def universe():
    src = open(IDS, encoding="utf-8").read()
    u = {}
    cards = parse_enum(src, "CardId")
    meta = re.search(r"pub static CARD_META_TABLE: \[CardMeta; CardId::COUNT\] = \[(.*?)\n\];", src, re.S).group(1)
    rows = [l for l in meta.split("\n") if l.strip().startswith("CardMeta {")]
    assert len(rows) == len(cards), (len(rows), len(cards))
    pools = {}
    for pm in re.finditer(r"pub static CARD_POOL_(\w+): &\[CardId\] = &\[(.*?)\];", src, re.S):
        for v in re.findall(r"CardId::(\w+)", pm.group(2)):
            pools.setdefault(v, pm.group(1).lower())
    card_info = {}
    for (v, e), r in zip(cards, rows):
        ty = re.search(r"card_type: CardType::(\w+)", r).group(1)
        rar = re.search(r"rarity: CardRarity::(\w+)", r).group(1)
        mu = int(re.search(r"max_upgrade_level: (-?\d+)", r).group(1))
        kw = re.search(r"base_keywords: ([^,]*(?:\.union\([^)]*\))*)", r).group(1)
        mp = False
        cp = os.path.join(DECOMP_CARDS, v + ".cs")
        if os.path.exists(cp):
            mp = "CardMultiplayerConstraint.MultiplayerOnly" in open(cp, encoding="utf-8").read()
        card_info[e] = {"type": ty, "rarity": rar, "maxUpgrade": mu, "unplayable": "UNPLAYABLE" in kw,
                        "pool": pools.get(v, "none"), "multiplayerOnly": mp}
    u["card_info"] = card_info
    u["card"] = sorted(card_info)
    u["card_key"] = sorted([f"{e}+0" for e in card_info] + [f"{e}+1" for e, i in card_info.items() if i["maxUpgrade"] > 0])
    sp = {e for e, i in card_info.items() if not i["multiplayerOnly"] and not i["unplayable"] and i["type"] not in ("Curse", "Status", "Quest")}
    u["card_sp"] = sorted(sp)
    u["card_key_sp"] = sorted(k for k in u["card_key"] if k.rsplit("+", 1)[0] in sp)
    for cat, enum in [("power", "PowerId"), ("relic", "RelicId"), ("potion", "PotionId"), ("monster", "MonsterId"),
                      ("orb", "OrbId"), ("enchant", "EnchantmentId"), ("affliction", "AfflictionId"),
                      ("dominion", "DominionId"), ("character", "CharacterId")]:
        u[cat] = sorted(e for _, e in parse_enum(src, enum))
    u["power_sp"] = sorted(set(u["power"]) - MP_ONLY_POWERS)
    moves = []
    mon_variants = parse_enum(src, "MonsterId")
    missing_src = []
    if os.path.isdir(DECOMP_MON):
        for v, e in mon_variants:
            p = os.path.join(DECOMP_MON, v + ".cs")
            if not os.path.exists(p):
                missing_src.append(e)
                continue
            ids = sorted(set(re.findall(r'new MoveState\(\s*"([A-Z0-9_]+)"', open(p, encoding="utf-8").read())))
            moves += [f"{e}/{i}" for i in ids]
    u["move"] = sorted(moves)
    u["move_missing_src"] = missing_src
    return u


# ---------------- 合并 ----------------

def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def merge(paths):
    cats = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    fights, runs = [], []
    steps = comp = 0
    for p in paths:
        d = load(p)
        runs.append({"file": os.path.relpath(p, ROOT), **d.get("run", {})})
        steps += d.get("stepsCommitted", 0)
        comp += d.get("stepsCompared", 0)
        for c, kv in d["categories"].items():
            for k, (a, b) in kv.items():
                cats[c][k][0] += a
                cats[c][k][1] += b
        for f in d.get("fights", []):
            fights.append({**f, "run": os.path.relpath(p, ROOT)})
    return {"format": "lockstep-coverage-merged-v1", "runs": runs, "stepsCommitted": steps, "stepsCompared": comp,
            "categories": {c: {k: v for k, v in sorted(kv.items())} for c, kv in sorted(cats.items())}, "fights": fights}


# ---------------- 报告 ----------------

# (表中名称, coverage 里的类别（多个取并集）, 全集键)
ROWS = [
    ("牌（按牌 ID，任一升级态被打出）", ["card"], "card", lambda k: k.rsplit("+", 1)[0]),
    ("牌（含升级态，ID+升级各算一项）", ["card"], "card_key", None),
    ("  其中未升级", ["card"], "card_key0", None),
    ("  其中升级", ["card"], "card_key1", None),
    ("牌（单人可打出：去掉多人专属/不可打出/诅咒/状态/任务，按牌 ID）", ["card"], "card_sp", lambda k: k.rsplit("+", 1)[0]),
    ("牌（单人可打出，含升级态）", ["card"], "card_key_sp", None),
    ("药水（被使用）", ["potion"], "potion", None),
    ("怪物（出场）", ["monster"], "monster", None),
    ("怪物招式（被执行）", ["move"], "move", None),
    ("能力（被施加，PowerReceived）", ["power"], "power", None),
    ("能力（被施加或在场）", ["power", "power_present"], "power", None),
    ("能力（单人：去掉 14 个多人专属，被施加或在场）", ["power", "power_present"], "power_sp", None),
    ("能力（闪过，近似「触发过」）", ["power_flash"], "power", None),
    ("遗物（在场）", ["relic"], "relic", None),
    ("遗物（闪过，近似「触发过」）", ["relic_flash"], "relic", None),
    ("遗物（效果发生：闪过/修正生效/事件钩子改变战斗状态，不含开战期间）", ["relic_flash", "relic_mod", "relic_effect"], "relic", None),
    ("遗物（效果或计数/私有字段变化，不含开战期间）", ["relic_flash", "relic_mod", "relic_effect", "relic_counter", "relic_field", "relic_status"], "relic", None),
    ("遗物（开战期间有效果，锁步第 0 步之前）", ["relic_flash_setup", "relic_mod_setup", "relic_effect_setup"], "relic", None),
    ("附魔（在场）", ["enchant"], "enchant", None),
    ("附魔（所在牌被打出）", ["enchant_played"], "enchant", None),
    ("苦痛（在场）", ["affliction"], "affliction", None),
    ("苦痛（所在牌被打出）", ["affliction_played"], "affliction", None),
    ("充能球（被生成）", ["orb"], "orb", None),
    ("统治（Dread 模式）", ["dominion"], "dominion", None),
    ("角色", ["character"], "character", None),
]


def covered(merged, cats, compared_only, fn=None):
    s = set()
    for c in cats:
        for k, (e, cmp) in merged["categories"].get(c, {}).items():
            if (cmp if compared_only else e) > 0:
                s.add(fn(k) if fn else k)
    return s


def report(merged, u):
    u = dict(u)
    u["card_key0"] = [k for k in u["card_key"] if k.endswith("+0")]
    u["card_key1"] = [k for k in u["card_key"] if k.endswith("+1")]
    table, uncovered = [], {}
    for name, cats, ukey, fn in ROWS:
        uni = set(u[ukey])
        ex = covered(merged, cats, False, fn) & uni
        cp = covered(merged, cats, True, fn) & uni
        extra = sorted(covered(merged, cats, False, fn) - uni)
        if ukey in ("card_key0", "card_key1"):
            extra = []
        table.append({"name": name, "universe": len(uni), "executed": len(ex), "compared": len(cp),
                      "rate": round(len(ex) / len(uni), 4) if uni else None, "notInUniverse": extra[:50]})
        uncovered[name] = sorted(uni - ex)
    # 未覆盖的牌按类型/池分组
    ci = u["card_info"]
    unc_cards = [k for k in u["card"] if k not in covered(merged, ["card"], False, lambda k: k.rsplit("+", 1)[0])]
    by = Counter((ci[c]["pool"], ci[c]["type"], "unplayable" if ci[c]["unplayable"] else "playable",
                  "mp-only" if ci[c]["multiplayerOnly"] else "sp") for c in unc_cards)
    # 增长曲线：按 fights 的顺序每 100 场累计
    growth = []
    seen = defaultdict(set)
    tracked = ["card", "potion", "move", "power", "relic", "monster"]
    for i, f in enumerate(merged["fights"], 1):
        for key in f.get("keys", []):
            c, k = key.split(":", 1)
            if c in tracked:
                seen[c].add(k)
        if i % 100 == 0 or i == len(merged["fights"]):
            growth.append({"fights": i, **{c: len(seen[c]) for c in tracked}})
    edges = {k: v for k, v in merged["categories"].get("edge", {}).items()}
    return {"table": table, "uncovered": uncovered, "uncoveredCardsByPoolType": {"|".join(k): v for k, v in by.most_common()},
            "growth": growth, "edges": edges, "fights": len(merged["fights"]),
            "steps": sum(f.get("steps", 0) for f in merged["fights"]), "stepsCompared": merged.get("stepsCompared"),
            "moveUniverseMissingSource": u.get("move_missing_src", [])}


def md(rep):
    out = ["| 类别 | 全集 | 已执行 | 其中在比较步 | 覆盖率 |", "|---|---|---|---|---|"]
    for r in rep["table"]:
        out.append(f"| {r['name']} | {r['universe']} | {r['executed']} | {r['compared']} | {100 * (r['rate'] or 0):.1f}% |")
    out.append("")
    out.append("| 场数 | " + " | ".join(k for k in rep["growth"][0] if k != "fights") + " |")
    out.append("|---" * (len(rep["growth"][0])) + "|")
    for g in rep["growth"]:
        out.append(f"| {g['fights']} | " + " | ".join(str(v) for k, v in g.items() if k != "fights") + " |")
    out.append("")
    out.append("| 边界情形 | 出现步数 | 其中在比较步 |")
    out.append("|---|---|---|")
    for k, (a, b) in sorted(rep["edges"].items()):
        out.append(f"| {k} | {a} | {b} |")
    return "\n".join(out) + "\n"


# ---------------- 定向补漏目标 ----------------

def targets(merged, u):
    ci = u["card_info"]
    keys = covered(merged, ["card"], False)
    cards = []
    for e, i in sorted(ci.items()):
        if i["unplayable"] or i["multiplayerOnly"] or i["type"] in ("Curse", "Status", "Quest"):
            continue
        for up in ([0, 1] if i["maxUpgrade"] > 0 else [0]):
            if f"{e}+{up}" not in keys:
                cards.append({"id": e, "upgrade": up})
    # 同一张牌两态都缺时只放升级态一次会漏掉未升级态；两态分开放
    return {
        "cards": cards,
        "potions": sorted(set(u["potion"]) - covered(merged, ["potion"], False)),
        "relics": sorted(set(u["relic"]) - covered(merged, ["relic"], False)),
        "monsters": sorted(set(u["monster"]) - covered(merged, ["monster"], False)),
        "enchantments": sorted(set(u["enchant"]) - covered(merged, ["enchant_played"], False)),
        "afflictions": sorted(set(u["affliction"]) - covered(merged, ["affliction_played"], False)),
    }


# ---------------- 差异汇总 ----------------

def diverge(dirs):
    events, skips, imports, book, subst_steps, other = [], Counter(), Counter(), Counter(), Counter(), Counter()
    skip_entities = defaultdict(Counter)
    tot = {"fights": 0, "steps": 0, "compared": 0, "outcomeOnly": 0, "fightsDiverged": 0, "outcomeMismatch": 0,
           "earlyEnd": Counter(), "captureFail": Counter(), "mapFail": Counter()}
    for d in dirs:
        sp = os.path.join(d, "summary.json")
        if not os.path.exists(sp):
            continue
        s = load(sp)
        tag = os.path.basename(os.path.normpath(d))
        tot["fights"] += s["FightsRun"]
        tot["steps"] += s["TotalSteps"]
        tot["compared"] += s["Compared"]
        tot["outcomeOnly"] += s["OutcomeOnlyCompared"]
        for fr in s["FightResults"]:
            if fr.get("FirstDivergenceStep") is not None:
                tot["fightsDiverged"] += 1
            if not fr.get("OutcomeMatched", True):
                tot["outcomeMismatch"] += 1
        for k, v in s["EarlyEndReasons"].items():
            tot["earlyEnd"][k] += v
        for k, v in s["CaptureFailByType"].items():
            tot["captureFail"][k] += v
        for k, v in s["MapFailures"].items():
            tot["mapFail"][k] += v
        for k, v in s["ImportFailByCode"].items():
            imports[k] += v
        for k, v in s["BookClassSteps"].items():
            book[k] += v
        for k, v in s["SubstClassSteps"].items():
            subst_steps[k] += v
        for k, v in s["OtherClassSteps"].items():
            other[k] += v
        for e in s["Divergences"]:
            events.append({"batch": tag, **e})
        stp = os.path.join(d, "steps.jsonl")
        if os.path.exists(stp):
            for line in open(stp, encoding="utf-8"):
                r = json.loads(line)
                if r.get("Status") == "skipped":
                    reason = re.sub(r"\d+", "#", r.get("Reason") or "?")[:120]
                    skips[reason] += 1
                    skip_entities[reason][r.get("Entity")] += 1
    tot = {k: (dict(v) if isinstance(v, Counter) else v) for k, v in tot.items()}
    return {"totals": tot, "divergenceEvents": events, "substClassSteps": dict(subst_steps.most_common()),
            "skips": {k: {"count": v, "entities": dict(skip_entities[k].most_common(30))} for k, v in skips.most_common()},
            "importFail": dict(imports.most_common()), "bookClassSteps": dict(book.most_common()),
            "otherClassSteps": dict(other.most_common())}


# ---------------- 遗物触发（每步连接 triggers.jsonl 与 steps.jsonl） ----------------

EFFECT_CATS = ("relic_flash", "relic_mod", "relic_effect")
STATE_CATS = ("relic_counter", "relic_field", "relic_status")


def step_rows(d):
    """(fight, step) → steps.jsonl 行。"""
    rows = {}
    p = os.path.join(d, "steps.jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            r = json.loads(line)
            rows[(r["Fight"], r["Step"])] = r
    return rows


def triggers(dirs, catalog_path=None):
    """每件遗物 / 每个招式 / 每个能力：触发步数、其中做了状态比较的步数、比较一致的步数、有实质差异的步数。
    遗物「效果确实发生」= relic_flash ∪ relic_mod ∪ relic_effect（非 _setup）；计数变化 = relic_counter ∪ relic_field ∪ relic_status；
    开战期间（锁步第 0 步之前）的触发带 _setup 后缀，单列。"""
    rel = defaultdict(lambda: {"effect": 0, "effectCompared": 0, "effectOk": 0, "effectDiv": 0, "state": 0, "stateCompared": 0,
                               "stateOk": 0, "setup": 0, "hookSetup": 0, "signals": Counter(), "divSamples": [], "okSamples": []})
    mv = defaultdict(lambda: {"exec": 0, "compared": 0, "ok": 0, "div": 0, "divSamples": []})
    pw = defaultdict(lambda: {"exec": 0, "compared": 0, "ok": 0, "div": 0})
    nsteps = 0
    present = set()
    for d in dirs:
        cp = os.path.join(d, "coverage.json")
        if os.path.exists(cp):
            present |= set(load(cp)["categories"].get("relic", {}))
        tp = os.path.join(d, "triggers.jsonl")
        if not os.path.exists(tp):
            continue
        tag = os.path.basename(os.path.normpath(d))
        rows = step_rows(d)
        for line in open(tp, encoding="utf-8"):
            t = json.loads(line)
            nsteps += 1
            r = rows.get((t["fight"], t["step"]))
            cmp = bool(r) and r.get("Status") in ("compared", "outcomeOnly")
            div = cmp and bool(r.get("SubstClasses"))
            where = f"{tag}/f{t['fight']:02d}-s{t['step']:03d}"
            eff, st, seen_mv, seen_pw = set(), set(), set(), set()
            for k in t["keys"]:
                c, key = k.split(":", 1)
                if c.endswith("_setup"):
                    rel[key]["setup" if c[:-6] in EFFECT_CATS else "hookSetup"] += 1
                    rel[key]["signals"][c] += 1
                elif c in EFFECT_CATS:
                    eff.add(key); rel[key]["signals"][c] += 1
                elif c in STATE_CATS:
                    st.add(key); rel[key]["signals"][c] += 1
                elif c == "move":
                    seen_mv.add(key)
                elif c == "power":
                    seen_pw.add(key)
            for key in eff:
                x = rel[key]; x["effect"] += 1
                if cmp:
                    x["effectCompared"] += 1
                    if div:
                        x["effectDiv"] += 1
                        if len(x["divSamples"]) < 5:
                            x["divSamples"].append({"at": where, "subst": r.get("SubstClasses")[:4], "entity": r.get("Entity")})
                    else:
                        x["effectOk"] += 1
                        if len(x["okSamples"]) < 2:
                            x["okSamples"].append(where)
            for key in st - eff:
                x = rel[key]; x["state"] += 1
                if cmp:
                    x["stateCompared"] += 1
                    if not div:
                        x["stateOk"] += 1
            for key in seen_mv:
                x = mv[key]; x["exec"] += 1
                if cmp:
                    x["compared"] += 1
                    if div:
                        x["div"] += 1
                        if len(x["divSamples"]) < 3:
                            x["divSamples"].append({"at": where, "subst": r.get("SubstClasses")[:4]})
                    else:
                        x["ok"] += 1
            for key in seen_pw:
                x = pw[key]; x["exec"] += 1
                if cmp:
                    x["compared"] += 1
                    x["div" if div else "ok"] += 1
    out = {"triggerSteps": nsteps,
           "relics": {k: {**v, "signals": dict(v["signals"])} for k, v in sorted(rel.items())},
           "moves": dict(sorted(mv.items())), "powers": dict(sorted(pw.items()))}
    if catalog_path:
        cat = load(catalog_path)
        status = {}
        for r in cat["relics"]:
            x = out["relics"].get(r["id"])
            if not r["combat"]:
                s = "战斗外"
            elif x and x["effectOk"] > 0 and x["effectDiv"] == 0:
                s = "触发且比较一致"
            elif x and x["effectOk"] > 0:
                s = "触发、部分步有差异"
            elif x and x["effectCompared"] > 0:
                s = "触发、比较步全有差异"
            elif x and x["effect"] > 0:
                s = "触发但没比较"
            elif x and x["stateOk"] > 0:
                s = "只有计数变化（比较一致）"
            elif x and (x["setup"] > 0 or x["hookSetup"] > 0) and r.get("preS0Only"):
                s = "只在开战期间触发（锁步比不到）"
            elif x and x["setup"] > 0:
                s = "只在开战期间触发、战斗中未触发"
            elif r["id"] not in present:
                s = "未在场"
            else:
                s = "未触发"
            status[r["id"]] = s
        out["status"] = status
        out["statusCounts"] = dict(Counter(status.values()).most_common())
        u = universe()
        out["moveUncovered"] = sorted(set(u["move"]) - {k for k, v in mv.items() if v["compared"] > 0})
        pws = set(u["power_sp"])
        out["powerUncovered"] = sorted(pws - set(pw))
    return out


# ---------------- 遗物定向触发场景 ----------------

BOSSES = ["CEREMONIAL_BEAST_BOSS", "THE_KIN_BOSS", "VANTOM_BOSS", "WATERFALL_GIANT_BOSS", "KAISER_CRAB_BOSS",
          "SOUL_FYSH_BOSS", "LAGAVULIN_MATRIARCH_BOSS", "KNOWLEDGE_DEMON_BOSS", "TEST_SUBJECT_BOSS", "QUEEN_BOSS",
          "THE_INSATIABLE_BOSS", "AEONGLASS_BOSS"]
GROUPS = ["SLIMES_NORMAL", "CULTISTS_NORMAL", "NIBBITS_NORMAL", "INKLETS_NORMAL", "BOWLBUGS_NORMAL", "MYTES_NORMAL",
          "TWO_TAILED_RATS_NORMAL", "CORPSE_SLUGS_NORMAL", "RUBY_RAIDERS_NORMAL", "EXOSKELETONS_NORMAL"]
POOL_CHAR = {"Ironclad": "IRONCLAD", "Silent": "SILENT", "Defect": "DEFECT", "Regent": "REGENT",
             "Necrobinder": "NECROBINDER", "Fool": "FOOL"}
# 关键词 → 角色（共享遗物按机制挑角色）
KW_CHAR = [(r"\bOrb|Channel|Evoke", "DEFECT"), (r"Osty|Summon|Doom", "NECROBINDER"), (r"Stars?\b|Forge|Sovereign", "REGENT"),
           (r"Shiv|Poison|Discard|Sly", "SILENT"), (r"Arrow", "FOOL")]


def snake(cls):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", cls).upper()


def relic_pools():
    d = os.path.join(DECOMP, "MegaCrit.Sts2.Core.Models.RelicPools")
    out = {}
    if os.path.isdir(d):
        for f in os.listdir(d):
            pool = f.replace("RelicPool.cs", "")
            for c in re.findall(r"ModelDb\.Relic<(\w+)>", open(os.path.join(d, f), encoding="utf-8").read()):
                out.setdefault(c, pool)
    return out


def card_pick(u, pool, pred, n, salt):
    ci = u["card_info"]
    xs = sorted(e for e, i in ci.items() if i["pool"] == pool and not i["multiplayerOnly"] and pred(e, i))
    if not xs:
        return []
    k = salt % len(xs)
    return [xs[(k + j) % len(xs)] for j in range(min(n, len(xs)))]


def relic_targets(catalog, trig, overrides, only=None, variants=2, include_extra=True):
    u = universe()
    pools = relic_pools()
    rdir = os.path.join(DECOMP, "MegaCrit.Sts2.Core.Models.Relics")
    status = trig.get("status", {}) if trig else {}
    ov = overrides.get("relics", {}) if overrides else {}
    scen = []
    todo = []
    for r in catalog["relics"]:
        if not r["combat"]:
            continue
        st = status.get(r["id"], "未触发")
        if only is not None:
            if r["id"] not in only:
                continue
        elif st in ("触发且比较一致", "触发、部分步有差异", "触发、比较步全有差异") or r.get("preS0Only"):
            continue  # 已覆盖；只在开战期间生效的走 tools/start_combat_diff.py
        todo.append(r)
    potions = sorted(u["potion"])
    for n_, r in enumerate(todo):
        src_p = os.path.join(rdir, r["class"] + ".cs")
        src = open(src_p, encoding="utf-8", errors="replace").read() if os.path.exists(src_p) else ""
        pool = pools.get(r["class"], "Shared")
        ch = POOL_CHAR.get(pool)
        if ch is None:
            ch = next((c for pat, c in KW_CHAR if re.search(pat, src)), ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER"][n_ % 5])
        cpool = ch.lower()
        cards = []
        def add(ids, up=0, copies=2):
            for e in ids:
                cards.append({"id": e, "upgrade": up, "copies": copies})
        if re.search(r"CardType\.Power", src):
            add(card_pick(u, cpool, lambda e, i: i["type"] == "Power" and not i["unplayable"], 3, n_))
        if re.search(r"CardType\.Attack", src):
            add(card_pick(u, cpool, lambda e, i: i["type"] == "Attack" and not i["unplayable"], 2, n_))
        if re.search(r"CardType\.Skill", src):
            add(card_pick(u, cpool, lambda e, i: i["type"] == "Skill" and not i["unplayable"], 2, n_))
        if re.search(r"Exhaust", src):
            add(card_pick(u, cpool, lambda e, i: False, 0, n_))  # 占位：下面按关键词名挑
            add([e for e in ("TRUE_GRIT", "BURNING_PACT", "SEVER_SOUL", "PURITY", "CALCULATED_GAMBLE") if e in u["card_info"]][:3])
        if re.search(r"CardType\.(Curse|Status)|IsCurse|Status\b", src):
            add([e for e in ("WOUND", "DAZED", "SLIMED", "BURN") if e in u["card_info"]][:2])
            add([e for e, i in sorted(u["card_info"].items()) if i["type"] == "Curse" and i["pool"] == "curse" and not i["multiplayerOnly"]][:2], copies=1)
        if re.search(r"Ethereal", src):
            add([e for e, i in sorted(u["card_info"].items()) if i["pool"] == cpool and "Ethereal" in str(i)][:2])
        if re.search(r"CostsX|XValue", src):
            add(card_pick(u, cpool, lambda e, i: False, 0, n_))
        if re.search(r"Upgrade", src):
            add(card_pick(u, cpool, lambda e, i: i["type"] in ("Attack", "Skill") and i["maxUpgrade"] > 0 and not i["unplayable"], 2, n_), up=0)
        pots = []
        if re.search(r"Potion", src):
            pots = [potions[(n_ * 3 + j) % len(potions)] for j in range(3)]
        low = bool(re.search(r"CurrentHp|MaxHp|IsBloodied|HpLost|Bloodied", src))
        base = {"relics": [r["id"]], "char": ch, "cards": cards, "keepStarter": True, "potions": pots}
        variants_l = [
            {**base, "tag": f"{r['id']}_a", "encounter": BOSSES[n_ % len(BOSSES)], "hp": 200, "maxHp": 200, "act": n_ % 3},
            {**base, "tag": f"{r['id']}_b", "encounter": GROUPS[n_ % len(GROUPS)], "hp": 45 if low else 120, "maxHp": 120,
             "act": (n_ + 1) % 3, "extraEnergy": 1},
        ][:variants]
        o = ov.get(r["id"])
        if o:
            # 手写覆盖：整体替换（list）或合并进每个变体（dict）
            if isinstance(o, list):
                variants_l = [{**base, "tag": f"{r['id']}_m{j}", **x} for j, x in enumerate(o)]
            else:
                variants_l = [{**v, **o} for v in variants_l]
        scen += variants_l
    if overrides and include_extra:
        scen += overrides.get("extra", [])
    return {"scenarios": scen}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("merge"); m.add_argument("-o", required=True); m.add_argument("files", nargs="+")
    r = sub.add_parser("report"); r.add_argument("merged"); r.add_argument("-o", required=True); r.add_argument("--md")
    r.add_argument("--uncovered-dir")
    t = sub.add_parser("targets"); t.add_argument("merged"); t.add_argument("-o", required=True)
    d = sub.add_parser("diverge"); d.add_argument("-o", required=True); d.add_argument("dirs", nargs="+")
    rt = sub.add_parser("relic-targets"); rt.add_argument("--catalog", required=True); rt.add_argument("--triggers")
    rt.add_argument("--overrides"); rt.add_argument("--only", help="逗号分隔的遗物 ID（只为它们生成）"); rt.add_argument("--variants", type=int, default=2)
    rt.add_argument("--no-extra", action="store_true", help="不附加 overrides 里的 extra 场景")
    rt.add_argument("-o", required=True)
    g = sub.add_parser("triggers"); g.add_argument("-o", required=True); g.add_argument("--catalog"); g.add_argument("dirs", nargs="+")
    a = ap.parse_args()
    if a.cmd == "merge":
        files = []
        for f in a.files:
            files += sorted(glob.glob(f)) if any(ch in f for ch in "*?[") else [f]
        res = merge(files)
        json.dump(res, open(a.o, "w"), ensure_ascii=False)
        print(f"merged {len(files)} files, fights={len(res['fights'])} steps={res['stepsCommitted']}")
    elif a.cmd == "report":
        rep = report(load(a.merged), universe())
        json.dump(rep, open(a.o, "w"), ensure_ascii=False, indent=1)
        text = md(rep)
        if a.md:
            open(a.md, "w").write(text)
        if a.uncovered_dir:
            os.makedirs(a.uncovered_dir, exist_ok=True)
            json.dump(rep["uncovered"], open(os.path.join(a.uncovered_dir, "uncovered.json"), "w"), ensure_ascii=False, indent=1)
        print(text)
    elif a.cmd == "targets":
        tg = targets(load(a.merged), universe())
        json.dump(tg, open(a.o, "w"), ensure_ascii=False, indent=1)
        print({k: len(v) for k, v in tg.items()})
    elif a.cmd == "relic-targets":
        res = relic_targets(load(a.catalog), load(a.triggers) if a.triggers else None,
                            load(a.overrides) if a.overrides else None,
                            set(a.only.split(",")) if a.only else None, a.variants, not a.no_extra)
        json.dump(res, open(a.o, "w"), ensure_ascii=False, indent=1)
        print(f"scenarios={len(res['scenarios'])}")
    elif a.cmd == "triggers":
        dirs = []
        for f in a.dirs:
            dirs += sorted(glob.glob(f)) if any(ch in f for ch in "*?[") else [f]
        res = triggers(dirs, a.catalog)
        json.dump(res, open(a.o, "w"), ensure_ascii=False, indent=1)
        print(json.dumps(res.get("statusCounts", {}), ensure_ascii=False), "triggerSteps=", res["triggerSteps"])
    elif a.cmd == "diverge":
        res = diverge(a.dirs)
        json.dump(res, open(a.o, "w"), ensure_ascii=False, indent=1)
        print(json.dumps(res["totals"], ensure_ascii=False))
        print(f"divergences={len(res['divergenceEvents'])}")


if __name__ == "__main__":
    sys.exit(main())
