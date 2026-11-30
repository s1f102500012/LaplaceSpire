"""Hook coverage audit: game hook overrides vs Rust hook masks vs Rust handler code.

usage:
  python3 tools/audit_hooks.py <decompiled-root> <project-root>
         [--category cards|powers|relics|potions|monsters|orbs|enchantments|afflictions|dominions|runmodels|all]
         [--out target/hooks-audit] [--reviewed tools/hooks_audit_reviewed.tsv] [--verbose]

For every entity E (game class == Rust enum variant) and every combat hook H:

  G  the game class (or a base class in the same namespace) overrides H
  M  the effective Rust hook mask of E contains H's slot
     (generated_ids.rs table plus the overrides the content crate applies:
     hand-written N-Z power/relic metas, potion/monster/orb metas, regent and
     HeavyShot card overrides, temporary/AfterApplied/AfterRemoved power bits)
  R  the content crate has code that handles H for E: a line inside an
     `Enum::E =>` arm (multi-pattern / multi-line / tuple patterns, outermost arm
     per function) that tests or matches `HookSlot::H`, a `HookSlot::H` arm whose
     guard or nested match names E, a helper fn called from E's arm that tests
     HookSlot::H (call graph, depth 3), or a fn whose name contains E and H.

Flags:  A  G and not M and not R      (suspected missing implementation)
        B  R and not M                (handler unreachable if dispatch filters by mask)
        C  M and not R                (mask bit without handler)
        D  R and not G                (Rust handles a hook the game class does not override)
Out-of-combat hooks (see HOOK_SCOPE) are excluded. Verdicts are joined from the
--reviewed TSV (category, entity, hook, flag, verdict, note); entries without
one are printed as `unreviewed`.
"""
import argparse
import collections
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_numbers import block_after, read, snake, strip_code  # noqa: E402

# ----------------------------------------------------------------- hook scope

# Hooks that never matter to a single combat simulation, with the reason.
OUT_OF_COMBAT = {
    "BeforeActEntered": "地图/幕切换",
    "AfterActEntered": "地图/幕切换",
    "AfterMapGenerated": "地图",
    "ModifyGeneratedMap": "地图",
    "ModifyGeneratedMapLate": "地图",
    "ModifyUnknownMapPointRoomTypes": "地图",
    "ModifyOddsIncreaseForUnrolledRoomType": "地图",
    "ShouldProceedToNextMapPoint": "地图",
    "ShouldAllowFreeTravel": "地图",
    "ModifyNextEvent": "事件",
    "ShouldAllowAncient": "事件（先古之民）",
    "BeforeRoomEntered": "进房间（战斗创建之前）",
    "BeforeCombatRewardOffered": "战斗奖励",
    "AfterModifyingCardRewardOptions": "奖励",
    "AfterModifyingRewards": "奖励",
    "AfterRewardTaken": "奖励",
    "ModifyCardRewardCreationOptions": "奖励",
    "ModifyCardRewardCreationOptionsLate": "奖励",
    "ModifyCardRewardUpgradeOdds": "奖励",
    "TryModifyCardRewardAlternatives": "奖励",
    "TryModifyCardRewardOptions": "奖励",
    "TryModifyCardRewardOptionsLate": "奖励",
    "TryModifyRewards": "奖励",
    "TryModifyRewardsLate": "奖励",
    "TryReplaceDefaultRoomRewards": "奖励",
    "ShouldAllowSelectingMoreCardRewards": "奖励",
    "ShouldForcePotionReward": "奖励",
    "ShouldGenerateTreasure": "宝箱",
    "AfterItemPurchased": "商店",
    "ModifyMerchantCardPool": "商店",
    "ModifyMerchantCardRarity": "商店",
    "ModifyMerchantCardCreationResults": "商店",
    "ModifyMerchantPrice": "商店",
    "ShouldRefillMerchantEntry": "商店",
    "ShouldAllowMerchantCardRemoval": "商店",
    "AfterRestSiteHeal": "休息处",
    "AfterRestSiteSmith": "休息处",
    "ModifyRestSiteHealAmount": "休息处",
    "TryModifyRestSiteOptions": "休息处",
    "TryModifyRestSiteHealRewards": "休息处",
    "ShouldDisableRemainingRestSiteOptions": "休息处",
    "ModifyExtraRestSiteHealText": "休息处（提示文字）",
    "ModifyExtraRestSiteMendText": "休息处（提示文字）",
    "AfterAddToDeckPrevented": "牌组（永久卡组）",
    "TryModifyCardBeingAddedToDeck": "牌组（永久卡组）",
    "TryModifyCardBeingAddedToDeckLate": "牌组（永久卡组）",
    "ShouldAddToDeck": "牌组（永久卡组）",
    "BeforeCardRemoved": "牌组（从永久卡组移除）",
    "AfterTargetingBlockedVfx": "纯动画/特效",
}

# Game hook name -> Rust HookSlot name, where they differ.
RENAMED = {"TryModifyStarCost": "TryModifyStarCostInCombat"}
# Game hooks that are not HookSlot values in Rust but are modelled otherwise.
NON_SLOT = {
    "ShouldPowerBeRemovedAfterOwnerDeath": "PowerStaticFlags::REMOVE_AFTER_OWNER_DEATH 标志位",
}
# Non-virtual hook-like methods the game calls by name from VulnerablePower / WeakPower,
# and MonsterModel properties the Rust kernel models as hook slots.
PSEUDO_METHODS = ["ModifyVulnerableMultiplier", "ModifyWeakMultiplier"]
PSEUDO_PROPS = ["ShouldDisappearFromDoom"]
# DominionModel routes AfterRoomEntered / AfterCreatureAddedToCombat (enemy side) to
# AfterEnemiesEnteredCombat and BeforeCombatStart to AfterPlayersEnteredCombat.
DOMINION_FANOUT = {"AfterEnemiesEnteredCombat": ["AfterRoomEntered", "AfterCreatureAddedToCombat"],
                   "AfterPlayersEnteredCombat": ["BeforeCombatStart"]}
NOT_HOOKS = {"CompareTo", "DeepCloneFields", "AfterCloned", "GetScaledAmountForMultiplayer", "InitInternalData"}

CATS = {
    # cat: (enum, game namespace dirs, rust mask source)
    "cards": ("CardId", ["MegaCrit.Sts2.Core.Models.Cards"]),
    "powers": ("PowerId", ["MegaCrit.Sts2.Core.Models.Powers"]),
    "relics": ("RelicId", ["MegaCrit.Sts2.Core.Models.Relics"]),
    "potions": ("PotionId", ["MegaCrit.Sts2.Core.Models.Potions"]),
    "monsters": ("MonsterId", ["MegaCrit.Sts2.Core.Models.Monsters"]),
    "orbs": ("OrbId", ["MegaCrit.Sts2.Core.Models.Orbs"]),
    "enchantments": ("EnchantmentId", ["MegaCrit.Sts2.Core.Models.Enchantments"]),
    "afflictions": ("AfflictionId", ["MegaCrit.Sts2.Core.Models.Afflictions"]),
    "dominions": ("DominionId", ["MegaCrit.Sts2.Core.Models.Dread.Dominions", "MegaCrit.Sts2.Core.Models.Dread"]),
    "runmodels": ("RunModelId", ["MegaCrit.Sts2.Core.Models.Blitz", "MegaCrit.Sts2.Core.Models.Dread", "MegaCrit.Sts2.Core.Models"]),
}
ENUMS = [v[0] for v in CATS.values()]

# ------------------------------------------------------------------ game side

VIRT_RE = re.compile(r"^\s*public\s+virtual\s+(?:async\s+)?[\w<>\[\]?,. ]+?\s+(\w+)\s*\(", re.M)


def game_hooks(game_root):
    names = []
    for cls in ("AbstractModel", "PowerModel"):
        src = strip_code(read(os.path.join(game_root, "MegaCrit.Sts2.Core.Models", cls + ".cs")), "cs")
        for m in VIRT_RE.finditer(src):
            n = m.group(1)
            if n not in NOT_HOOKS and n not in names:
                names.append(n)
    return names + PSEUDO_METHODS + PSEUDO_PROPS


def dispatch_scope(game_root, hooks):
    """For each virtual hook: which Hook.* static dispatchers call it and with which state type."""
    src = strip_code(read(os.path.join(game_root, "MegaCrit.Sts2.Core.Hooks/Hook.cs")), "cs")
    starts = [m for m in re.finditer(r"^\tpublic static [^\n]*?(\w+)\(([^\n]*)\)\s*$", src, re.M)]
    res = collections.defaultdict(set)
    hs = set(hooks)
    for i, m in enumerate(starts):
        body = src[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(src)]
        params = m.group(2)
        kind = "combat" if "ICombatState" in params else ("run" if "IRunState" in params else "other")
        for c in set(re.findall(r"\.(\w+)\(", body)):
            if c in hs:
                res[c].add((m.group(1), kind))
    return res


OVR_RE = re.compile(r"\boverride\s+(?:async\s+)?[\w<>\[\]?,. ]+?\s+(\w+)\s*\(")
PROP_RE = re.compile(r"\boverride\s+bool\s+(" + "|".join(PSEUDO_PROPS) + r")\s*(?:=>|\{)")
PSEUDO_RE = re.compile(r"\bpublic\s+decimal\s+(" + "|".join(PSEUDO_METHODS) + r")\s*\(")


def method_body(src, start):
    """Body text of the method whose header starts at `start` (handles => bodies)."""
    j = src.find("{", start)
    k = src.find("=>", start)
    semi = src.find(";", start)
    if k >= 0 and (j < 0 or k < j) and (semi > k):
        return src[k: semi + 1]
    body, _ = block_after(src, start)
    return body


def class_chain(game_root, ns_dirs, name):
    parts, seen = [], set()
    while name and name not in seen:
        seen.add(name)
        path = None
        for d in ns_dirs:
            p = os.path.join(game_root, d, name + ".cs")
            if os.path.exists(p):
                path = p
                break
        if not path:
            break
        src = strip_code(read(path), "cs")
        parts.append((name, path, src))
        m = re.search(r"\bclass\s+" + name + r"\b[^:{]*:\s*(\w+)", src)
        name = m.group(1) if m else None
        if name in ("PowerModel", "CardModel", "RelicModel", "PotionModel", "MonsterModel", "OrbModel",
                    "EnchantmentModel", "AfflictionModel", "AbstractModel", "RunModel"):
            break
    return parts


def trivial(body):
    b = re.sub(r"\s+", " ", body).strip()
    return bool(re.fullmatch(r"(?:=> )?(?:\{ )?(?:return )?(?:Task\.CompletedTask|base\.\w+\([^;]*\)|\w+|true|false);?(?: \})?", b))


def game_overrides(game_root, ns_dirs, name, hookset):
    """{hook: {"cls": defining class, "path":..., "line":..., "trivial": bool, "body": first lines}}"""
    out = {}
    for cls, path, src in class_chain(game_root, ns_dirs, name):
        if cls == "DominionModel":
            continue  # framework overrides; real behaviour is in the protected virtuals below
        for vm in re.finditer(r"\boverride\s+(?:async\s+)?Task\s+(AfterEnemiesEnteredCombat|AfterPlayersEnteredCombat)\s*\(", src):
            for h in DOMINION_FANOUT[vm.group(1)]:
                out.setdefault(h, {"cls": cls + "." + vm.group(1), "path": os.path.relpath(path, game_root),
                                   "line": src.count("\n", 0, vm.start()) + 1, "trivial": False, "size": 0})
        for rx in (OVR_RE, PROP_RE, PSEUDO_RE):
            for m in rx.finditer(src):
                h = m.group(1)
                if h not in hookset or h in out:
                    continue
                body = method_body(src, m.end())
                out[h] = {
                    "cls": cls,
                    "path": os.path.relpath(path, game_root),
                    "line": src.count("\n", 0, m.start()) + 1,
                    "trivial": trivial(body),
                    "size": len([ln for ln in body.splitlines() if ln.strip()]),
                }
    return out


def game_entities(game_root, ns_dirs):
    names = set()
    for d in ns_dirs:
        p = os.path.join(game_root, d)
        if os.path.isdir(p):
            names |= {f[:-3] for f in os.listdir(p) if f.endswith(".cs")}
    return names


# ------------------------------------------------------------------ rust side


def enum_variants(ids_src, enum):
    body, _ = block_after(ids_src, ids_src.index("pub enum " + enum + " "))
    return [m.group(1) for m in re.finditer(r"^\s*(\w+)\s*=\s*\d+,", body, re.M)]


def slots_in(text):
    return re.findall(r"HookSlot::(\w+)", text)


def generated_masks(ids_src, table, variants):
    i = ids_src.index("pub static " + table)
    start = ids_src.index("[", ids_src.index("= [", i))
    end = ids_src.index("\n];", start)
    rows = [ln for ln in ids_src[start + 1: end].splitlines() if ln.strip()]
    assert len(rows) == len(variants), (table, len(rows), len(variants))
    out = {}
    for v, row in zip(variants, rows):
        m = re.search(r"hook_mask:\s*(.*?)\s*\}\s*,\s*$", row)
        out[v] = set(slots_in(m.group(1))) if m else set()
    return out


def statement_at(src, start):
    """Text of a `static/const ... ;` statement starting at `start` (paren aware)."""
    depth = 0
    for j in range(start, len(src)):
        c = src[j]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == ";" and depth == 0:
            return src[start:j]
    return src[start:]


def hand_metas(src, enum, meta_type):
    """Hand-written `static NAME: Meta = ...;` and `Enum::A | Enum::B => Ok(&NAME)` / `if id == Enum::A { return Ok(&NAME)`."""
    consts = {}
    for m in re.finditer(r"\bconst\s+(\w+)\s*:\s*HookMask\s*=", src):
        consts[m.group(1)] = set(slots_in(statement_at(src, m.start())))
    statics = {}
    for m in re.finditer(r"\bstatic\s+(\w+)\s*:\s*" + meta_type + r"\s*=", src):
        st = statement_at(src, m.start())
        s = set(slots_in(st))
        for c, cs in consts.items():
            if re.search(r"\b" + c + r"\b", st):
                s |= cs
        statics[m.group(1)] = s
    mapping = {}
    # match arms, possibly multi-line `A\n | B\n | C => Ok(&NAME)`
    for m in re.finditer(r"((?:\|?\s*" + enum + r"::\w+\s*)+)=>\s*(?:\{\s*)?Ok\(&(\w+)\)", src):
        for v in re.findall(enum + r"::(\w+)", m.group(1)):
            mapping[v] = m.group(2)
    for m in re.finditer(r"if\s+id\s*==\s*" + enum + r"::(\w+)\s*\{\s*return\s+Ok\(&(\w+)\)", src):
        mapping[m.group(1)] = m.group(2)
    return statics, mapping


def fn_body(src, name):
    m = re.search(r"\bfn\s+" + name + r"\b", src)
    if not m:
        return None
    body, _ = block_after(src, m.end())
    return body


def mask_fn_arms(src, fname, enum):
    """`fn x_hook_mask(id) { match id { A | B => Ok(HookMask::EMPTY.with(...)), } }`"""
    body = fn_body(src, fname)
    out = {}
    pending, cur = [], []
    for line in body.splitlines():
        s = line.strip()
        heads = re.findall(enum + r"::(\w+)", line)
        if heads and (s.startswith(enum) or s.startswith("|")):
            pending += heads
            if "=>" in line:
                cur, pending = pending, []
                for h in cur:
                    out.setdefault(h, set())
            else:
                continue
        for h in cur:
            out[h].update(slots_in(line))
    return out


def effective_masks(root, ids_src, variants):
    src_dir = os.path.join(root, "sts2-content/src")
    rd = lambda rel: strip_code(read(os.path.join(src_dir, rel)), "rs")
    gen = {
        "cards": generated_masks(ids_src, "CARD_META_TABLE", variants["CardId"]),
        "powers": generated_masks(ids_src, "POWER_META_TABLE", variants["PowerId"]),
        "relics": generated_masks(ids_src, "RELIC_META_TABLE", variants["RelicId"]),
        "potions": generated_masks(ids_src, "POTION_META_TABLE", variants["PotionId"]),
        "monsters": generated_masks(ids_src, "MONSTER_META_TABLE", variants["MonsterId"]),
        "orbs": generated_masks(ids_src, "ORB_META_TABLE", variants["OrbId"]),
    }
    eff = {k: {e: set(v) for e, v in d.items()} for k, d in gen.items()}
    notes = []

    # powers A-M: generated + bits added in AM_POWER_META
    am = rd("powers/batch_a_m.rs")
    init = statement_at(am, am.index("static AM_POWER_META"))
    temp_ids = re.findall(r"PowerId::(\w+)", fn_body(am, "is_temporary_power_index"))
    for m in re.finditer(r"\bif\s+(.*?)\{(.*?)\}", init, re.S):
        cond, body = m.group(1), m.group(2)
        added = [s for s in slots_in(body)]
        if not added:
            continue
        ids = temp_ids if "is_temporary_power_index" in cond else re.findall(r"PowerId::(\w+)", cond)
        if "!=" in cond:
            continue
        for i in ids:
            eff["powers"][i] |= set(added)
        notes.append(f"powers A-M: +{added} for {len(ids)} ids")
    am_count = int(re.search(r"const AM_POWER_COUNT: usize = (\d+);", am).group(1))
    # powers N-Z: hand-written
    nz = rd("powers/batch_n_z.rs")
    statics, mapping = hand_metas(nz, "PowerId", "PowerMeta")
    for i, v in enumerate(variants["PowerId"]):
        if i >= am_count:
            if v in mapping:
                eff["powers"][v] = set(statics[mapping[v]])
            else:
                eff["powers"][v] = set()
                notes.append(f"powers N-Z: {v} has no meta arm (unsupported)")
    # relics N-Z: hand-written
    rnz = rd("relics/batch_n_z.rs")
    ram = rd("relics/batch_a_m.rs")
    am_rel = int(re.search(r"const AM_RELIC_COUNT: usize = (\d+);", ram).group(1))
    statics, mapping = hand_metas(rnz, "RelicId", "RelicMeta")
    for i, v in enumerate(variants["RelicId"]):
        if i >= am_rel:
            if v in mapping:
                eff["relics"][v] = set(statics[mapping[v]])
            else:
                eff["relics"][v] = set()
                notes.append(f"relics N-Z: {v} has no meta arm")
    # potions, monsters, orbs: hand-written
    for cat, files, enum, mt in (
        ("potions", ["potions/mod.rs"], "PotionId", "PotionMeta"),
        ("monsters", ["monsters/act1.rs", "monsters/act2.rs", "monsters/act3_shared.rs"], "MonsterId", "MonsterMeta"),
        ("orbs", ["orbs_enchantments_afflictions.rs"], "OrbId", "OrbMeta"),
    ):
        seen = set()
        for f in files:
            statics, mapping = hand_metas(rd(f), enum, mt)
            for v, st in mapping.items():
                if st in statics:
                    eff[cat][v] = set(statics[st])
                    seen.add(v)
        for v in variants[enum]:
            if v not in seen:
                eff[cat][v] = set()
                notes.append(f"{cat}: {v} has no meta arm")
    # cards: HeavyShot static, regent overrides
    fool = rd("cards/fool.rs")
    statics, mapping = hand_metas(fool, "CardId", "CardMeta")
    for v, st in mapping.items():
        eff["cards"][v] = set(statics[st])
        notes.append(f"cards: {v} meta replaced by {st} {sorted(statics[st])}")
    reg = rd("cards/regent.rs")
    init = statement_at(reg, reg.index("static REGENT_CARD_META"))
    for m in re.finditer(r"((?:\|?\s*CardId::\w+\s*)+)=>\s*\{(.*?)\}", init, re.S):
        added = slots_in(m.group(2))
        for v in re.findall(r"CardId::(\w+)", m.group(1)):
            eff["cards"][v] |= set(added)
            notes.append(f"cards: {v} +{added}")
    # any other hook_mask assignment in content we do not model -> warn
    for dp, _, fs in os.walk(src_dir):
        for f in fs:
            if not f.endswith(".rs"):
                continue
            rel = os.path.relpath(os.path.join(dp, f), src_dir)
            for ln, line in enumerate(rd(rel).splitlines(), 1):
                if re.search(r"hook_mask\s*=", line) and rel not in ("powers/batch_a_m.rs", "cards/regent.rs"):
                    notes.append(f"WARNING unmodelled hook_mask assignment {rel}:{ln}")
    # enchantments, afflictions, dominions, run models: mask fns
    oea = rd("orbs_enchantments_afflictions.rs")
    db = rd("dread_blitz.rs")
    eff["enchantments"] = mask_fn_arms(oea, "enchantment_hook_mask", "EnchantmentId")
    eff["afflictions"] = mask_fn_arms(oea, "affliction_hook_mask", "AfflictionId")
    eff["dominions"] = mask_fn_arms(db, "dominion_hook_mask", "DominionId")
    eff["runmodels"] = mask_fn_arms(db, "run_model_hook_mask", "RunModelId")
    for k in ("enchantments", "afflictions", "dominions", "runmodels"):
        gen[k] = None
    return gen, eff, notes


# ---- handler attribution

FN_RE = re.compile(r"^(\s*)(?:pub(?:\([\w:]+\))?\s+)?(?:const\s+)?(?:unsafe\s+)?fn\s+(\w+)")
ENUM_ALT = "|".join(ENUMS)
TOK_RE = re.compile(r"\b(" + ENUM_ALT + r")::([A-Z]\w*)")
SLOT_RE = re.compile(r"\bHookSlot::(\w+)")
CALL_RE = re.compile(r"(?<![.\w])([a-z_][a-z0-9_]*)\s*(?:::<[^>]*>)?\(")
HEAD_RE = re.compile(r"^\s*(?:\|\s*)?\(?\s*(?:" + ENUM_ALT + r"|HookSlot)::\w+")


def handler_slot_tokens(line):
    """HookSlot tokens on a line that are tests of the dispatched slot (not masks, not call args)."""
    out = []
    for m in SLOT_RE.finditer(line):
        pre = line[: m.start()]
        post = line[m.end():]
        if re.search(r"(?:\.with|contains|contains_slot|slot_parts)\(\s*$", pre):
            continue
        if re.match(r"\s*as\s+usize", post):
            continue
        if "HookMask" in line or re.search(r"\bconst\s+\w+\s*:", line):
            continue
        if re.search(r"(?:==|!=)\s*$", pre) or re.match(r"\s*(?:==|!=)", post):
            out.append(m.group(1))
            continue
        if re.match(r"^\s*(?:\|\s*)?\(?\s*(?:\w+::\w+\s*,\s*)?$", pre):  # arm head or tuple head
            out.append(m.group(1))
            continue
        if re.search(r"\|\s*$", pre) or "matches!" in line:
            out.append(m.group(1))
            continue
    return out


LISTENER_ID = r"\*?(?:p\.id|power\.id|id|power_id|\*power_id|relic_id|r\.id)"


def comparison_entities(line, in_matches):
    """Entity tokens compared with the listener's own id (p.id == X, matches!(p.id, X | Y))."""
    out = []
    for m in TOK_RE.finditer(line):
        pre, post = line[: m.start()], line[m.end():]
        if (in_matches and re.search(r"matches!\(\s*" + LISTENER_ID + r"\s*,", line)) or \
                re.search(r"matches!\(\s*" + LISTENER_ID + r"\s*,[^)]*$", pre) or \
                re.search(r"(?<![\w.])" + LISTENER_ID + r"\s*==\s*$", pre):
            out.append((m.group(1), m.group(2)))
    return out


def parse_rust_file(rel, src, fn_names_known, predicates):
    """Return (pairs, fns): pairs = list of (enum, entity, slot, rel:line, how);
    fns = {fn: {"slots": unattributed handler slots, "calls": set, "ent_calls": {(enum,ent): set}}}"""
    lines = src.splitlines()
    pairs = []
    fns = {}
    cur_fn, fn_indent = None, None
    ent_stack = []   # (indent, enum, [entities])
    slot_stack = []  # (indent, [slots])
    pending = []     # [(enum, ent)] / [("HookSlot", slot)]
    pending_guard = []
    pending_indent = None
    pending_tuple = False
    matches_depth = 0
    for ln, line in enumerate(lines, 1):
        s = line.strip()
        if not s:
            continue
        ind = len(line) - len(line.lstrip())
        fm = FN_RE.match(line)
        if fm:
            cur_fn, fn_indent = fm.group(2), ind
            fns.setdefault(cur_fn, {"slots": set(), "calls": set(), "ent_calls": collections.defaultdict(set),
                                    "arm_entities": set(), "slot_calls": collections.defaultdict(set),
                                    "line": f"{rel}:{ln}"})
            ent_stack, slot_stack, pending = [], [], []
            continue
        if cur_fn is None:
            continue
        if ind <= fn_indent and s.startswith("}"):
            cur_fn = None
            continue
        # pop finished arms
        if not pending:
            ent_stack = [e for e in ent_stack if e[0] < ind]
            slot_stack = [e for e in slot_stack if e[0] < ind]
        # arm heads
        is_head = False
        if HEAD_RE.match(line) or (pending and (s.startswith("|") or s.startswith("if ") or s.startswith(")"))) or (s == "(" ):
            pat = line.split("=>")[0]
            toks = [(m.group(1), m.group(2)) for m in TOK_RE.finditer(re.split(r"\bif\b", pat)[0])]
            stoks = [("HookSlot", x) for x in SLOT_RE.findall(re.split(r"\bif\b", pat)[0])]
            if s == "(":
                pending, pending_indent, pending_tuple, pending_guard = [], ind, True, []
                continue
            if not pending:
                ent_stack = [e for e in ent_stack if e[0] < ind]
                slot_stack = [e for e in slot_stack if e[0] < ind]
                if not pending_tuple:
                    pending_indent = ind
            pending += toks + stoks
            gparts = re.split(r"\bif\b", pat, maxsplit=1)
            if len(gparts) > 1 and (stoks or any(t[0] == "HookSlot" for t in pending)):
                pending_guard += comparison_entities("if " + gparts[1] + " =>", "matches!" in gparts[1])
            if "=>" in line:
                is_head = True
                ents = [t for t in pending if t[0] != "HookSlot"]
                sl = [t[1] for t in pending if t[0] == "HookSlot"]
                pi = pending_indent if pending_indent is not None else ind
                if ents:
                    ent_stack.append((pi, ents))
                    fns[cur_fn]["arm_entities"] |= set(ents)
                if sl:
                    # a guard naming the listener (`HookSlot::X if p.id == PowerId::Y =>`) narrows the arm to Y
                    slot_stack.append((pi, sl, list(pending_guard)))
                pending, pending_indent, pending_tuple, pending_guard = [], None, False, []
            else:
                # pattern continues only if this line is a bare pattern piece
                if re.fullmatch(r"(?:\|\s*)?\(?\s*(?:\w+::\w+|\"[^\"]*\"|_|\w+)(?:\s*\|\s*\w+::\w+)*\s*,?", s) or pending_tuple:
                    continue
                pending, pending_indent, pending_tuple, pending_guard = [], None, False, []
        elif pending:
            if pending_tuple and re.fullmatch(r'(?:"[^"]*"|_|\w+)?\s*,?', s):
                continue
            pending, pending_indent, pending_tuple, pending_guard = [], None, False, []
        # matches! spans (for comparison tokens)
        in_m = matches_depth > 0
        if "matches!" in line:
            in_m = True
            seg = line[line.index("matches!"):]
            matches_depth = max(0, seg.count("(") - seg.count(")"))
        elif matches_depth > 0:
            matches_depth = max(0, matches_depth + line.count("(") - line.count(")"))
        # attribution of this line
        # outermost arm per enum
        ents_line = []
        seen_enum = set()
        for _, ents in ent_stack:
            enums_here = {en for en, _ in ents}
            for en in enums_here:
                if en not in seen_enum:
                    seen_enum.add(en)
                    ents_line += [(a, b) for a, b in ents if a == en]
        sl_line = set(handler_slot_tokens(line))
        if slot_stack:
            sl_line |= set(slot_stack[-1][1])
        how = "arm"
        if slot_stack and slot_stack[-1][2]:
            ents_line = list(slot_stack[-1][2])
            how = "guarded slot arm"
        if not ents_line:
            ce = comparison_entities(line, in_m)
            for c in CALL_RE.findall(line):
                ce += predicates.get(c, [])
            if ce and (slot_stack or sl_line):
                ents_line = ce
                how = "slot-arm+compare"
        calls = {c for c in CALL_RE.findall(line) if c in fn_names_known and c != cur_fn}
        f = fns[cur_fn]
        if ents_line:
            for en, e in ents_line:
                for x in sl_line:
                    pairs.append((en, e, x, f"{rel}:{ln}", how))
                if calls:
                    f["ent_calls"][(en, e)] |= calls
        else:
            f["slots"] |= set(handler_slot_tokens(line))
            f["calls"] |= calls
            if slot_stack and calls:
                for x in slot_stack[-1][1]:
                    f["slot_calls"][x] |= calls
    return pairs, fns


def generic_dispatcher(name):
    """Top-level per-category dispatchers and kernel fast paths: never treated as helpers."""
    return bool(re.fullmatch(r"dispatch_(?:hook|hook_resolved|hook_cold|detached_hook|\w+_hook)", name)) or \
        "cached" in name or "listener" in name or "multiword" in name


def rust_handlers(root, variants):
    src_dir = os.path.join(root, "sts2-content/src")
    files = []
    for dp, _, fs in os.walk(src_dir):
        for f in sorted(fs):
            if f.endswith(".rs"):
                files.append(os.path.relpath(os.path.join(dp, f), src_dir))
    srcs = {rel: strip_code(read(os.path.join(src_dir, rel)), "rs") for rel in sorted(files)}
    # `type X = HookSlot;` aliases (powers/batch_a_m.rs has HookSlotAlias)
    for rel, s in list(srcs.items()):
        for al in re.findall(r"\btype\s+(\w+)\s*=\s*HookSlot\s*;", s):
            srcs[rel] = re.sub(r"\b" + al + r"::", "HookSlot::", s)
    known = set()
    for s in srcs.values():
        known |= {m.group(2) for m in FN_RE.finditer(s) if True} | set(re.findall(r"\bfn\s+(\w+)", s))
    predicates = {}
    for s in srcs.values():
        for m in re.finditer(r"\bfn\s+(is_\w+)\b", s):
            body = fn_body(s[m.start():], m.group(1)) or ""
            toks = [(a, b) for a, b in TOK_RE.findall(body)]
            if len(toks) >= 3 and not SLOT_RE.search(body) and "card_type" not in m.group(1):
                predicates[m.group(1)] = toks
    pairs, fns = [], {}
    for rel, s in srcs.items():
        p, f = parse_rust_file(rel, s, known, predicates)
        pairs += p
        for k, v in f.items():
            if k in fns:
                fns[k]["slots"] |= v["slots"]
                fns[k]["calls"] |= v["calls"]
                for kk, vv in v["ent_calls"].items():
                    fns[k]["ent_calls"][kk] |= vv
                fns[k]["arm_entities"] |= v["arm_entities"]
                for kk, vv in v["slot_calls"].items():
                    fns[k]["slot_calls"][kk] |= vv
            else:
                fns[k] = v
    # entity -> slots, with locations
    handled = collections.defaultdict(dict)  # (enum, ent) -> {slot: loc}
    for en, e, x, loc, how in pairs:
        handled[(en, e)].setdefault(x, f"{loc} ({how})")
    # helper call graph: slots referenced (unattributed) in callees, depth 3, small helpers only
    slot_snakes = {snake(x): x for x in HOOKSLOTS}

    def closure(fn, depth, seen):
        if fn in seen or depth > 3 or fn not in fns:
            return set()
        seen.add(fn)
        out = set(fns[fn]["slots"])
        for c in fns[fn]["calls"]:
            if not generic_dispatcher(c):
                out |= closure(c, depth + 1, seen)
        return out

    for fn, info in fns.items():
        for key, calls in info["ent_calls"].items():
            for c in calls:
                if generic_dispatcher(c):
                    continue
                for ss, x in slot_snakes.items():
                    if c.endswith("_" + ss) or c == ss:
                        handled[key].setdefault(x, f"{fns[c]['line']} (helper {c} named after slot)")
                sl = closure(c, 1, set())
                if len(sl) > 8:
                    continue
                for x in sl:
                    handled[key].setdefault(x, f"{fns[c]['line']} (helper {c} called from {fns[fn]['line'].split(':')[0]})")
    # slot arm (no entity) calling a helper that matches on entities: those entities handle the slot
    def arm_closure(fn, depth, seen):
        if fn in seen or depth > 2 or fn not in fns or generic_dispatcher(fn):
            return set()
        seen.add(fn)
        out = set(fns[fn]["arm_entities"])
        for c in fns[fn]["calls"]:
            out |= arm_closure(c, depth + 1, seen)
        return out

    for fn, info in fns.items():
        for x, calls in info["slot_calls"].items():
            for c in calls:
                ents = arm_closure(c, 1, set())
                if 0 < len(ents) <= 80:
                    for key in ents:
                        handled[key].setdefault(x, f"{fns[c]['line']} (slot arm in {fn} calls {c})")
    # fn names that contain both an entity and a slot name
    dir_enum = {"powers": "PowerId", "relics": "RelicId", "cards": "CardId", "monsters": "MonsterId", "potions": "PotionId"}
    for fn, info in fns.items():
        d = info["line"].split("/")[0]
        for en in ([dir_enum[d]] if d in dir_enum else ENUMS):
            for v in variants[en]:
                base = v[:-5] if en == "PowerId" and v.endswith("Power") and len(v) > 5 else v
                sn = snake(base)
                if len(sn) < 5 or not fn.startswith(sn + "_"):
                    continue
                rest = fn[len(sn) + 1:]
                hits = [(len(ss), x) for ss, x in slot_snakes.items()
                        if rest == ss or rest.startswith(ss + "_") or rest.endswith("_" + ss)]
                if hits:
                    x = max(hits)[1]
                    handled[(en, v)].setdefault(x, f"{info['line']} (fn name {fn})")
    return handled, srcs


def other_refs(root, srcs, en, ent):
    """Count references to Enum::Ent across content + kernel (for manual review)."""
    pat = re.compile(r"\b" + en + "::" + ent + r"\b")
    n = 0
    locs = []
    for rel, s in srcs.items():
        for ln, line in enumerate(s.splitlines(), 1):
            if pat.search(line):
                n += 1
                if len(locs) < 12:
                    locs.append(f"content/{rel}:{ln}")
    kd = os.path.join(root, "sts2-kernel/src")
    for f in sorted(os.listdir(kd)):
        if f.endswith(".rs"):
            for ln, line in enumerate(read(os.path.join(kd, f)).splitlines(), 1):
                if pat.search(line):
                    n += 1
                    locs.append(f"kernel/{f}:{ln}")
    return n, locs


HOOKSLOTS = []


# ------------------------------------------------------------------ main


def load_reviewed(path):
    rev = {}
    if not path or not os.path.exists(path):
        return rev
    for line in read(path).splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        p = line.split("\t")
        if len(p) < 5:
            continue
        rev[(p[0], p[1], p[2], p[3])] = (p[4], p[5] if len(p) > 5 else "")
    return rev


VERDICTS = ["真实缺失", "等价实现", "无需实现", "脚本误报", "无法判断"]


def main():
    global HOOKSLOTS
    ap = argparse.ArgumentParser()
    ap.add_argument("game_root")
    ap.add_argument("project_root")
    ap.add_argument("--category", default="all")
    ap.add_argument("--out", default=None)
    ap.add_argument("--reviewed", default=None)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    root, groot = a.project_root, a.game_root
    out = a.out or os.path.join(root, "target/hooks-audit")
    os.makedirs(out, exist_ok=True)
    rev = load_reviewed(a.reviewed or os.path.join(root, "tools/hooks_audit_reviewed.tsv"))

    hooks_src = read(os.path.join(root, "sts2-types/src/hooks.rs"))
    HOOKSLOTS = re.findall(r"^\s*(\w+)\s*=\s*\d+,", block_after(hooks_src, hooks_src.index("pub enum HookSlot"))[0], re.M)
    ids_src = read(os.path.join(root, "sts2-types/src/generated_ids.rs"))
    variants = {en: enum_variants(ids_src, en) for en in ENUMS}

    # ---- hook mapping
    ghooks = game_hooks(groot)
    disp = dispatch_scope(groot, ghooks)
    mapping = {}
    for h in ghooks:
        slot = RENAMED.get(h, h)
        mapping[h] = slot if slot in HOOKSLOTS else None
    rust_only = [s for s in HOOKSLOTS if s not in mapping.values()]
    combat = {h for h in ghooks if h not in OUT_OF_COMBAT}
    hook_rows = []
    for h in ghooks:
        hook_rows.append({
            "hook": h, "slot": mapping[h] or NON_SLOT.get(h, ""), "combat": h in combat,
            "why_out": OUT_OF_COMBAT.get(h, ""),
            "dispatch": sorted(f"{n}({k})" for n, k in disp.get(h, ())),
        })
    print(f"[hooks] game hooks {len(ghooks)} (virtual {len(ghooks) - len(PSEUDO_METHODS) - len(PSEUDO_PROPS)} + pseudo {len(PSEUDO_METHODS) + len(PSEUDO_PROPS)}), "
          f"mapped to HookSlot {sum(1 for h in ghooks if mapping[h])}, combat {len(combat)}, out-of-combat {len(ghooks) - len(combat)}")
    print("[hooks] combat hooks without HookSlot:", " ".join(h for h in ghooks if h in combat and not mapping[h]))
    print("[hooks] out-of-combat hooks that have a HookSlot:", " ".join(h for h in ghooks if h not in combat and mapping[h]))
    print("[hooks] HookSlot values without a game hook:", " ".join(rust_only))
    kernel_src = "\n".join(read(os.path.join(dp, f)) for dp, _, fs in os.walk(os.path.join(root, "sts2-kernel/src"))
                           for f in fs if f.endswith(".rs"))
    undispatched = [x for x in HOOKSLOTS if not re.search(r"HookSlot::" + x + r"\b", kernel_src)]
    print("[hooks] HookSlot values the kernel never dispatches (masks/handlers on them are dead):", " ".join(undispatched) or "-")
    for r in hook_rows:
        r["kernel_dispatches"] = bool(r["slot"]) and r["slot"] in HOOKSLOTS and r["slot"] not in undispatched
    json.dump(hook_rows, open(os.path.join(out, "hooks.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    gen, eff, notes = effective_masks(root, ids_src, variants)
    for n in notes:
        if n.startswith("WARNING"):
            print(n)
    handled, srcs = rust_handlers(root, variants)
    slot_of = {h: mapping[h] for h in ghooks if mapping[h]}
    combat_slots = {slot_of[h] for h in combat if h in slot_of}
    hook_of_slot = {v: k for k, v in slot_of.items()}

    cats = list(CATS) if a.category == "all" else [a.category]
    summary = {}
    for cat in cats:
        enum, ns = CATS[cat]
        gnames = game_entities(groot, ns[:1] if cat == "dominions" else ns)
        rows = []
        flags = []
        stat = collections.Counter()
        vcount = collections.Counter()
        for v in variants[enum]:
            ov = game_overrides(groot, ns, v, set(ghooks)) if (v in gnames) else None
            if ov is None:
                stat["no_game_class"] += 1
            G = {h for h in (ov or {}) if h in combat}
            Gs = {slot_of[h] for h in G if h in slot_of}
            G_unmapped = {h for h in G if h not in slot_of}
            M = {s for s in eff[cat].get(v, set()) if s in combat_slots or s not in hook_of_slot}
            R = {s for s in handled.get((enum, v), {}) if s in combat_slots or s not in hook_of_slot}
            stat["entities"] += 1
            ent_flags = []
            for s in sorted(Gs | M | R):
                g, m, r = s in Gs, s in M, s in R
                kind = None
                if g and not m and not r:
                    kind = "A"
                elif r and not m:
                    kind = "B"
                elif m and not r:
                    kind = "C"
                elif r and not g:
                    kind = "D"
                if kind:
                    h = hook_of_slot.get(s, s)
                    info = (ov or {}).get(h, {})
                    vv = rev.get((cat, v, h, kind))
                    f = {
                        "cat": cat, "entity": v, "hook": h, "slot": s, "flag": kind,
                        "game": f"{info.get('path')}:{info.get('line')}" if info else "",
                        "game_class": info.get("cls", ""), "trivial": info.get("trivial", False),
                        "game_size": info.get("size", 0),
                        "gen_mask": (s in gen[cat].get(v, set())) if gen.get(cat) else None,
                        "rust": handled.get((enum, v), {}).get(s, ""),
                        "verdict": vv[0] if vv else "unreviewed", "note": vv[1] if vv else "",
                    }
                    if kind in ("A", "C"):
                        n, locs = other_refs(root, srcs, enum, v)
                        f["refs"] = n
                        f["ref_locs"] = locs
                    ent_flags.append(f)
                    stat[kind] += 1
                    vcount[(kind, f["verdict"])] += 1
            for h in sorted(G_unmapped):
                info = ov[h]
                vv = rev.get((cat, v, h, "U"))
                ent_flags.append({"cat": cat, "entity": v, "hook": h, "slot": None, "flag": "U",
                                  "game": f"{info['path']}:{info['line']}", "game_class": info["cls"],
                                  "trivial": info["trivial"], "game_size": info["size"],
                                  "verdict": vv[0] if vv else "unreviewed", "note": vv[1] if vv else ""})
                stat["U"] += 1
                vcount[("U", vv[0] if vv else "unreviewed")] += 1
            if not ent_flags and (Gs or M or R):
                stat["consistent"] += 1
            elif not ent_flags:
                stat["no_combat_hooks"] += 1
            flags += ent_flags
            rows.append({"entity": v, "game_has_class": ov is not None,
                         "game": sorted(G), "mask": sorted(M), "handled": sorted(R),
                         "gen_mask": sorted(gen[cat].get(v, set())) if gen.get(cat) else None})
        game_only = sorted(n for n in gnames if n not in set(variants[enum]) and cat != "runmodels")
        summary[cat] = {"stat": dict(stat), "verdicts": {f"{k}/{vv}": n for (k, vv), n in sorted(vcount.items())},
                        "game_classes_not_in_rust": game_only}
        print(f"[{cat}] entities {stat['entities']} (no game class {stat['no_game_class']}), consistent {stat['consistent']}, "
              f"no combat hooks {stat['no_combat_hooks']}; A {stat['A']} B {stat['B']} C {stat['C']} D {stat['D']} "
              f"U(unmapped game hook) {stat['U']}")
        vc = collections.Counter(f["verdict"] for f in flags)
        print(f"[{cat}]   verdicts: {dict(vc)}")
        if game_only:
            desc = []
            for n in game_only:
                ov = game_overrides(groot, ns, n, set(ghooks))
                ch = sorted(h for h in ov if h in combat)
                desc.append(n + (f"[{','.join(ch)}]" if ch else ""))
            summary[cat]["game_classes_not_in_rust"] = desc
            print(f"[{cat}]   game classes without Rust enum variant (combat hooks they override): {len(game_only)} {' '.join(desc)}")
        if a.verbose:
            for f in flags:
                print(f"   {f['flag']} {f['entity']:30s} {f['hook']:38s} {f['verdict']:8s} game={f['game']} rust={f.get('rust', '')}"
                      + (" trivial" if f.get("trivial") else "") + (f" refs={f.get('refs')}" if "refs" in f else ""))
        with open(os.path.join(out, cat + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"rows": rows, "flags": flags, "summary": summary[cat]}, fh, ensure_ascii=False, indent=1)
    json.dump({"summary": summary, "mask_notes": notes}, open(os.path.join(out, "summary.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    used = set()
    for cat in cats:
        for f in json.load(open(os.path.join(out, cat + ".json"), encoding="utf-8"))["flags"]:
            used.add((f["cat"], f["entity"], f["hook"], f["flag"]))
    stale = [k for k in rev if k not in used and k[0] in cats]
    if stale:
        print(f"[reviewed] {len(stale)} TSV rows no longer match a flag (stale):")
        for k in stale[:30]:
            print("   ", "\t".join(k))


if __name__ == "__main__":
    main()
