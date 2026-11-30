"""Compare hard-coded card numbers in rust/sts2-content against the decompiled game.

usage: check_card_numbers.py <decompiled-root> <rust-root>

Game side : CanonicalVars base values + OnUpgrade deltas + constructor cost.
Rust side : every `if upg { A } else { B }` pair inside a `CardId::X => ...` arm,
            and canonical_energy_cost from generated_ids.rs.
A Rust pair (B, A) is "explained" when some game var has base == B and upgraded == A.
"""
import os
import re
import sys
import collections

game_root, rust_root = sys.argv[1], sys.argv[2]
cards_dir = os.path.join(game_root, "MegaCrit.Sts2.Core.Models.Cards")


def block_after(src, start):
    i = src.find("{", start)
    if i < 0:
        return ""
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[i + 1 : j]
    return ""


VAR_RE = re.compile(
    r"new\s+(\w+Var|DynamicVar)(?:<(\w+)>)?\(\s*(?:\"(\w+)\"\s*,\s*)?(-?\d+(?:\.\d+)?)m?"
)
UPG_RE = re.compile(
    r"DynamicVars(?:\.(\w+)|\[\"(\w+)\"\])\.UpgradeValueBy\((-?\d+(?:\.\d+)?)m?\)"
)
COST_UPG_RE = re.compile(r"EnergyCost\.UpgradeBy\((-?\d+)\)")
CTOR_RE = re.compile(r":\s*base\((-?\d+)\s*,\s*CardType\.(\w+)")


def var_keys(kind, generic, name):
    keys = set()
    if name:
        keys.add(name)
    if generic:
        keys.add(generic)
        if generic.endswith("Power"):
            keys.add(generic[: -len("Power")])
    if kind != "DynamicVar":
        keys.add(kind[: -len("Var")])
    return keys


game = {}
for fn in os.listdir(cards_dir):
    if not fn.endswith(".cs"):
        continue
    src = open(os.path.join(cards_dir, fn), encoding="utf-8", errors="replace").read()
    cls = fn[:-3]
    vars_ = []
    m = re.search(r"CanonicalVars\s*=>", src)
    if m:
        # expression-bodied property: take text up to the terminating ';' at depth 0
        seg = src[m.end() : m.end() + 4000]
        end = seg.find(";\n")
        seg = seg[: end if end > 0 else len(seg)]
        for vm in VAR_RE.finditer(seg):
            kind, generic, name, val = vm.groups()
            vars_.append({"keys": var_keys(kind, generic, name), "base": float(val), "delta": 0.0})
    um = re.search(r"void\s+OnUpgrade\s*\(\)", src)
    cost_delta = 0
    unmatched_upgrades = []
    if um:
        body = block_after(src, um.end())
        for u in UPG_RE.finditer(body):
            key = u.group(1) or u.group(2)
            delta = float(u.group(3))
            hit = [v for v in vars_ if key in v["keys"]]
            if not hit:
                hit = [v for v in vars_ if any(k.startswith(key) or key.startswith(k) for k in v["keys"])]
            if hit:
                hit[0]["delta"] += delta
            else:
                unmatched_upgrades.append((key, delta))
        cm = COST_UPG_RE.search(body)
        if cm:
            cost_delta = int(cm.group(1))
    ctor = CTOR_RE.search(src)
    game[cls] = {
        "vars": vars_,
        "cost": int(ctor.group(1)) if ctor else None,
        "cost_delta": cost_delta,
        "unmatched": unmatched_upgrades,
    }

# ---- Rust side -------------------------------------------------------------
ids_src = open(os.path.join(rust_root, "sts2-types/src/generated_ids.rs"), encoding="utf-8").read()
enum_body = block_after(ids_src, ids_src.index("pub enum CardId"))
card_ids = {}
for m in re.finditer(r"^\s*(\w+)\s*=\s*(\d+),", enum_body, re.M):
    card_ids[int(m.group(2))] = m.group(1)
table = ids_src[ids_src.index("pub static CARD_META_TABLE") :]
table = table[: table.index("];")]
costs = [int(x) for x in re.findall(r"canonical_energy_cost:\s*(-?\d+)", table)]
rust_cost = {}
# the table is indexed by CardId; index 0 may be a None placeholder
offset = 0 if len(costs) == max(card_ids) + 1 else None
for idx, name in card_ids.items():
    if offset is not None and idx < len(costs):
        rust_cost[name] = costs[idx]

ARM_RE = re.compile(r"^(\s*)((?:\|\s*)?CardId::(\w+))(.*)$")
PAIR_RE = re.compile(r"if\s+upg\s*\{\s*(-?\d+)\s*\}\s*else\s*\{\s*(-?\d+)\s*\}")
rust_pairs = collections.defaultdict(list)
content_cards = os.path.join(rust_root, "sts2-content/src/cards")
for fn in sorted(os.listdir(content_cards)):
    if not fn.endswith(".rs"):
        continue
    lines = open(os.path.join(content_cards, fn), encoding="utf-8").read().split("\n")
    current, indent = [], None
    pending = []  # names of a multi-pattern arm not yet closed by "=>"
    for ln, line in enumerate(lines, 1):
        m = ARM_RE.match(line)
        if m:
            ind = len(m.group(1)) - (2 if m.group(2).startswith("|") else 0)
            names = re.findall(r"CardId::(\w+)", line.split("=>")[0])
            if "=>" in line:
                current, indent = pending + names, ind
                pending = []
            else:
                pending += names
                current = []
                continue
        else:
            # a multi-line pattern only continues across consecutive `CardId::` lines
            pending = []
            if indent is not None and line.strip() and (len(line) - len(line.lstrip())) < indent:
                current, indent = [], None
        for pm in PAIR_RE.finditer(line):
            for name in current:
                rust_pairs[name].append((int(pm.group(2)), int(pm.group(1)), f"{fn}:{ln}"))

# ---- compare ---------------------------------------------------------------
missing_in_game = sorted(n for n in rust_pairs if n not in game)
checked = ok = 0
bad = []
for name, pairs in sorted(rust_pairs.items()):
    g = game.get(name)
    if not g:
        continue
    allowed = {(v["base"], v["base"] + v["delta"]) for v in g["vars"]}
    if g["cost"] is not None:
        allowed.add((float(g["cost"]), float(g["cost"] + g["cost_delta"])))
    for base, upg, where in pairs:
        checked += 1
        if (float(base), float(upg)) in allowed:
            ok += 1
        else:
            bad.append((name, base, upg, where, sorted(allowed), g["unmatched"]))

cost_checked = cost_bad = 0
cost_diffs = []
for name, c in sorted(rust_cost.items()):
    g = game.get(name)
    if not g or g["cost"] is None:
        continue
    cost_checked += 1
    if g["cost"] != c:
        cost_bad += 1
        cost_diffs.append((name, c, g["cost"]))

print(f"game cards parsed: {len(game)}; rust CardId variants: {len(card_ids)}; rust cost table rows: {len(costs)}")
print(f"rust cards with upg pairs: {len(rust_pairs)} (not found in game by class name: {len(missing_in_game)} {missing_in_game[:12]})")
print(f"upg pairs checked: {checked}  explained by a game var: {ok}  unexplained: {len(bad)}")
print(f"base cost checked: {cost_checked}  different: {cost_bad}")
for d in cost_diffs[:40]:
    print("  COST", d)
print("--- unexplained pairs (rust base->upg | game allowed)")
for name, base, upg, where, allowed, unmatched in bad:
    al = ", ".join(f"{a:g}->{b:g}" for a, b in allowed)
    extra = f" unmatched-upgrades={unmatched}" if unmatched else ""
    print(f"  {name:28s} {base}->{upg}  {where:28s} | {al}{extra}")
