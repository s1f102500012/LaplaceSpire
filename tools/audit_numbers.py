"""Audit hard-coded numbers in sts2-content against the decompiled v0.114.0 game.

usage:
  python3 tools/audit_numbers.py <decompiled-root> <project-root>
         [--category cards|monsters|potions|relics|powers|all]
         [--out target/numbers-audit] [--reviewed tools/numbers_audit_reviewed.tsv]

Checks (card upgrade pairs and base costs stay in tools/check_card_numbers.py):

  cards     CARD_META_TABLE (type, rarity, target, cost, star cost, max upgrade
            level, base keywords) vs the card class constructor and overrides;
            literal heuristic for numbers that are not `if upg {A} else {B}` pairs.
  monsters  ascension triples (level, ascended value, normal value) in Rust vs
            AscensionHelper.GetValueIfAscension(level, ascended, normal) in the
            monster class; initial HP ranges (normal and ToughEnemies, no Dread);
            literal heuristic for the remaining numbers.
  potions / relics / powers
            literal heuristic: numbers that appear in the Rust code attributed to
            an entity but nowhere in that entity's game class.

Literal heuristic: Rust numbers are attributed to an entity by the enclosing
`Enum::Name =>` match arm (multi-pattern and multi-line patterns included) or
by a helper fn whose name starts with the entity's snake_case name. |v| in
{0, 1}, array capacities `[T; N]` and `with_capacity(N)` are ignored. Values
are compared by absolute value; Dec::from_parts(m, s) is folded to m/10^s.
A flag only means "Rust has a number the game class does not spell out"; each
flag needs a human verdict. Verdicts live in the --reviewed TSV
(category, entity, value, verdict, note) and are joined onto the output.
"""
import argparse
import collections
import json
import os
import re
import sys
from decimal import Decimal

# --------------------------------------------------------------------------- utils


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def strip_code(src, lang):
    """Blank out comments and string/char literals, keeping line structure."""
    out = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        two = src[i : i + 2]
        if two == "//":
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif two == "/*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", src[i:j]))
            i = j
        elif c == '"' or (lang == "cs" and two in ('$"', '@"')):
            start = i
            i += 1 if c == '"' else 2
            while i < n and src[i] != '"':
                if src[i] == "\\":
                    i += 1
                i += 1
            i += 1
            out.append('"' + re.sub(r"[^\n]", " ", src[start + 1 : i - 1]) + '"')
        elif c == "'" and lang == "cs" and re.match(r"'(\\.|[^\\'])'", src[i : i + 4]):
            m = re.match(r"'(\\.|[^\\'])'", src[i : i + 4])
            out.append("' '")
            i += len(m.group(0))
        else:
            out.append(c)
            i += 1
    return "".join(out)


def norm(v):
    d = abs(Decimal(v))
    d = d.normalize()
    s = format(d, "f")
    return s


TRIVIAL = {"0", "1"}

RUST_NUM = re.compile(
    r"(?<![\w.])(\d[\d_]*(?:\.\d+)?)(?:_?(?:i8|i16|i32|i64|u8|u16|u32|u64|usize|isize|f32|f64))?(?!\w)(?!\.\d)"
)
# local index tables: `CardId::X => Some(12),` / `12 => Some(RelicId::X),`
INDEX_LINE = re.compile(r"^\s*(?:\|\s*)?(?:\w+::\w+\s*=>\s*Some\(\s*\d+\s*\)|\d+\s*=>\s*Some\(\s*\w+::\w+\s*\))\s*,?\s*$")
RUST_RANGE_END = re.compile(r"\.\.=?(\d+)\b")
FROM_PARTS = re.compile(r"Dec::from_parts\(\s*(-?\d+)\s*,\s*(\d+)\s*\)")
CAPACITY = re.compile(
    r";\s*\d+\s*\]|with_capacity\(\s*\d+\s*\)|<<\s*\d+|>>\s*\d+|Dec::from_parts\([^,()]*(?:\([^()]*\))?[^,()]*,\s*\d+\s*\)"
)
CS_NUM = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?:[mMfFdDuUlL])?(?![\w.])")


DEC_CONSTS = {"TWO": "2", "HALF": "0.5", "THREE_QUARTERS": "0.75", "SEVENTY_PERCENT": "0.7", "ONE_POINT_FIVE": "1.5"}
DEC_CONST_RE = re.compile(r"\bDec::(" + "|".join(DEC_CONSTS) + r")\b")


def rust_numbers(line, raw=False):
    """Numeric literals on one stripped Rust line -> list of normalised strings.
    raw=True keeps array lengths / shift counts (used for the reverse check)."""
    if INDEX_LINE.match(line):
        return []
    vals = [DEC_CONSTS[m.group(1)] for m in DEC_CONST_RE.finditer(line)]
    for m in FROM_PARTS.finditer(line):
        vals.append(norm(Decimal(m.group(1)).scaleb(-int(m.group(2)))))
    line = FROM_PARTS.sub(" ", line)
    if raw:
        line = re.sub(r"Dec::from_parts\([^,()]*(?:\([^()]*\))?[^,()]*,\s*\d+\s*\)", " ", line)
    else:
        line = CAPACITY.sub(" ", line)
    for m in RUST_NUM.finditer(line):
        vals.append(norm(m.group(1).replace("_", "")))
    for m in RUST_RANGE_END.finditer(line):
        vals.append(norm(m.group(1)))
    return [v for v in vals if v not in TRIVIAL]


def cs_numbers(src):
    return {norm(m.group(1)) for m in CS_NUM.finditer(src)}


def snake(name):
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    return s.lower()


def block_after(src, start):
    i = src.find("{", start)
    if i < 0:
        return "", -1
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[i + 1 : j], i + 1
    return "", -1


# ---------------------------------------------------------------- rust attribution

FN_RE = re.compile(r"^(\s*)(?:pub(?:\([\w:]+\))?\s+)?(?:const\s+)?fn\s+(\w+)")


def attribute(lines, enum, names, strip_suffixes=("Power", "Monster")):
    """Return, for every line, the list of entity names it belongs to."""
    fn_map = {}
    for nm in names:
        fn_map.setdefault(snake(nm), nm)
        for suf in strip_suffixes:
            if nm.endswith(suf) and len(nm) > len(suf):
                fn_map.setdefault(snake(nm[: -len(suf)]), nm)
    head_re = re.compile(r"^\s*(?:\|\s*)?\(?\s*" + enum + r"::(\w+)")
    result = []
    base, base_indent = [], None
    current, indent = [], None
    pending, pending_indent = [], None
    open_paren = None
    for line in lines:
        ind = len(line) - len(line.lstrip())
        fm = FN_RE.match(line)
        if fm:
            # helper fn: the longest entity snake name found as whole words in the fn name
            parts = fm.group(2).split("_")
            ent, best = None, 0
            for i in range(len(parts)):
                for k in range(len(parts), i, -1):
                    cand = "_".join(parts[i:k])
                    if cand in fn_map and len(cand) > best and len(cand) >= 4:
                        ent, best = fn_map[cand], len(cand)
            base = [ent] if ent else []
            base_indent = ind
            current, indent, pending = list(base), base_indent, []
            result.append(list(current))
            continue
        stripped = line.strip()
        if stripped == "(":
            # opening paren of a tuple pattern spread over several lines
            open_paren = ind
            result.append(list(current))
            continue
        hm = head_re.match(line)
        if hm:
            pat = line.split("=>")[0]
            found = re.findall(enum + r"::(\w+)", pat)
            if not pending:
                if open_paren is not None:
                    pending_indent = open_paren
                else:
                    pending_indent = ind - (2 if stripped.startswith("|") else 0)
            open_paren = None
            if "=>" in line:
                current, indent = pending + found, pending_indent
                pending, pending_indent = [], None
                result.append(list(current))
            else:
                pending += found
                # may be a false head (an enum value passed as an argument)
                result.append(list(current) if current else list(pending))
            continue
        open_paren = None
        if pending:
            # rest of a multi-line tuple pattern: blanked strings, `_`, `) =>`
            if re.fullmatch(r'(?:"[^"]*"|_|\w+)?\s*,?', stripped):
                result.append(list(current) if current else list(pending))
                continue
            if re.match(r"\)\s*(?:if\b[^=]*)?=>", stripped):
                current, indent = list(pending), pending_indent
                pending, pending_indent = [], None
                result.append(list(current))
                continue
            # a multi-line pattern only continues across consecutive head lines
            pending, pending_indent = [], None
        if indent is not None and line.strip() and ind <= indent and current != base:
            current, indent = list(base), base_indent
        elif base_indent is not None and line.strip() and ind <= base_indent and line.strip().startswith("}"):
            base, base_indent = [], None
            current, indent = [], None
        result.append(list(current))
    return result


SHARED_RS = ["lib.rs", "orbs_enchantments_afflictions.rs", "dread_blitz.rs"]


def rust_files(root, sub, shared=True):
    """The category's own files plus the crate-level files that hold hot paths."""
    base = os.path.join(root, "sts2-content/src")
    d = os.path.join(base, sub)
    files = [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".rs")]
    if shared:
        files += [os.path.join(base, f) for f in SHARED_RS]
    return files


def enum_variants(ids_src, enum):
    body, _ = block_after(ids_src, ids_src.index("pub enum " + enum + " "))
    return [m.group(1) for m in re.finditer(r"^\s*(\w+)\s*=\s*\d+,", body, re.M)]


# ------------------------------------------------------------------ literal check


def literal_check(cat, rust_attr, game_nums, skip=None):
    """rust_attr: {entity: [(value, where)]}; game_nums: {entity: set}."""
    flags, checked_entities, total, percent_ok = [], 0, 0, 0
    for ent, vals in sorted(rust_attr.items()):
        if ent not in game_nums:
            continue
        checked_entities += 1
        by_val = collections.defaultdict(list)
        for v, where in vals:
            if skip and (ent, v, where) in skip:
                continue
            by_val[v].append(where)
        for v, wheres in sorted(by_val.items(), key=lambda kv: Decimal(kv[0])):
            total += 1
            if v in game_nums[ent]:
                continue
            d = Decimal(v)
            if d < 1 and {norm(d * 100), norm((1 - d) * 100)} & game_nums[ent]:
                percent_ok += 1  # e.g. Rust Dec::HALF vs game DynamicVar("HealPercent", 50m)
                continue
            flags.append({"category": cat, "entity": ent, "value": v, "where": wheres})
    return {"entities": checked_entities, "values": total, "percent_equivalent": percent_ok, "flags": flags}


def collect_rust_numbers(root, sub, enum, names, exclude_spans=None, raw=False):
    out = collections.defaultdict(list)
    unattributed = 0
    for path in rust_files(root, sub):
        rel = os.path.relpath(path, root)
        src = strip_code(read(path), "rs")
        lines = src.split("\n")
        attr = attribute(lines, enum, names)
        for ln, (line, ents) in enumerate(zip(lines, attr), 1):
            if exclude_spans:
                line = exclude_spans(rel, ln, line)
            nums = rust_numbers(line, raw)
            if not nums:
                continue
            if not ents:
                unattributed += len(nums)
            for e in ents:
                for v in nums:
                    out[e].append((v, f"{rel}:{ln}"))
    return out, unattributed


def load_class(game_root, ns, name):
    """Stripped source of a game class plus its base classes in the same namespace
    (e.g. MysteriousKnight : FlailKnight, DecimillipedeSegmentBack : DecimillipedeSegment)."""
    d = os.path.join(game_root, ns)
    parts, seen = [], set()
    while name and name not in seen:
        seen.add(name)
        p = os.path.join(d, name + ".cs")
        if not os.path.exists(p):
            break
        src = strip_code(read(p), "cs")
        parts.append(src)
        m = re.search(r"\bclass\s+" + name + r"\b[^:{]*:\s*(\w+)", src)
        name = m.group(1) if m else None
    return "\n".join(parts) if parts else None


def game_class_numbers(game_root, ns, names, extra=None):
    res = {}
    for nm in names:
        src = load_class(game_root, ns, nm)
        if src is None:
            continue
        nums = cs_numbers(src)
        if extra:
            nums |= extra(nm, src)
        res[nm] = nums
    return res


# ------------------------------------------------------------------ reverse check

DECL_VAR_RE = re.compile(
    r"new\s+(\w+Var|DynamicVar)(?:<(\w+)>)?\(\s*(?:\"([^\"]*)\"\s*,\s*)?(-?\d+(?:\.\d+)?)m?"
)
DECL_PROP_RE = re.compile(r"\b(?:private|protected|public)?\s*(?:const\s+)?(?:int|decimal)\s+(\w+)\s*(?:=>|=)\s*(-?\d+(?:\.\d+)?)m?\s*;")


def game_declared(src, with_props=False):
    """Named game values: CanonicalVars entries (and, for monsters, int properties)."""
    out = []
    for m in DECL_VAR_RE.finditer(src):
        kind, gen, name, val = m.groups()
        label = name or gen or kind
        out.append((label, norm(val)))
    if with_props:
        for m in DECL_PROP_RE.finditer(src):
            out.append((m.group(1), norm(m.group(2))))
    return [(l, v) for l, v in out if v not in TRIVIAL]


def reverse_check(cat, game_decl, rust_all):
    """Game-declared values that never appear among the entity's Rust numbers."""
    flags, checked, no_arm, percent_ok = [], 0, [], 0
    for ent, decl in sorted(game_decl.items()):
        if not decl:
            continue
        if ent not in rust_all:
            no_arm.append(ent)
            continue
        rs = {v for v, _ in rust_all[ent]}
        for label, v in sorted(set(decl)):
            checked += 1
            if v in rs:
                continue
            d = Decimal(v)
            pct = {norm(d / 100), norm(1 - d / 100)} if d < 100 else {norm(d / 100)}
            if pct & rs:
                percent_ok += 1
                continue
            flags.append({"category": cat, "entity": ent, "value": v, "label": label})
    return {"checked": checked, "percent_equivalent": percent_ok, "flags": flags, "no_rust_numbers": no_arm}


# -------------------------------------------------------------------------- cards

CARD_VAR_RE = re.compile(
    r"new\s+(\w+Var|DynamicVar)(?:<(\w+)>)?\(\s*(?:\"[^\"]*\"\s*,\s*)?(-?\d+(?:\.\d+)?)m?"
)
CARD_UPG_RE = re.compile(r"\.Upgrade(?:Value)?By\((-?\d+(?:\.\d+)?)m?\)")


def card_upgrade_extra(nm, src):
    """base + every upgrade delta, so upgraded values count as 'spelled out'."""
    bases = [Decimal(m.group(3)) for m in CARD_VAR_RE.finditer(src)]
    ctor = re.search(r":\s*base\((-?\d+)\s*,", src)
    if ctor:
        bases.append(Decimal(ctor.group(1)))
    deltas = [Decimal(m.group(1)) for m in CARD_UPG_RE.finditer(src)]
    out = set()
    for b in bases:
        for d in deltas:
            out.add(norm(b + d))
    return out


UPG_PAIR_RE = re.compile(r"if\s+upg\s*\{\s*-?\d+\s*\}\s*else\s*\{\s*-?\d+\s*\}")


def card_meta(game_root, root):
    ids_src = read(os.path.join(root, "sts2-types/src/generated_ids.rs"))
    names = enum_variants(ids_src, "CardId")
    table = ids_src[ids_src.index("pub static CARD_META_TABLE") :]
    table = table[: table.index("];")]
    rows = re.findall(r"CardMeta \{(.*?)\},?\n", table)
    assert len(rows) == len(names), (len(rows), len(names))
    tmap = {"SelfTarget": "Self"}
    diffs, checked = [], 0
    for nm, row in zip(names, rows):
        src = load_class(game_root, "MegaCrit.Sts2.Core.Models.Cards", nm)
        if src is None:
            diffs.append((nm, "class", "missing in game", ""))
            continue
        ctor = re.search(r":\s*base\((-?\d+)\s*,\s*CardType\.(\w+)\s*,\s*CardRarity\.(\w+)\s*,\s*TargetType\.(\w+)", src)
        rust = {
            "type": re.search(r"CardType::(\w+)", row).group(1),
            "rarity": re.search(r"CardRarity::(\w+)", row).group(1),
            "target": tmap.get(re.search(r"TargetType::(\w+)", row).group(1), re.search(r"TargetType::(\w+)", row).group(1)),
            "cost": int(re.search(r"canonical_energy_cost: (-?\d+)", row).group(1)),
            "star": int(re.search(r"canonical_star_cost: (-?\d+)", row).group(1)),
            "max_upg": int(re.search(r"max_upgrade_level: (\d+)", row).group(1)),
            "keywords": set(re.findall(r"CardKeywords::([A-Z_]+)", row)) - {"empty"},
        }
        if not ctor:
            diffs.append((nm, "ctor", "unparsed", ""))
            continue
        costs_x = re.search(r"HasEnergyCostX\s*=>\s*true", src) is not None
        cost = int(ctor.group(1))
        mu = re.search(r"override int MaxUpgradeLevel\s*=>\s*(\d+)", src)
        st = re.search(r"override int CanonicalStarCost\s*=>\s*(-?\d+)", src)
        kw = re.search(r"CanonicalKeywords\s*=>(.*?);\n", src, re.S)
        game = {
            "type": ctor.group(2),
            "rarity": ctor.group(3),
            "target": ctor.group(4),
            # CardEnergyCost: Canonical = CostsX ? 0 : canonicalCost
            "cost": 0 if costs_x else cost,
            "star": int(st.group(1)) if st else -1,
            "max_upg": int(mu.group(1)) if mu else 1,
            "keywords": {snake(k).upper() for k in re.findall(r"CardKeyword\.(\w+)", kw.group(1))} if kw else set(),
        }
        if kw and re.search(r"\?|if\s*\(|IsUpgraded", kw.group(1)):
            game["keywords_note"] = "conditional"
        checked += 1
        for k in ("type", "rarity", "target", "cost", "star", "max_upg", "keywords"):
            if rust[k] != game[k]:
                note = game.get("keywords_note", "") if k == "keywords" else ""
                if k == "cost" and costs_x:
                    note = "HasEnergyCostX"
                diffs.append((nm, k, rust[k], game[k], note))
    return {"checked": checked, "fields": 7, "diffs": diffs}


def cards(game_root, root):
    ids_src = read(os.path.join(root, "sts2-types/src/generated_ids.rs"))
    names = enum_variants(ids_src, "CardId")

    def no_pairs(rel, ln, line):
        return UPG_PAIR_RE.sub(" ", line)

    rust, unattr = collect_rust_numbers(root, "cards", "CardId", names, no_pairs)
    game = game_class_numbers(game_root, "MegaCrit.Sts2.Core.Models.Cards", names, card_upgrade_extra)
    res = literal_check("cards", rust, game)
    res["unattributed_values"] = unattr
    rust_all, _ = collect_rust_numbers(root, "cards", "CardId", names, raw=True)
    decl = {}
    for nm in names:
        src = load_class(game_root, "MegaCrit.Sts2.Core.Models.Cards", nm)
        if src is not None:
            d = game_declared(src)
            decl[nm] = d
    res["reverse"] = reverse_check("cards", decl, rust_all)
    res["meta"] = card_meta(game_root, root)
    return res


# ----------------------------------------------------------------------- monsters

GAME_ASC = re.compile(
    r"GetValueIfAscension\(\s*AscensionLevel\.(\w+)\s*,\s*(-?\d+(?:\.\d+)?)[mf]?\s*,\s*(-?\d+(?:\.\d+)?)[mf]?\s*\)"
)
GAME_ASC_ANY = re.compile(r"GetValueIfAscension\(")
RUST_ASC_CALL = re.compile(
    r"(?:\bstate\.)?\b(?:dec_asc|asc|asc_val|ascension_value)\(\s*(?:state\s*,\s*)?AscensionLevel::(\w+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*\)"
)


def rust_closures(src):
    """closure / bool names bound to an ascension level in this file."""
    bools = dict(re.findall(r"let\s+(\w+)\s*=\s*asc_active\(\s*state\s*,\s*AscensionLevel::(\w+)\s*\)", src))
    clos = {}
    for m in re.finditer(r"let\s+(\w+)\s*=\s*\|[^|]*\|\s*(.*)", src):
        name, body = m.group(1), m.group(2)
        lv = re.search(r"AscensionLevel::(\w+)", body)
        if lv:
            clos[name] = lv.group(1)
            continue
        bm = re.match(r"if\s+(\w+)\s*\{", body)
        if bm and bm.group(1) in bools:
            clos[name] = bools[bm.group(1)]
    return bools, clos


def rust_triples_on_line(line, bools, clos):
    trip = []
    for m in RUST_ASC_CALL.finditer(line):
        trip.append((m.group(1), m.group(2), m.group(3)))
    for name, lv in clos.items():
        for m in re.finditer(r"(?<![\w.])" + name + r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)", line):
            trip.append((lv, m.group(1), m.group(2)))
    for name, lv in bools.items():
        for m in re.finditer(r"if\s+" + name + r"\s*\{\s*(-?\d+)\s*\}\s*else\s*\{\s*(-?\d+)\s*\}", line):
            trip.append((lv, m.group(1), m.group(2)))
    return trip


def strip_triples(line, bools, clos):
    line = RUST_ASC_CALL.sub(" ", line)
    for name in clos:
        line = re.sub(r"(?<![\w.])" + name + r"\(\s*-?\d+\s*,\s*-?\d+\s*\)", " ", line)
    for name in bools:
        line = re.sub(r"if\s+" + name + r"\s*\{\s*-?\d+\s*\}\s*else\s*\{\s*-?\d+\s*\}", " ", line)
    return line


def eval_int(expr, env):
    expr = expr.strip()
    expr = re.sub(r"\bif\s+[^{]+?\{\s*(-?\d+)\s*\}\s*else\s*\{\s*(-?\d+)\s*\}", r"\2", expr)  # non-dread
    for k, v in env.items():
        expr = re.sub(r"\b" + k + r"\b", str(v), expr)
    if not re.fullmatch(r"[\d\s+\-*()]+", expr):
        return None
    try:
        return int(eval(expr, {"__builtins__": {}}))
    except Exception:
        return None


def rust_hp(root, names):
    """{monster: {'normal': (min,max), 'asc': (min,max)}} from monster_initial_hp_range."""
    out, unparsed = {}, []
    for path in rust_files(root, "monsters", shared=False):
        src = strip_code(read(path), "rs")
        k = src.find("fn monster_initial_hp_range")
        if k < 0:
            continue
        body, _ = block_after(src, k)
        bools, clos = rust_closures(body)
        lines = body.split("\n")
        attr = attribute(lines, "MonsterId", names)
        arms = collections.OrderedDict()
        for line, ents in zip(lines, attr):
            if ents:
                arms.setdefault(tuple(ents), []).append(line)
        for ents, ls in arms.items():
            text = "\n".join(ls)
            text = text.split("=>", 1)[1] if "=>" in text else text
            res = {}
            for mode in ("normal", "asc"):
                t = text
                t = RUST_ASC_CALL.sub(lambda m: m.group(2) if mode == "asc" else m.group(3), t)
                for name in clos:
                    t = re.sub(
                        r"(?<![\w.])" + name + r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)",
                        lambda m: m.group(1) if mode == "asc" else m.group(2),
                        t,
                    )
                env = {}
                for lm in re.finditer(r"let\s+(\w+)\s*=\s*([^;]+);", t):
                    v = eval_int(lm.group(2), env)
                    if v is not None:
                        env[lm.group(1)] = v
                if t.count("Ok((") and "))" not in t:
                    t += "))"  # the arm's closing `))` sits at the arm indent
                om = re.search(r"Ok\(\(\s*(.+?)\s*,\s*(.+?)\s*,?\s*\)\)", t, re.S)
                if not om:
                    res = None
                    break
                a, b = eval_int(om.group(1), env), eval_int(om.group(2), env)
                if a is None or b is None:
                    res = None
                    break
                res[mode] = (a, b)
            for e in ents:
                if res is None:
                    unparsed.append(e)
                else:
                    out[e] = res
    # pattern fragments of multi-line arms show up as extra "arms"; keep real misses only
    unparsed = sorted({e for e in unparsed if e not in out})
    return out, unparsed


def game_hp(src):
    def val(prop, mode, seen=()):
        m = re.search(r"override int " + prop + r"\s*=>\s*([^;]+);", src) or re.search(
            r"int " + prop + r"\s*=>\s*([^;]+);", src
        )
        if not m:
            return None
        e = m.group(1)
        e = GAME_ASC.sub(lambda g: g.group(2) if mode == "asc" else g.group(3), e)
        e = re.sub(r"AscensionHelper\.IsDread\(\)\s*\?\s*\d+\s*:\s*(\d+)", r"\1", e)
        e = e.replace("AscensionHelper.", "")
        for ref in set(re.findall(r"\b([A-Z]\w+)\b", e)):
            if ref in seen:
                return None
            v = val(ref, mode, seen + (ref,))
            if v is None:
                return None
            e = re.sub(r"\b" + ref + r"\b", str(v), e)
        return eval_int(e, {})

    res = {}
    for mode in ("normal", "asc"):
        a, b = val("MinInitialHp", mode), val("MaxInitialHp", mode)
        if a is None or b is None:
            return None
        res[mode] = (a, b)
    return res


def monsters(game_root, root):
    ids_src = read(os.path.join(root, "sts2-types/src/generated_ids.rs"))
    names = enum_variants(ids_src, "MonsterId")
    gdir = os.path.join(game_root, "MegaCrit.Sts2.Core.Models.Monsters")
    game_trip, game_unparsed, game_srcs = {}, {}, {}
    for nm in names:
        src = load_class(game_root, "MegaCrit.Sts2.Core.Models.Monsters", nm)
        if src is None:
            continue
        game_srcs[nm] = src
        game_trip[nm] = collections.Counter((m.group(1), norm(m.group(2)), norm(m.group(3))) for m in GAME_ASC.finditer(src))
        game_unparsed[nm] = len(GAME_ASC_ANY.findall(src)) - sum(game_trip[nm].values())

    # rust triples, attributed
    rust_trip = collections.defaultdict(list)
    trip_spans = set()
    rust_vals = collections.defaultdict(list)
    unattr_trip = []
    for path in rust_files(root, "monsters", shared=False):
        rel = os.path.relpath(path, root)
        src = strip_code(read(path), "rs")
        bools, clos = rust_closures(src)
        lines = src.split("\n")
        attr = attribute(lines, "MonsterId", names)
        # join multi-line calls: look ahead up to 3 lines for an unfinished asc call
        for ln, (line, ents) in enumerate(zip(lines, attr), 1):
            joined = line
            if re.search(r"\b(?:dec_asc|asc|asc_val|ascension_value)\(\s*$", line) or re.search(
                r"\b(?:dec_asc|asc|asc_val|ascension_value)\([^)]*$", line
            ):
                joined = " ".join(l.strip() for l in lines[ln - 1 : ln + 3])
            trips = rust_triples_on_line(joined, bools, clos)
            if trips and not ents:
                unattr_trip.extend((t, f"{rel}:{ln}") for t in trips)
            for e in ents:
                for t in trips:
                    rust_trip[e].append(((t[0], norm(t[1]), norm(t[2])), f"{rel}:{ln}"))
            rest = strip_triples(line, bools, clos)
            if joined is not line:
                rest = re.sub(r"\b(?:dec_asc|asc|asc_val|ascension_value)\(.*$", " ", rest)
            for e in ents:
                for v in rust_numbers(rest):
                    rust_vals[e].append((v, f"{rel}:{ln}"))

    trip_flags, trip_total, trip_ok = [], 0, 0
    for e, lst in sorted(rust_trip.items()):
        if e not in game_trip:
            continue
        seen = set()
        for t, where in lst:
            key = (e, t)
            if key in seen:
                continue
            seen.add(key)
            trip_total += 1
            if t in game_trip[e]:
                trip_ok += 1
                continue
            hint = []
            for g in game_trip[e]:
                if (g[1], g[2]) == (t[1], t[2]):
                    hint.append(f"same values under {g[0]}")
                elif (g[1], g[2]) == (t[2], t[1]):
                    hint.append(f"swapped vs game {g}")
                elif g[0] == t[0] and (g[1] == t[1] or g[2] == t[2]):
                    hint.append(f"partial match game {g}")
            trip_flags.append({"entity": e, "rust": t, "where": where, "hint": hint})

    # game triples never seen on the rust side
    game_only = []
    for e, cnt in sorted(game_trip.items()):
        rust_set = {t for t, _ in rust_trip.get(e, [])}
        for g in cnt:
            if g not in rust_set and g[0] != "ToughEnemies":
                game_only.append({"entity": e, "game": g})

    hp_rust, hp_unparsed_r = rust_hp(root, names)
    hp_diffs, hp_checked, hp_unparsed_g = [], 0, []
    for e, r in sorted(hp_rust.items()):
        if e not in game_srcs:
            continue
        g = game_hp(game_srcs[e])
        if g is None:
            hp_unparsed_g.append(e)
            continue
        hp_checked += 1
        if g != r:
            hp_diffs.append({"entity": e, "rust": r, "game": g})

    game_nums = {nm: cs_numbers(s) for nm, s in game_srcs.items()}
    lit = literal_check("monsters", rust_vals, game_nums)
    rust_all = collections.defaultdict(list)
    for e, lst in rust_vals.items():
        rust_all[e].extend(lst)
    for e, lst in rust_trip.items():
        for t, w in lst:
            rust_all[e].extend([(t[1], w), (t[2], w)])
    decl = {nm: game_declared(src, with_props=True) for nm, src in game_srcs.items()}
    rev_res = reverse_check("monsters", decl, rust_all)
    # equal-valued game triples (asc == normal) are plain literals on the Rust side
    still = []
    for g in game_only:
        e, (lv, hi, lo) = g["entity"], g["game"]
        if hi == lo and hi in {v for v, _ in rust_all.get(e, [])}:
            continue
        still.append(g)
    game_only = still
    missing = sorted(set(names) - set(game_srcs))
    return {
        "rust_monsters": len(names),
        "game_classes_found": len(game_srcs),
        "missing_in_game": missing,
        "triples": {
            "checked": trip_total,
            "ok": trip_ok,
            "flags": trip_flags,
            "unattributed": [(t, w) for t, w in unattr_trip],
            "game_unparsed_calls": {k: v for k, v in game_unparsed.items() if v},
            "game_only_non_hp": game_only,
        },
        "hp": {
            "checked": hp_checked,
            "diffs": hp_diffs,
            "rust_unparsed": hp_unparsed_r,
            "game_unparsed": hp_unparsed_g,
        },
        "literals": lit,
        "reverse": rev_res,
    }


# ------------------------------------------------------------ potions/relics/powers


def simple(cat, game_root, root, enum, sub, ns):
    ids_src = read(os.path.join(root, "sts2-types/src/generated_ids.rs"))
    names = enum_variants(ids_src, enum)
    rust, unattr = collect_rust_numbers(root, sub, enum, names)
    game = game_class_numbers(game_root, ns, names)
    res = literal_check(cat, rust, game)
    decl = {}
    for nm in names:
        src = load_class(game_root, ns, nm)
        if src is not None:
            decl[nm] = game_declared(src)
    rust_raw, _ = collect_rust_numbers(root, sub, enum, names, raw=True)
    res["reverse"] = reverse_check(cat, decl, rust_raw)
    res["rust_entities"] = len(names)
    res["game_classes_found"] = len(game)
    res["rust_entities_with_numbers"] = len(rust)
    res["unattributed_values"] = unattr
    return res


# --------------------------------------------------------------------------- main


def load_reviewed(path):
    rev = {}
    if not path or not os.path.exists(path):
        return rev
    for line in read(path).splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        rev[(parts[0], parts[1], parts[2])] = (parts[3], parts[4] if len(parts) > 4 else "")
    return rev


def tally(flags, rev, cat, keyf):
    c = collections.Counter()
    for f in flags:
        v = rev.get((cat,) + keyf(f))
        f["verdict"] = v[0] if v else "unreviewed"
        f["note"] = v[1] if v else ""
        c[f["verdict"]] += 1
    return c


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game_root")
    ap.add_argument("project_root")
    ap.add_argument("--category", default="all")
    ap.add_argument("--out", default=None)
    ap.add_argument("--reviewed", default=None)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    root = a.project_root
    out = a.out or os.path.join(root, "target/numbers-audit")
    os.makedirs(out, exist_ok=True)
    rev = load_reviewed(a.reviewed or os.path.join(root, "tools/numbers_audit_reviewed.tsv"))
    cats = ["cards", "monsters", "potions", "relics", "powers"] if a.category == "all" else [a.category]
    lit_key = lambda f: (f["entity"], f["value"])
    for cat in cats:
        if cat == "cards":
            r = cards(a.game_root, root)
            c = tally(r["flags"], rev, "cards", lit_key)
            tally_meta = collections.Counter()
            for d in r["meta"]["diffs"]:
                v = rev.get(("cards-meta", d[0], d[1]))
                tally_meta[v[0] if v else "unreviewed"] += 1
            print(f"[cards] meta: {r['meta']['checked']} cards x {r['meta']['fields']} fields, diffs {len(r['meta']['diffs'])} {dict(tally_meta)}")
            for d in r["meta"]["diffs"]:
                print("   META", d)
            print(f"[cards] literals: {r['entities']} cards, {r['values']} distinct (card,value), flagged {len(r['flags'])} {dict(c)}; unattributed rust values {r['unattributed_values']}")
        elif cat == "monsters":
            r = monsters(a.game_root, root)
            t = r["triples"]
            tc = tally(t["flags"], rev, "monsters-asc", lambda f: (f["entity"], "/".join(f["rust"])))
            hc = tally(r["hp"]["diffs"], rev, "monsters-hp", lambda f: (f["entity"], "hp"))
            lc = tally(r["literals"]["flags"], rev, "monsters", lit_key)
            print(f"[monsters] rust ids {r['rust_monsters']}, game classes {r['game_classes_found']}, missing {r['missing_in_game']}")
            print(f"[monsters] asc triples: {t['checked']} checked, {t['ok']} match, flagged {len(t['flags'])} {dict(tc)}; unattributed {len(t['unattributed'])}; game-only (non-HP) {len(t['game_only_non_hp'])}; game unparsed calls {sum(t['game_unparsed_calls'].values())}")
            for f in t["flags"]:
                print("   ASC", f["entity"], f["rust"], f["where"], f["hint"], f["verdict"])
            for f in t["game_only_non_hp"]:
                print("   GAME-ONLY", f["entity"], f["game"])
            for f in t["unattributed"]:
                print("   UNATTR", f)
            print(f"[monsters] hp: {r['hp']['checked']} checked, diffs {len(r['hp']['diffs'])} {dict(hc)}; rust unparsed {r['hp']['rust_unparsed']}; game unparsed {r['hp']['game_unparsed']}")
            for f in r["hp"]["diffs"]:
                print("   HP", f)
            print(f"[monsters] literals: {r['literals']['entities']} monsters, {r['literals']['values']} values, flagged {len(r['literals']['flags'])} {dict(lc)}")
        else:
            enum, sub, ns = {
                "potions": ("PotionId", "potions", "MegaCrit.Sts2.Core.Models.Potions"),
                "relics": ("RelicId", "relics", "MegaCrit.Sts2.Core.Models.Relics"),
                "powers": ("PowerId", "powers", "MegaCrit.Sts2.Core.Models.Powers"),
            }[cat]
            r = simple(cat, a.game_root, root, enum, sub, ns)
            c = tally(r["flags"], rev, cat, lit_key)
            print(f"[{cat}] rust ids {r['rust_entities']}, game classes {r['game_classes_found']}, with numbers {r['rust_entities_with_numbers']}; literals: {r['entities']} entities, {r['values']} values, flagged {len(r['flags'])} {dict(c)}; unattributed rust values {r['unattributed_values']}")
        rv = r["reverse"]
        rc = tally(rv["flags"], rev, cat + "-rev", lambda f: (f["entity"], f["value"]))
        nr = collections.Counter(
            (rev.get((cat + "-norust", e, "-")) or ("unreviewed",))[0] for e in rv["no_rust_numbers"]
        )
        print(f"[{cat}] reverse: {rv['checked']} game-declared values, percent-form match {rv['percent_equivalent']}, not seen in Rust {len(rv['flags'])} {dict(rc)}; entities with declared values but no Rust numbers {len(rv['no_rust_numbers'])} {dict(nr)}")
        lit = r.get("literals", r)
        if "percent_equivalent" in lit:
            print(f"[{cat}] literals matched in percent form (auto): {lit['percent_equivalent']}")
        if a.verbose:
            for f in rv["flags"]:
                print(f"   REV {f['entity']:32s} {f['label']:24s} {f['value']:>8s} {f['verdict']}")
            print("   NO-RUST-NUMBERS", " ".join(rv["no_rust_numbers"]))
            flags = r.get("flags") or r.get("literals", {}).get("flags", [])
            for f in flags:
                print(f"   LIT {f['entity']:32s} {f['value']:>8s} {f['verdict']:12s} {','.join(f['where'][:3])}")
        with open(os.path.join(out, cat + ".json"), "w", encoding="utf-8") as fh:
            json.dump(r, fh, ensure_ascii=False, indent=1, default=lambda o: sorted(o) if isinstance(o, set) else str(o))


if __name__ == "__main__":
    main()
