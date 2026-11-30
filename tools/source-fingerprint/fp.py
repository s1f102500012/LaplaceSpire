#!/usr/bin/env python3
"""原版源码指纹：给内核手写移植的每个实体记下它在游戏原版源码里对应逻辑的指纹，游戏更新后比对。

命令（都在仓库根执行，详见同目录 README.md）：
  fp.py snapshot <反编译根目录> <输出快照.json> [--game-version V | --release-info release_info.json]
  fp.py diff <旧快照.json> <新快照.json> [--md 报告.md] [--json 报告.json] [--kernel <仓库根>]
  fp.py coverage <快照.json> [<仓库根>]

快照只含实体名、成员签名、引擎层类名/成员签名与哈希值，不含源码文本；字符串字面量在提取器里就只剩哈希。
"""

import argparse
import collections
import hashlib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(REPO, "tools", "transpile-pilot", "py"))
import lift  # noqa: E402  转译小样的表现调用忽略表

FORMAT = "sts2-source-fingerprint/1"
# 规范化规则的版本：改了提取器或下面的规范化逻辑、导致同一份源码哈希变化时，必须加一。
# diff 发现两份快照的版本不同会警告（那时几乎所有哈希都会变，报告没有意义）。
NORM_VERSION = 1

NS = "MegaCrit.Sts2.Core."
CATEGORIES = {
    "card": "Models.Cards",
    "power": "Models.Powers",
    "relic": "Models.Relics",
    "potion": "Models.Potions",
    "monster": "Models.Monsters",
    "orb": "Models.Orbs",
    "enchantment": "Models.Enchantments",
    "affliction": "Models.Afflictions",
    "dominion": "Models.Dread.Dominions",
    "encounter": "Models.Encounters",
}
# 引擎层：实体共用的、影响战斗行为的代码（命令、钩子分发、战斗流程、牌堆、生物、数值变量、怪物招式状态机、
# 框架基类 CardModel/PowerModel…、角色与牌池/药水池/遗物池）。按「类 → 成员」单独出指纹。
ENGINE = [
    "Models", "Models.Characters", "Models.CardPools", "Models.PotionPools", "Models.RelicPools",
    "Models.Modifiers", "Models.Dread", "Models.Blitz",
    "Commands", "Commands.Builders", "Hooks", "Combat", "Combat.History", "Combat.History.Entries",
    "CardSelection", "GameActions", "GameActions.Multiplayer",
    "Entities.Cards", "Entities.Creatures", "Entities.Players", "Entities.Powers", "Entities.Orbs",
    "Entities.Potions", "Entities.Relics", "Entities.Intents", "Entities.Enchantments", "Entities.Ascension",
    "Entities.Rngs", "MonsterMoves", "MonsterMoves.Intents", "MonsterMoves.MonsterMoveStateMachine",
    "ValueProps", "Localization.DynamicVars", "Helpers", "Helpers.Models", "Random", "Context", "Extensions",
    "Factories",
]
KERNEL_ENUMS = {
    "CardId": "card", "PowerId": "power", "RelicId": "relic", "PotionId": "potion", "MonsterId": "monster",
    "OrbId": "orb", "EnchantmentId": "enchantment", "AfflictionId": "affliction", "DominionId": "dominion",
}

# ---------------------------------------------------------------- 表现调用（语句级）
# 沿用转译小样 lift.py 的忽略表，两处例外：
#   Mathf —— Godot 的数学函数，实体里用来做 Clamp/Min/Max/FloorToInt 这类逻辑计算，必须进指纹；
#   SaveManager —— 读存档进度/偏好（如快速模式、怪物击杀数），不是纯表现，保守起见进指纹。
PRES_STATIC = set(lift.PRESENTATION_STATIC) - {"Mathf", "SaveManager"}
PRES_KEYS = set(lift.PRESENTATION_KEYS)
PRES_METHODS = set(lift.PRESENTATION_METHODS)
ATTACK_PRES = set(lift.ATTACK_PRESENTATION)
GODOT = re.compile(r"^N[A-Z][a-z]")

# ---------------------------------------------------------------- 表现成员（成员级，整个成员不进行为指纹）
# 依据：这些成员只给界面用——提示框、标题/描述的本地化键、音效/特效/动画/立绘/图标、图鉴显示；
# 本地化文本本身不在 DLL 里，DLL 里只有本地化键（字符串，已哈希）。
PRES_MEMBER_NAMES = {
    "ExtraHoverTips", "HoverTips", "HoverTip", "Title", "TitleLocString", "Description", "SmartDescriptionLocKey",
    "DescriptionLocKey", "SelectionScreenPrompt", "ShouldShowMoveInBestiary", "FlavorText",
}
PRES_MEMBER_RE = re.compile(
    r"(HoverTip|LocKey|LocString|Sfx|Vfx|Anim(?!os)|Visual|Portrait|Icon|Bestiary|Spine|Shake|Sound|Audio|Music|"
    r"Flavor|Banner|Tween|Particle|Scene|Sprite|Glow|Asset|Paths?$|Bgm|Background|DisplayAmount|ShowCounter|ShowAmount)")
# 名字像表现、实际带逻辑的成员（按名字规则会被误删），显式保留。
# Osty.CheckMissingWithAnim：先抖动立绘，再返回 owner.IsOstyMissing，牌的出牌逻辑依赖这个返回值。
KEEP_MEMBERS = {"CheckMissingWithAnim"}
PRES_TYPE_RE = re.compile(r"(LocString|IHoverTip|DamageSfxType|(^|[<,(.])N[A-Z][a-z]\w*|Vector2|Color\b|Texture|PackedScene)")


def pres_rules_digest():
    blob = json.dumps([sorted(PRES_STATIC), sorted(PRES_KEYS), sorted(PRES_METHODS), sorted(ATTACK_PRES),
                       GODOT.pattern, sorted(PRES_MEMBER_NAMES), PRES_MEMBER_RE.pattern, PRES_TYPE_RE.pattern,
                       sorted(KEEP_MEMBERS)],
                      ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def h(obj):
    s = obj if isinstance(obj, str) else json.dumps(obj, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 树工具

def is_node(x):
    return isinstance(x, list) and x and isinstance(x[0], str)


def tokens(n):
    if isinstance(n, str):
        yield n
    elif isinstance(n, list):
        for c in n[1:]:
            yield from tokens(c)


def nodes(n):
    if is_node(n):
        yield n
        for c in n[1:]:
            yield from nodes(c)


def simple_name(n):
    """IdentifierName/GenericName 节点 → 名字（去掉 i:/n: 前缀）。"""
    if is_node(n) and n[0] in ("IdentifierName", "GenericName") and len(n) > 1 and isinstance(n[1], str):
        return n[1][2:]
    return None


CHAIN = ("SimpleMemberAccessExpression", "InvocationExpression", "ConditionalAccessExpression",
         "ElementAccessExpression", "SuppressNullableWarningExpression", "PointerMemberAccessExpression")


def chain_ids(e):
    """左脊上的全部名字，最后一个是根。"""
    out = []
    while is_node(e):
        if e[0] == "SimpleMemberAccessExpression":
            nm = simple_name(e[2]) if len(e) > 2 else None
            if nm:
                out.append(nm)
            e = e[1]
        elif e[0] in CHAIN:
            e = e[1]
        else:
            nm = simple_name(e)
            if nm:
                out.append(nm)
            break
    return out


def call_parts(inv):
    """InvocationExpression → (根, 方法名, 左脊名字)。"""
    callee = inv[1]
    if is_node(callee) and callee[0] == "SimpleMemberAccessExpression":
        meth = simple_name(callee[2])
        ids = chain_ids(callee[1])
        return (ids[-1] if ids else None), meth, ids
    if is_node(callee) and callee[0] == "MemberBindingExpression":
        return None, simple_name(callee[1]), []
    return None, simple_name(callee), []


def is_pres_call(inv, dropped):
    root, meth, ids = call_parts(inv)
    if meth is None:
        return False
    if root is not None and (root in PRES_STATIC or GODOT.match(root) or root in dropped or f"{root}.{meth}" in PRES_KEYS):
        return True
    if meth in PRES_METHODS:
        return True
    return any(GODOT.match(x) for x in ids)


def strip_await(e):
    while is_node(e) and e[0] == "AwaitExpression":
        e = e[-1]
    return e


def refs_any(n, names):
    if not names:
        return False
    return any(t[:2] == "i:" and t[2:] in names for t in tokens(n))


LAMBDAS = ("SimpleLambdaExpression", "ParenthesizedLambdaExpression", "AnonymousMethodExpression")


def has_logic_lambda(e, dropped):
    """语句里带 lambda/匿名方法、且其中有非表现调用（例如挂在特效信号上的伤害回调）→ 不能整句删。"""
    for lam in nodes(e):
        if lam[0] in LAMBDAS:
            for x in nodes(lam):
                if x[0] == "InvocationExpression" and not is_pres_call(x, dropped):
                    return True
    return False


def is_pres_value(e, dropped):
    """局部变量的初值本身是表现对象：最外层调用是表现调用、new 出 Godot 节点、或取自表现对象的成员链。"""
    e = strip_await(e)
    while is_node(e) and e[0] in ("CastExpression", "AsExpression", "SuppressNullableWarningExpression"):
        e = e[-1]
    if not is_node(e):
        return False
    if e[0] == "InvocationExpression":
        return is_pres_call(e, dropped)
    if e[0] == "ObjectCreationExpression":
        t = next((simple_name(c) for c in e[1:] if is_node(c) and simple_name(c)), None)
        return bool(t and GODOT.match(t))
    ids = chain_ids(e[1] if e[0] == "ConditionalAccessExpression" else e)
    return bool(ids) and (ids[-1] in dropped or ids[-1] in PRES_STATIC or any(GODOT.match(x) for x in ids))


def drop_expr_stmt(e, dropped):
    e = strip_await(e)
    if not is_node(e):
        return False
    if has_logic_lambda(e, dropped):
        return False
    if e[0] == "InvocationExpression":
        return is_pres_call(e, dropped)
    if e[0] == "ConditionalAccessExpression":
        ids = chain_ids(e[1])
        if ids and (ids[-1] in PRES_STATIC or ids[-1] in dropped or any(GODOT.match(x) for x in ids)):
            return True
        w = e[2]
        if is_node(w) and w[0] == "InvocationExpression":
            _, meth, _ = call_parts(w)
            if meth in PRES_METHODS:
                return True
        return False
    if e[0].endswith("AssignmentExpression"):
        ids = chain_ids(e[1])
        return bool(ids) and (ids[-1] in dropped or any(GODOT.match(x) for x in ids))
    return refs_any(e, dropped)


def empty_block(b):
    return is_node(b) and b[0] == "Block" and len(b) == 1


class Filter:
    """剔除表现语句；同时把攻击构造器上的表现链节（WithHitFx 等）摘掉。"""

    def __init__(self):
        self.removed = 0

    def expr(self, n, dropped):
        if not is_node(n):
            return n
        if n[0] == "InvocationExpression" and is_node(n[1]) and n[1][0] == "SimpleMemberAccessExpression" \
                and simple_name(n[1][2]) in ATTACK_PRES:
            self.removed += 1
            return self.expr(n[1][1], dropped)
        if n[0] in ("Block", "SwitchSection"):
            return self.stmts(n, set(dropped))
        return [n[0]] + [self.expr(c, dropped) for c in n[1:]]

    def stmts(self, n, dropped):
        out = [n[0]]
        for c in n[1:]:
            if is_node(c) and (c[0].endswith("Statement")):
                r = self.stmt(c, dropped)
                if r is None:
                    self.removed += 1
                    continue
                out.append(r)
            else:
                out.append(self.expr(c, dropped))
        return out

    def stmt(self, s, dropped):
        k = s[0]
        if k == "ExpressionStatement":
            if drop_expr_stmt(s[1], dropped):
                return None
            return self.expr(s, dropped)
        if k == "LocalDeclarationStatement":
            r = self.expr(s, dropped)  # 先摘掉攻击构造器上的表现链节
            vd = next((c for c in r[1:] if is_node(c) and c[0] == "VariableDeclaration"), None)
            if vd is not None:
                decls = [c for c in vd[1:] if is_node(c) and c[0] == "VariableDeclarator"]
                inits = [c[-1][-1] for c in decls if is_node(c[-1]) and c[-1][0] == "EqualsValueClause"]
                if ("x:godot" in vd or (inits and all(is_pres_value(x, dropped) for x in inits))) \
                        and not has_logic_lambda(vd, dropped):
                    dropped.update(c[1][2:] for c in decls)
                    return None
            return r
        if k in ("ForEachStatement", "ForEachVariableStatement"):
            inner = set(dropped)
            coll = next((c for c in s[1:] if is_node(c) and c[0] != "Block"), None)
            if "x:godot" in s or (coll is not None and is_pres_value(coll, dropped)):
                # 循环变量是表现对象：变量记为表现局部，循环体照常过滤，体空了才删整个循环
                v = next(t for t in s[1:] if isinstance(t, str) and t.startswith("d:"))
                inner.add(v[2:])
            r = [k] + [self.stmts(c, inner) if is_node(c) and c[0] == "Block" else self.expr(c, dropped) for c in s[1:]]
            if empty_block(r[-1]):
                return None
            return r
        if k == "IfStatement":
            r = self.expr(s, dropped)
            then = next(c for c in r[1:] if is_node(c) and c[0] == "Block")
            els = next((c for c in r[1:] if is_node(c) and c[0] == "ElseClause"), None)
            else_empty = els is None or empty_block(els[-1])
            if empty_block(then) and else_empty:
                return None
            if els is not None and else_empty:
                r = [c for c in r if c is not els]
            return r
        if k in ("WhileStatement", "ForStatement", "DoStatement", "UsingStatement", "LockStatement", "FixedStatement",
                 "CheckedStatement", "UncheckedStatement"):
            r = self.expr(s, dropped)
            blocks = [c for c in r[1:] if is_node(c) and c[0] == "Block"]
            if blocks and all(empty_block(b) for b in blocks):
                return None
            return r
        if k == "Block":
            r = self.stmts(s, set(dropped))
            return None if empty_block(r) else r
        return self.expr(s, dropped)


def rename_locals(tree):
    """局部变量/参数/lambda 参数/模式变量按首次声明顺序改名为 v0、v1…（反编译器给的局部名不稳定）。"""
    order = {}
    for t in tokens(tree):
        if t[:2] == "d:" and t[2:] not in order:
            order[t[2:]] = f"v{len(order)}"

    def sub(n):
        if isinstance(n, str):
            if n[:2] in ("d:", "i:") and n[2:] in order:
                return "v:" + order[n[2:]]
            return n
        return [n[0]] + [sub(c) for c in n[1:]]

    return sub(tree)


# ---------------------------------------------------------------- 成员分类

SIMPLE_KINDS = {
    "SimpleMemberAccessExpression", "IdentifierName", "GenericName", "TypeArgumentList", "PredefinedType",
    "NumericLiteralExpression", "TrueLiteralExpression", "FalseLiteralExpression", "NullLiteralExpression",
    "StringLiteralExpression", "Coll", "UnaryMinusExpression", "BitwiseOrExpression", "CastExpression",
    "Argument", "ArgumentList", "QualifiedName", "DefaultLiteralExpression", "NullableType",
}


def is_simple_value(e):
    """元数据式的属性值：字面量、枚举值、集合，或 AscensionHelper.GetValueIfAscension(...) 这类按进阶取值。"""
    for x in nodes(e):
        if x[0] == "InvocationExpression":
            root, meth, _ = call_parts(x)
            if root != "AscensionHelper":
                return False
        elif x[0] not in SIMPLE_KINDS:
            return False
    return True


def prop_return_expr(tree):
    """只有一个 get、且 get 只有一条 return 的属性 → return 的表达式；否则 None。"""
    acc = next((c for c in tree[1:] if is_node(c) and c[0] == "AccessorList"), None)
    if acc is None:
        return None
    accs = [c for c in acc[1:] if is_node(c)]
    if len(accs) != 1 or accs[0][0] != "GetAccessorDeclaration":
        return None
    blk = next((c for c in accs[0][1:] if is_node(c) and c[0] == "Block"), None)
    if blk is None or len(blk) != 2 or blk[1][0] != "ReturnStatement":
        return None
    return blk[1][-1]


def is_pres_member(m):
    name = m["name"].split("/")[-1]
    if name in KEEP_MEMBERS:
        return False
    if name in PRES_MEMBER_NAMES or PRES_MEMBER_RE.search(name):
        return True
    if m.get("type") and PRES_TYPE_RE.search(m["type"]):
        return True
    if m["mk"] in ("method", "ctor") and PRES_TYPE_RE.search(m["sig"][m["sig"].find("("):]):
        return True
    return False


def classify(m, tree):
    mk, mods = m["mk"], m["mods"]
    name = m["name"].split("/")[-1]
    if mk == "ctor":
        return "meta"
    if mk == "nested":
        return "nested"
    if mk in ("field", "event"):
        return "field"
    if name == "CanonicalVars":
        return "vars"
    if name == "OnUpgrade" or (mk == "prop" and name.startswith("Upgrade")):
        return "upgrade"
    override = "override" in mods
    if mk == "method":
        return "hook" if override else "helper"
    if mk == "prop":
        if override:
            e = prop_return_expr(tree)
            return "meta" if e is not None and is_simple_value(e) else "logic"
        e = prop_return_expr(tree)
        return "vars" if e is not None and is_simple_value(e) else "helper"
    return "helper"


# ---------------------------------------------------------------- 提取

def extractor_dll():
    return os.path.join(REPO, "target", "source-fingerprint", "extractor", "bin", "Debug", "net9.0", "FpExtract.dll")


def ensure_extractor():
    dll = extractor_dll()
    src = os.path.join(HERE, "extractor", "Program.cs")
    if not os.path.exists(dll) or os.path.getmtime(dll) < os.path.getmtime(src):
        subprocess.run(["dotnet", "build", os.path.join(HERE, "extractor", "FpExtract.csproj"), "-nologo", "-v", "q"],
                       check=True)
    return dll


def run_extractor(root, out, ns_dirs):
    dll = ensure_extractor()
    r = subprocess.run(["dotnet", dll, root, out] + ns_dirs, check=True, capture_output=True, text=True)
    sys.stderr.write(r.stderr)
    return r.stdout.strip()


def read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def process_member(m):
    f = Filter()
    tree = m["tree"]
    if tree is not None:
        tree = f.expr(tree, set())
        tree = rename_locals(tree)
    return tree, f.removed


def strip_generic(t):
    return re.sub(r"<.*>$", "", t).split(".")[-1]


def process_type(t, member_names_hint=None):
    """一个类型 → {blocks, refs, calls(未过滤), idents, ignored…}。"""
    blocks, refs, ignored, hooks = {}, {}, [], []
    removed = 0
    names = {m["name"].split("/")[-1] for m in t["members"]}
    calls, idents = set(), set()
    for m in t["members"]:
        tree, rm = process_member(m)
        if is_pres_member(m):
            ignored.append((m["sig"], h(tree)))
            continue
        removed += rm
        cat = classify(m, tree)
        key = f"{cat}:{m['sig']}"
        blocks[key] = h([m["mk"], m["mods"], m.get("type"), tree])
        if cat == "hook":
            hooks.append(m["sig"])
        r = sorted({tk[2:] for tk in tokens(tree) if tk[:2] == "i:" and tk[2:] in names and tk[2:] != m["name"]})
        if r:
            refs[key] = r
        for x in nodes(tree):
            if x[0] == "SimpleMemberAccessExpression":
                a, b = simple_name(x[1]), simple_name(x[2]) if len(x) > 2 else None
                if a and b and a[:1].isupper() and x[1][1][:2] == "i:":
                    calls.add(f"{a}.{b}")
                # 单例访问 X.Instance.Y 也记成 X.Y（如 CombatManager.Instance.IsEnding）
                l = x[1]
                if b and is_node(l) and l[0] == "SimpleMemberAccessExpression" and simple_name(l[2]) == "Instance":
                    a2 = simple_name(l[1])
                    if a2 and a2[:1].isupper() and l[1][1][:2] == "i:":
                        calls.add(f"{a2}.{b}")
        idents.update(tk[2:] for tk in tokens(tree) if tk[:2] == "i:" and tk[2:3].isupper())
    return {
        "blocks": blocks, "refs": refs, "hooks": sorted(hooks), "ignored": sorted(ignored),
        "calls": calls, "idents": idents, "removed": removed,
    }


PARTS = ("meta", "vars", "upgrade", "hook", "logic", "helper", "field", "nested")


def entity_record(cat, t, info):
    blocks = info["blocks"]
    parts = {}
    for p in PARTS:
        sel = {k: v for k, v in blocks.items() if k.startswith(p + ":")}
        if sel:
            parts[p] = h(sel)
    parts["hookset"] = h(info["hooks"])
    base = strip_generic(t["bases"][0]) if t.get("bases") else None
    own = h({"blocks": blocks, "bases": t.get("bases", []), "mods": t["mods"], "kind": t["kind"]})
    return {
        "category": cat, "name": t["name"], "file": t["file"], "kind": t["kind"], "mods": t["mods"],
        "base": base, "bases": t.get("bases", []),
        "own": own, "parts": parts, "blocks": blocks, "refs": info["refs"], "hooks": info["hooks"],
        "presentation": h(info["ignored"]), "presentation_members": [s for s, _ in info["ignored"]],
    }


def read_assembly_version(root):
    p = os.path.join(root, "Properties", "AssemblyInfo.cs")
    if not os.path.exists(p):
        return None
    m = re.search(r'AssemblyInformationalVersion\("([^"]*)"\)', open(p, encoding="utf-8").read())
    return m.group(1) if m else None


def read_lang_version(root):
    for fn in sorted(os.listdir(root)):
        if fn.endswith(".csproj"):
            m = re.search(r"<LangVersion>([^<]*)</LangVersion>", open(os.path.join(root, fn), encoding="utf-8").read())
            if m:
                return m.group(1)
    return None


def write_snapshot(snap, path):
    """键排序；entities/bases/engine 每项一行，便于 git diff 按实体看变化。"""
    dump = lambda o: json.dumps(o, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    lines = ["{"]
    keys = sorted(snap)
    for i, k in enumerate(keys):
        tail = "," if i < len(keys) - 1 else ""
        v = snap[k]
        if k in ("entities", "bases", "engine"):
            lines.append(f"{dump(k)}:{{")
            items = sorted(v.items())
            for j, (ek, ev) in enumerate(items):
                lines.append(f"{dump(ek)}:{dump(ev)}" + ("," if j < len(items) - 1 else ""))
            lines.append("}" + tail)
        else:
            lines.append(f"{dump(k)}:{dump(v)}{tail}")
    lines.append("}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def cmd_snapshot(a):
    root = os.path.abspath(a.decompiled)
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    ent_jsonl = os.path.join(work, "entities.jsonl")
    eng_jsonl = os.path.join(work, "engine.jsonl")
    print(run_extractor(root, ent_jsonl, [NS + v for v in CATEGORIES.values()]), file=sys.stderr)
    print(run_extractor(root, eng_jsonl, [NS + v for v in ENGINE]), file=sys.stderr)

    ns2cat = {NS + v: k for k, v in CATEGORIES.items()}
    parse_errors = 0
    raw = []
    for t in read_jsonl(ent_jsonl):
        parse_errors += t["parseErrors"] if t["members"] is not None else 0
        raw.append(t)
    # 实体命名空间里被别的实体继承的类 → 基类（非框架）；抽象类不算实体
    class_names = {t["name"] for t in raw if t["kind"] == "Class"}
    inherited = {strip_generic(t["bases"][0]) for t in raw if t.get("bases")} & class_names
    by_name = {}
    for t in raw:
        by_name.setdefault(t["name"], []).append(t)

    entities, bases = {}, {}
    ent_calls, ent_idents = {}, {}
    removed = 0
    for t in raw:
        cat = ns2cat[t["ns"]]
        info = process_type(t)
        removed += info["removed"]
        rec = entity_record(cat, t, info)
        key = f"{cat}/{t['name']}"
        if t["kind"] == "Class" and t["name"] in inherited:
            bases[key] = rec
        if t["kind"] == "Class" and "abstract" not in t["mods"]:
            entities[key] = rec
            ent_calls[key] = info["calls"]
            ent_idents[key] = info["idents"]
        elif t["kind"] != "Class" or "abstract" in t["mods"]:
            if key not in bases:
                bases[key] = rec  # 抽象类、接口等：作为依赖候选保留

    # 基类链（只沿实体命名空间里的类走；走到框架类为止）
    base_key = {}
    for k, r in list(bases.items()) + list(entities.items()):
        base_key[r["name"]] = k

    def chain(rec):
        out, seen = [], set()
        b = rec["base"]
        while b and b in base_key and b not in seen:
            seen.add(b)
            bk = base_key[b]
            br = bases.get(bk) or entities.get(bk)
            out.append(bk)
            b = br["base"]
        return out, b

    for k, r in list(entities.items()) + list(bases.items()):
        deps, fw = chain(r)
        r["deps"] = deps
        r["framework_base"] = fw
    for k, r in entities.items():
        r["total"] = h([r["own"]] + [(bases.get(d) or entities.get(d))["own"] for d in r["deps"]])

    # 引擎层
    engine = {}
    eng_parse = 0
    for t in read_jsonl(eng_jsonl):
        eng_parse += t["parseErrors"]
        if t["name"] in PRES_STATIC or GODOT.match(t["name"]):
            continue
        ns_short = t["ns"][len(NS):]
        info = process_type(t)
        removed += info["removed"]
        ck = f"{ns_short}.{t['name']}"
        if ck in engine:  # 同名类型在一个命名空间多次出现（不同文件）时加文件名区分
            ck = f"{ck}#{t['file']}"
        engine[ck] = {
            "header": h({"bases": t.get("bases", []), "mods": t["mods"], "kind": t["kind"]}),
            "members": info["blocks"],
            "total": h({"b": info["blocks"], "bases": t.get("bases", []), "mods": t["mods"], "kind": t["kind"]}),
        }
    eng_simple = collections.defaultdict(list)
    for ck in engine:
        eng_simple[ck.split(".")[-1].split("#")[0]].append(ck)
    # 实体 → 引用的引擎类与「类.成员」（只存名字，用于 diff 时估计影响面）
    for k, r in entities.items():
        r["engine_calls"] = sorted(c for c in ent_calls[k] if c.split(".")[0] in eng_simple)
        r["engine_types"] = sorted(i for i in ent_idents[k] if i in eng_simple)
        r["uses"] = sorted(f"{e['category']}/{i}" for i in ent_idents[k] if i in by_name and i != r["name"]
                           for e in [entities.get(f"{ns2cat[by_name[i][0]['ns']]}/{i}") or {}] if e)

    if a.release_info:
        ri = json.load(open(a.release_info, encoding="utf-8"))
        version, vsrc = ri.get("version"), "release_info.json"
    elif a.game_version:
        version, vsrc = a.game_version, "--game-version"
    else:
        version, vsrc = "unknown", "none"
        print("warning: 没有给 --game-version 或 --release-info，快照的游戏版本记为 unknown", file=sys.stderr)

    cats = collections.Counter(r["category"] for r in entities.values())
    snap = {
        "format": FORMAT,
        "norm_version": NORM_VERSION,
        "presentation_rules": pres_rules_digest(),
        "game_version": version,
        "game_version_source": vsrc,
        "assembly_informational_version": read_assembly_version(root),
        # 反编译器与语言版本设置会影响输出的语法形状（实测见 docs/SOURCE-FINGERPRINT-2026-11-30.md），两份快照应一致
        "decompiler": a.decompiler,
        "decompiled_lang_version": read_lang_version(root),
        "parse_errors": parse_errors + eng_parse,
        "stats": {
            "entities": dict(sorted(cats.items())),
            "entities_total": len(entities),
            "bases": len(bases),
            "engine_classes": len(engine),
            "engine_members": sum(len(v["members"]) for v in engine.values()),
            "entity_blocks": sum(len(r["blocks"]) for r in entities.values()),
            "presentation_statements_removed": removed,
            "presentation_members_ignored": sum(len(r["presentation_members"]) for r in entities.values()),
        },
        "entities": dict(sorted(entities.items())),
        "bases": dict(sorted(bases.items())),
        "engine": dict(sorted(engine.items())),
    }
    if a.release_info:
        snap["release_commit"] = ri.get("commit")
    os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
    write_snapshot(snap, a.out)
    print(f"{len(entities)} entities {dict(sorted(cats.items()))}, {len(bases)} bases, {len(engine)} engine classes, "
          f"{snap['stats']['engine_members']} engine members, parse errors {snap['parse_errors']} -> {a.out}",
          file=sys.stderr)


# ---------------------------------------------------------------- diff

WEIGHTS = {"hookset": 6, "hook": 4, "logic": 4, "meta": 3, "vars": 3, "upgrade": 3, "helper": 3, "nested": 3, "field": 2}


def block_diff(old, new):
    out = []
    for k in sorted(set(old) | set(new)):
        if k not in old:
            out.append(("added", k))
        elif k not in new:
            out.append(("removed", k))
        elif old[k] != new[k]:
            out.append(("changed", k))
    return out


def kernel_ids(repo):
    p = os.path.join(repo, "sts2-types", "src", "generated_ids.rs")
    src = open(p, encoding="utf-8").read()
    out = {}
    for enum, cat in KERNEL_ENUMS.items():
        m = re.search(r"pub enum " + enum + r" \{(.*?)\n\}", src, re.S)
        out[cat] = set(re.findall(r"^\s+([A-Z]\w*)\s*=", m.group(1), re.M)) if m else set()
    return out


def diff_snapshots(A, B, kernel=None):
    warn = []
    if A.get("norm_version") != B.get("norm_version"):
        warn.append(f"规范化版本不同（{A.get('norm_version')} → {B.get('norm_version')}），哈希不可比，请用同一版工具重做两份快照")
    for f, label in (("decompiler", "反编译器"), ("decompiled_lang_version", "反编译语言版本")):
        if A.get(f) != B.get(f):
            warn.append(f"{label}不同（{A.get(f)} → {B.get(f)}），语法形状可能不同，会有大量误报")
    if A.get("presentation_rules") != B.get("presentation_rules"):
        warn.append("表现忽略规则不同，部分哈希可能因此变化")
    EA, EB = A["entities"], B["entities"]
    BA = {**A["bases"], **EA}
    BB = {**B["bases"], **EB}
    added = sorted(set(EB) - set(EA))
    removed = sorted(set(EA) - set(EB))
    changed = []
    for k in sorted(set(EA) & set(EB)):
        a, b = EA[k], EB[k]
        if a["total"] == b["total"] and a["presentation"] == b["presentation"]:
            continue
        item = {"key": k, "category": b["category"], "name": b["name"]}
        if a["total"] == b["total"]:
            item["presentation_only"] = True
            item["presentation_changed"] = True
            changed.append(item)
            continue
        item["presentation_changed"] = a["presentation"] != b["presentation"]
        item["blocks"] = [{"change": c, "block": blk, "part": blk.split(":")[0],
                           "callers": sorted(kk for kk, rr in b["refs"].items()
                                             if blk.split(":", 1)[1].split("(")[0].split("`")[0].split("/")[-1] in rr)}
                          for c, blk in block_diff(a["blocks"], b["blocks"])]
        item["parts"] = sorted(p for p in set(a["parts"]) | set(b["parts"]) if a["parts"].get(p) != b["parts"].get(p))
        if a["bases"] != b["bases"]:
            item["base_list"] = {"old": a["bases"], "new": b["bases"]}
        dep_changes = []
        for d in sorted(set(a["deps"]) | set(b["deps"])):
            da, db = BA.get(d), BB.get(d)
            if da is None or db is None:
                dep_changes.append({"dep": d, "change": "added" if da is None else "removed"})
            elif da["own"] != db["own"]:
                dep_changes.append({"dep": d, "change": "changed",
                                    "blocks": [{"change": c, "block": blk} for c, blk in block_diff(da["blocks"], db["blocks"])]})
        item["deps_changed"] = dep_changes
        score = sum(WEIGHTS.get(x["part"], 2) for x in item["blocks"])
        score += sum(WEIGHTS["hookset"] for x in item["blocks"] if x["part"] == "hook" and x["change"] != "changed")
        score += 4 * len(dep_changes)
        item["score"] = score
        changed.append(item)

    behav = {c["key"] for c in changed if not c.get("presentation_only")}
    indirect = []
    for k in sorted(set(EB) - behav):
        u = [x for x in EB[k].get("uses", []) if x in behav]
        if u:
            indirect.append({"key": k, "uses_changed": u})

    # 引擎层
    GA, GB = A["engine"], B["engine"]
    eng = []
    for ck in sorted(set(GA) | set(GB)):
        ga, gb = GA.get(ck), GB.get(ck)
        if ga and gb and ga["total"] == gb["total"]:
            continue
        cls = ck.split(".")[-1].split("#")[0]
        if ga is None or gb is None:
            members = []
            status = "added" if ga is None else "removed"
        else:
            status = "changed"
            members = [{"change": c, "member": m} for c, m in block_diff(ga["members"], gb["members"])]
        # 受影响实体（估计）：框架基类变了 → 该类别全部实体；否则按名字匹配——实体直接调用了变化的「类.成员」，
        # 或实体重写的钩子名以变化成员名结尾（如 Hook.ModifyStarCost 变了 → 重写 TryModifyStarCost 的实体）。
        fan = set()
        mnames = {m["member"].split(":", 1)[1].split("(")[0].split("`")[0] for m in members}
        for k, r in EB.items():
            if r.get("framework_base") == cls:
                fan.add(k)
                continue
            if any(c.split(".", 1)[0] == cls and (not members or c.split(".", 1)[1] in mnames) for c in r.get("engine_calls", [])):
                fan.add(k)
            elif mnames and any(hk.split("(")[0].endswith(mn) for hk in r.get("hooks", []) for mn in mnames if len(mn) > 5):
                fan.add(k)
        eng.append({"class": ck, "status": status, "header_changed": bool(ga and gb and ga["header"] != gb["header"]),
                    "members": members, "fan_in": len(fan), "fan_in_sample": sorted(fan)[:12]})
    eng.sort(key=lambda x: (-x["fan_in"], x["class"]))

    summary = collections.defaultdict(lambda: collections.Counter())
    for k in added:
        summary[EB[k]["category"]]["added"] += 1
    for k in removed:
        summary[EA[k]["category"]]["removed"] += 1
    for c in changed:
        summary[c["category"]]["presentation_only" if c.get("presentation_only") else "changed"] += 1

    in_kernel = None
    if kernel:
        ids = kernel_ids(kernel)
        in_kernel = lambda key: key.split("/", 1)[1] in ids.get(key.split("/", 1)[0], set())

    sync = []
    for c in changed:
        if c.get("presentation_only"):
            continue
        sync.append({"key": c["key"], "score": c["score"], "parts": c["parts"],
                     "deps": [d["dep"] for d in c["deps_changed"]],
                     "in_kernel": in_kernel(c["key"]) if in_kernel else None})
    for k in added:
        sync.append({"key": k, "score": 10, "parts": ["new"], "deps": [], "in_kernel": in_kernel(k) if in_kernel else None})
    for k in removed:
        sync.append({"key": k, "score": 8, "parts": ["removed"], "deps": [], "in_kernel": in_kernel(k) if in_kernel else None})
    sync.sort(key=lambda x: (x["in_kernel"] is False, -x["score"], x["key"]))

    return {
        "old_version": A.get("game_version"), "new_version": B.get("game_version"), "warnings": warn,
        "summary": {k: dict(v) for k, v in sorted(summary.items())},
        "added": added, "removed": removed, "changed": changed, "indirect": indirect, "engine": eng,
        "sync_list": sync,
    }


def render_md(R):
    L = [f"# 原版源码指纹变更报告：{R['old_version']} → {R['new_version']}", ""]
    for w in R["warnings"]:
        L.append(f"> 警告：{w}")
    if R["warnings"]:
        L.append("")
    L += ["## 按类别汇总", "", "| 类别 | 新增 | 删除 | 行为变化 | 仅表现变化 |", "|---|---|---|---|---|"]
    for cat, c in R["summary"].items():
        L.append(f"| {cat} | {c.get('added', 0)} | {c.get('removed', 0)} | {c.get('changed', 0)} | {c.get('presentation_only', 0)} |")
    L += ["", f"引擎层变化的类：{len(R['engine'])}；因引用了变化实体而可能间接受影响的实体：{len(R['indirect'])}", ""]
    L += ["## 需要人工同步的清单（按影响排序）", "", "| # | 实体 | 分数 | 变化部分 | 基类变化 | 在内核枚举里 |", "|---|---|---|---|---|---|"]
    for i, s in enumerate(R["sync_list"], 1):
        ik = "" if s["in_kernel"] is None else ("是" if s["in_kernel"] else "否")
        L.append(f"| {i} | {s['key']} | {s['score']} | {', '.join(s['parts'])} | {', '.join(s['deps'])} | {ik} |")
    base_hits = collections.Counter(d for s in R["sync_list"] for d in s["deps"])
    if base_hits:
        L += ["", "## 基类变化（非框架基类）", "", "| 基类 | 受影响实体数 |", "|---|---|"]
        L += [f"| {b} | {n} |" for b, n in base_hits.most_common()]
    if R["added"]:
        L += ["", "## 新增实体", ""] + [f"- {k}" for k in R["added"]]
    if R["removed"]:
        L += ["", "## 删除实体", ""] + [f"- {k}" for k in R["removed"]]
    L += ["", "## 行为变化的实体（子块明细）", ""]
    for c in R["changed"]:
        if c.get("presentation_only"):
            continue
        L.append(f"### {c['key']}（分数 {c['score']}）")
        for b in c["blocks"]:
            extra = f"；调用它的成员：{', '.join(b['callers'])}" if b["callers"] else ""
            L.append(f"- {b['change']} `{b['block']}`{extra}")
        for d in c["deps_changed"]:
            L.append(f"- 基类 {d['dep']} {d['change']}" + "".join(f"\n  - {x['change']} `{x['block']}`" for x in d.get("blocks", [])))
        if c.get("base_list"):
            L.append(f"- 基类列表变化：{c['base_list']['old']} → {c['base_list']['new']}")
        if c["presentation_changed"]:
            L.append("- （另有表现成员变化）")
        L.append("")
    po = [c["key"] for c in R["changed"] if c.get("presentation_only")]
    if po:
        L += ["## 仅表现成员变化（通常不需要同步）", ""] + [f"- {k}" for k in po] + [""]
    if R["engine"]:
        L += ["## 引擎层变化（按受影响实体数排序）", "", "| 类 | 状态 | 变化成员数 | 受影响实体（估计） |", "|---|---|---|---|"]
        for e in R["engine"]:
            L.append(f"| {e['class']} | {e['status']} | {len(e['members'])} | {e['fan_in']} |")
        L.append("")
        for e in R["engine"]:
            if e["members"]:
                L.append(f"- {e['class']}：" + "；".join(f"{m['change']} `{m['member']}`" for m in e["members"][:30])
                         + ("…" if len(e["members"]) > 30 else ""))
        L.append("")
    if R["indirect"]:
        L += ["## 间接受影响（引用了行为变化的实体，自身指纹未变）", ""]
        L += [f"- {x['key']} ← {', '.join(x['uses_changed'])}" for x in R["indirect"]]
    return "\n".join(L) + "\n"


def cmd_diff(a):
    A = json.load(open(a.old, encoding="utf-8"))
    B = json.load(open(a.new, encoding="utf-8"))
    R = diff_snapshots(A, B, a.kernel)
    md = render_md(R)
    if a.md:
        open(a.md, "w", encoding="utf-8").write(md)
    if a.json:
        json.dump(R, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if not a.md:
        sys.stdout.write(md)
    n = len(R["sync_list"])
    print(f"sync list: {n}; engine classes changed: {len(R['engine'])}", file=sys.stderr)


def cmd_coverage(a):
    S = json.load(open(a.snapshot, encoding="utf-8"))
    ids = kernel_ids(a.repo)
    game = collections.defaultdict(set)
    for r in S["entities"].values():
        game[r["category"]].add(r["name"])
    res = {}
    print(f"# 覆盖对照：快照 {S['game_version']} 对内核 ID 枚举\n")
    print("| 类别 | 游戏实体 | 内核枚举 | 两边都有 | 只在游戏 | 只在内核 |")
    print("|---|---|---|---|---|---|")
    for cat in sorted(set(KERNEL_ENUMS.values())):
        g, k = game.get(cat, set()), ids.get(cat, set())
        res[cat] = {"game_only": sorted(g - k), "kernel_only": sorted(k - g)}
        print(f"| {cat} | {len(g)} | {len(k)} | {len(g & k)} | {len(g - k)} | {len(k - g)} |")
    print()
    for cat, r in res.items():
        if r["game_only"]:
            print(f"- {cat} 只在游戏：{', '.join(r['game_only'])}")
        if r["kernel_only"]:
            print(f"- {cat} 只在内核：{', '.join(r['kernel_only'])}")
    if a.json:
        json.dump(res, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def render(n):
    """规范化树 → 紧凑的伪代码（只用于人工排查误报/漏报；字符串仍是哈希）。"""
    if isinstance(n, str):
        return n[2:] if n[:2] in ("i:", "n:", "m:", "d:", "k:", "o:", "t:") else n
    k = n[0]
    ch = [render(c) for c in n[1:]]
    if k == "SimpleMemberAccessExpression":
        return f"{ch[0]}.{ch[1]}"
    if k == "InvocationExpression":
        return f"{ch[0]}{ch[1] if len(ch) > 1 else '()'}"
    if k == "ArgumentList":
        return "(" + ", ".join(ch) + ")"
    if k in ("IdentifierName", "Argument", "EqualsValueClause", "NumericLiteralExpression", "StringLiteralExpression"):
        return " ".join(ch)
    if k == "Block":
        return "{ " + "; ".join(ch) + " }"
    return k.replace("Expression", "").replace("Statement", "") + "(" + " ".join(ch) + ")"


def cmd_show(a):
    """打印某个实体（或引擎类）各成员规范化后的树，用来核对哪些内容进了指纹。"""
    for t in read_jsonl(os.path.join(a.work, a.which + ".jsonl")):
        if t["name"] != a.name:
            continue
        for m in t["members"]:
            tree, _ = process_member(m)
            tag = "IGNORED(表现)" if is_pres_member(m) else classify(m, tree)
            print(f"== {tag}:{m['sig']}  {h([m['mk'], m['mods'], m.get('type'), tree])}")
            print("   " + render(tree))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("snapshot")
    s.add_argument("decompiled")
    s.add_argument("out")
    s.add_argument("--game-version")
    s.add_argument("--release-info", help="游戏目录里的 release_info.json，从中取版本号与提交号")
    s.add_argument("--decompiler", default=None, help="反编译器与设置的说明，原样记进快照，如 'ilspycmd 9.1.0.7988 -p'")
    s.add_argument("--work", default=os.path.join(REPO, "target", "source-fingerprint", "work"),
                   help="中间文件目录（规范化语法树 JSONL，含字符串哈希、不含字符串原文；不入库）")
    d = sp.add_parser("diff")
    d.add_argument("old")
    d.add_argument("new")
    d.add_argument("--md")
    d.add_argument("--json")
    d.add_argument("--kernel", help="仓库根；给出时清单里标明实体是否在内核 ID 枚举里，并把内核有的排在前面")
    c = sp.add_parser("coverage")
    c.add_argument("snapshot")
    c.add_argument("repo", nargs="?", default=REPO)
    c.add_argument("--json")
    w = sp.add_parser("show")
    w.add_argument("name")
    w.add_argument("--which", default="entities", choices=["entities", "engine"])
    w.add_argument("--work", default=os.path.join(REPO, "target", "source-fingerprint", "work"))
    a = ap.parse_args()
    {"snapshot": cmd_snapshot, "diff": cmd_diff, "coverage": cmd_coverage, "show": cmd_show}[a.cmd](a)


if __name__ == "__main__":
    main()
