"""把卡牌类的通用语法树提升成 IR（见 ../IR.md）。

入口：lift_card(cls, pool) -> dict。提升失败的结构不抛出到外面，而是记进 card["issues"]，
每条 {"where": 方法名, "cat": 失败类别, "detail": 具体构造}。issues 为空即「结构完整」。
"""

import re

import astlib as A

# ---------------------------------------------------------------- 词表：表现类调用（忽略表）

# 判断依据（写进 IR.md 的忽略表）：
#   1. 接收者或类型名是 Godot 节点类（N 开头、第二个字母大写：NCombatRoom、NGame、NRun、N*Vfx…），
#      这些类在 MegaCrit.Sts2.Core.Nodes.* 命名空间，只操作场景树；
#   2. 命令类里只做动画、音效、特效、等待、预览的方法（VfxCmd.*、SfxCmd.*、Cmd.Wait…、CreatureCmd.TriggerAnim、
#      CardCmd.Preview、MelodyCmd.PlayMelodyVfx）；
#   3. 攻击构造器上只设置表现参数的方法（WithHitFx、WithAttackerAnim…）；
#   4. 角色类的动画名/延时查询（Ironclad.GetHeavyAnimIfApplicable…）与日志。
PRESENTATION_STATIC = {
    "VfxCmd", "SfxCmd", "Cmd", "Log", "SaveManager", "Mathf", "NCombatRoom", "NGame", "NRun",
    "TaskHelper", "NDebugAudioManager", "NAudioManager",
}
PRESENTATION_KEYS = {
    "CreatureCmd.TriggerAnim", "CardCmd.Preview", "MelodyCmd.PlayMelodyVfx", "LocalContext.IsMe",
    "Ironclad.GetHeavyAnimIfApplicable", "Ironclad.GetHeavyAttackDelayIfApplicable",
    "Fool.GetShootBowAnimIfApplicable", "Fool.GetShootBowDelayIfApplicable",
    "Necrobinder.GetSummonAnimIfApplicable", "Necrobinder.GetSummonDelayIfApplicable",
    "PowerCmd.FlashIfNeeded",
}
PRESENTATION_METHODS = {
    "AddChildSafely", "GetCreatureNode", "GetVfxContainer", "GetBottomOfHitbox", "GetVfxNode", "SpawnVfx",
    "Flash", "PlayVfx", "ShakeOstyIfDead", "GetTopOfHitbox", "GetCenterOfHitbox",
}
ATTACK_PRESENTATION = {
    "WithHitFx", "WithAttackerAnim", "WithAttackerFx", "WithHitVfxNode", "WithHitVfxSpawnedAtBase",
    "SpawningHitVfxOnEachCreature", "OnlyPlayAnimOnce", "WithNoAttackerAnim", "WithWaitBeforeHit",
}
GODOT_NODE = re.compile(r"^N[A-Z]")

LINQ = {
    "Where", "ToList", "ToArray", "Count", "Any", "All", "FirstOrDefault", "First", "Last", "LastOrDefault",
    "Select", "SelectMany", "OfType", "Sum", "Take", "Skip", "Contains", "Reverse", "MinBy", "MaxBy", "Min", "Max",
    "Distinct", "Except", "Concat", "Prepend", "Append", "OrderBy", "OrderByDescending", "ThenBy", "Cast",
    "ToDictionary", "ToHashSet", "Single", "SingleOrDefault", "GroupBy", "Aggregate", "DistinctBy", "Zip",
}
RNG_LINQ = {"StableShuffle", "TakeRandom", "UnstableShuffle"}

ENUM_TYPES = {
    "CardType", "PileType", "CardPilePosition", "ValueProp", "CardKeyword", "CardTag", "TargetType", "CardRarity",
    "CardPreviewStyle", "PowerType", "OrbEvokeType", "ModifyDamageHookType", "CardPreviewMode", "CombatSide",
    "UpgradeDisplay", "VfxColor", "FastModeType", "StarCostType", "PowerStackType", "CardSelectionKind",
    "MultiplayerConstraint", "EnchantmentStatus",
}

# DynamicVars 上的便捷属性名 → 变量名
VAR_ALIASES = {
    "Strength": "StrengthPower", "Dexterity": "DexterityPower", "Doom": "DoomPower", "Poison": "PoisonPower",
    "Vulnerable": "VulnerablePower", "Weak": "WeakPower",
}

DECL_TYPES = {
    "CardModel": "Card", "Creature": "Creature", "CardPile": "Pile", "int": "Num", "decimal": "Num", "float": "Num",
    "double": "Num", "bool": "Bool", "AttackCommand": "Attack", "PowerModel": "Power", "Player": "Player",
    "List<CardModel>": "CardList", "IEnumerable<CardModel>": "CardList", "CardModel[]": "CardList",
    "IReadOnlyList<CardModel>": "CardList", "List<Creature>": "CreatureList", "IEnumerable<Creature>": "CreatureList",
    "IReadOnlyList<Creature>": "CreatureList", "OrbModel": "Orb", "PotionModel": "Potion",
}

# 已知属性的类型（用于推断后续成员读取的「接收者类型」）
PROP_TYPES = {
    ("Pile", "Cards"): "CardList", ("Combat", "HittableEnemies"): "CreatureList", ("Combat", "Enemies"): "CreatureList",
    ("Creature", "Powers"): "PowerList", ("Attack", "Results"): "ResultListList", ("Creature", "Block"): "Num",
    ("Creature", "CurrentHp"): "Num", ("Creature", "MaxHp"): "Num", ("Card", "EnergyCost"): "EnergyCost",
    ("Card", "Type"): "Enum", ("Card", "Owner"): "Player", ("Player", "Creature"): "Creature",
    ("Power", "Amount"): "Num", ("Card", "DynamicVars"): "Vars", ("Card", "Keywords"): "KeywordSet",
    ("Card", "Tags"): "TagSet", ("Card", "IsUpgraded"): "Bool", ("Card", "IsUpgradable"): "Bool",
    ("Creature", "IsAlive"): "Bool", ("Player", "PlayerCombatState"): "PlayerCombat",
    ("PlayerCombat", "AllCards"): "CardList", ("PlayerCombat", "ExhaustPile"): "Pile", ("Player", "Osty"): "Creature",
    ("Combat", "PlayerCreatures"): "CreatureList", ("Result", "WasTargetKilled"): "Bool",
    ("Player", "Character"): "Character", ("Character", "CardPool"): "CardPool", ("Player", "UnlockState"): "UnlockState",
    ("Card", "CombatState"): "Combat", ("Creature", "Player"): "Player", ("Creature", "CombatState"): "Combat",
    ("CombatManager", "History"): "History", ("History", "Entries"): "EntryList", ("PlayerCombat", "OrbQueue"): "OrbQueue",
    ("OrbQueue", "Orbs"): "OrbList", ("PlayerCombat", "Hand"): "Pile", ("Card", "Pile"): "Pile", ("Combat", "Players"): "PlayerList",
    ("CardPlay", "Card"): "Card", ("CardPlay", "Player"): "Player", ("Creature", "Monster"): "Monster",
}
STATIC_TYPES = {"CombatManager.Instance": "CombatManager"}
API_RET = {
    "CardSelectCmd.FromHand": "CardList", "CardSelectCmd.FromCombatPile": "CardList",
    "CardSelectCmd.FromHandForDiscard": "CardList", "CardSelectCmd.FromHandForUpgrade": "Card",
    "CardSelectCmd.FromChooseACardScreen": "Card", "CardSelectCmd.FromSimpleGrid": "CardList",
    "CardFactory.GetDistinctForCombat": "CardList", "CardFactory.GetForCombat": "CardList",
    "Card.CreateClone": "Card", "Combat.CreateCard": "Card", "CardPileCmd.Draw": "CardList",
    "PowerCmd.Apply": "Power", "Creature.GetPower": "Power", "Card.ResolveEnergyXValue": "Num",
    "Card.ResolveStarXValue": "Num", "Creature.GetPowerAmount": "Num", "Creature.HasPower": "Bool",
    "CardPileCmd.AddGeneratedCardToCombat": "Card", "CreatureCmd.Damage": "ResultList",
    "Combat.GetTeammatesOf": "CreatureList", "Combat.GetOpponentsOf": "CreatureList", "CardPool.GetUnlockedCards": "CardList",
    "CardPile.GetCards": "CardList", "DoomPower.GetDoomedCreatures": "CreatureList", "ModelDb.CardPool": "CardPool",
}

CHOICE_TYPES = {"PlayerChoiceContext"}
PARAM_TYPES = {"DamageResult": "Result", "ValueProp": "Enum", "CardPlay": "CardPlay", "IRunState": "Run",
               "ICombatState": "Combat", "CombatState": "Combat", "CombatSide": "Enum", "PileType": "Enum"}


class Unsup(Exception):
    def __init__(self, cat, detail=""):
        super().__init__(f"{cat}: {detail}")
        self.cat = cat
        self.detail = detail


class Presentation(Exception):
    def __init__(self, key):
        super().__init__(key)
        self.key = key


def num_str(v):
    s = str(v)
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


# ---------------------------------------------------------------- 语法预处理


def rewrite_condaccess(e):
    """a?.b.c → 把 when-not-null 里的 mbind 换成以 a 为接收者的普通成员访问，并打上 nullsafe。"""
    if isinstance(e, list):
        return [rewrite_condaccess(x) for x in e]
    if not isinstance(e, dict):
        return e
    e = {k: rewrite_condaccess(v) for k, v in e.items()}
    if e.get("k") == "condaccess":
        recv = e["e"]

        def sub(w):
            if isinstance(w, dict):
                if w.get("k") == "mbind":
                    return {"k": "mem", "e": recv, "n": w["n"], "nullsafe": True, "targs": w.get("targs")}
                if w.get("k") in ("mem", "call", "index", "condaccess"):
                    w = dict(w)
                    key = "e" if w["k"] != "call" else "f"
                    w[key] = sub(w[key])
                    return w
            return w

        return sub(e["w"])
    return e


def is_presentation_key(key, call):
    root = key.split(".")[0]
    meth = key.split(".")[-1]
    if key in PRESENTATION_KEYS or root in PRESENTATION_STATIC or GODOT_NODE.match(root):
        return True
    if meth in PRESENTATION_METHODS:
        return True
    # 接收者链里出现 Godot 节点（NCombatRoom.Instance?.CombatVfxContainer.AddChildSafely 等）
    f = call["f"]
    cur = f.get("e") if f["k"] == "mem" else None
    while cur is not None and isinstance(cur, dict):
        if cur.get("k") == "id" and GODOT_NODE.match(cur["n"]):
            return True
        cur = cur.get("e") if cur.get("k") in ("mem", "call") else (cur.get("f") if cur.get("k") == "call" else None)
    return False


def contains_presentation(e, locals_):
    for n in A.walk(e):
        if n.get("k") == "call" and is_presentation_key(A.call_key(n, locals_), n):
            return True
        if n.get("k") == "new" and (GODOT_NODE.match(n.get("t") or "") or n.get("t") in ("Color", "Vector2")):
            return True
    return False


# ---------------------------------------------------------------- 提升


class Ctx:
    def __init__(self, cls, method, entity="Card"):
        self.cls = cls
        self.method = method
        self.entity = entity
        self.locals = {}  # name -> type tag
        self.params = {p["n"]: p.get("t") for p in method.get("params", [])}
        self.dead = set()  # 只用于表现的局部
        self.pending_attacks = {}  # 分步构建的 AttackCommand
        self.ignored = []
        self.vocab = []  # (kind, key)
        self.own_props = {p["name"]: p for p in cls["props"]}
        self.own_methods = {m["name"]: m for m in cls["methods"]}
        self.own_fields = {f["name"]: f for f in cls["fields"]}
        self.inline_depth = 0
        self.lambda_types = {}

    def all_locals(self):
        return set(self.locals) | set(self.params) | set(self.lambda_types)


def self_type(ctx):
    return ctx.entity


def lift_var_name(n):
    return VAR_ALIASES.get(n, n)


def lx(e, ctx):
    """表达式 → (ir, type)。"""
    if e is None:
        return {"null": True}, "Null"
    k = e["k"]
    if k == "lit":
        lt = e["lt"]
        if lt == "Numeric":
            return {"num": num_str(e["v"])}, "Num"
        if lt in ("True", "False"):
            return {"bool": lt == "True"}, "Bool"
        if lt == "Null":
            return {"null": True}, "Null"
        if lt == "String":
            return {"str": e["v"]}, "Str"
        if lt == "Default":
            return ({"num": "0"}, "Num") if e.get("t") in ("decimal", "int", None) else ({"null": True}, "Null")
        raise Unsup("字面量", lt)
    if k == "id":
        n = e["n"]
        if n in ctx.lambda_types:
            return {"local": n}, ctx.lambda_types[n]
        if n in ctx.pending_attacks:
            st = ctx.pending_attacks.pop(n)
            return {"attack_spec": st}, "AttackSpec"
        if n in ctx.locals:
            if n in ctx.dead:
                raise Presentation("local:" + n)
            return {"local": n}, ctx.locals[n]
        if n in ctx.params:
            t = ctx.params[n]
            if t in CHOICE_TYPES:
                return {"ctx": "choice"}, "Choice"
            if t == "CardPlay":
                return {"ctx": "card_play"}, "CardPlay"
            tt = (t or "?").rstrip("?")
            return {"param": n}, DECL_TYPES.get(tt, PARAM_TYPES.get(tt, tt))
        if n in ctx.own_props or n in ctx.own_fields:
            return lift_own_member(n, ctx)
        if n == "_":
            return {"discard": True}, "?"
        if not A.STATIC_LIKE.match(n):
            # 小写名：前面声明失败的局部（失败已另记），按未知类型的局部处理
            return {"local": n}, "?"
        # 继承来的成员（base. 被反编译器省略的情况）
        return lift_member({"k": "base"}, n, e, ctx)
    if k in ("base", "this"):
        return {"ctx": "self"}, self_type(ctx)
    if k == "mem":
        return lift_member(e["e"], e["n"], e, ctx)
    if k == "call":
        return lift_call(e, ctx)
    if k == "await":
        return lx(e["e"], ctx)
    if k == "bin":
        op = e["op"]
        l, lt_ = lx(e["l"], ctx)
        if op in ("is", "as"):
            r = None
        else:
            r, _ = lx(e["r"], ctx)
        if op in ("==", "!=", "<", ">", "<=", ">=", "&&", "||"):
            return {"bin": op, "l": l, "r": r}, "Bool"
        if op == "??":
            return {"bin": "??", "l": l, "r": r}, lt_
        if op in ("+", "-", "*", "/", "%"):
            return {"bin": op, "l": l, "r": r}, "Num"
        if op == "|":
            return {"bin": "|", "l": l, "r": r}, lt_
        if op == "is" and e["r"].get("k") == "id":
            ctx.vocab.append(("read", f"is:{e['r']['n']}"))
            return {"istype": e["r"]["n"], "e": l}, "Bool"
        if op in ("is", "as"):
            raise Unsup("类型判断/转换", op)
        raise Unsup("运算符", op)
    if k == "un":
        inner, t = lx(e["e"], ctx)
        if e["op"] == "!":
            return {"not": inner}, "Bool"
        if e["op"] == "-":
            return {"neg": inner}, "Num"
        raise Unsup("自增自减用作表达式", e["op"])
    if k == "cond":
        c, _ = lx(e["c"], ctx)
        t, tt = lx(e["t"], ctx)
        f, _ = lx(e["f"], ctx)
        return {"cond": c, "t": t, "f": f}, tt
    if k == "cast":
        inner, t = lx(e["e"], ctx)
        if e["t"] in ("int", "decimal", "float", "double"):
            return {"cast": e["t"], "e": inner}, "Num"
        if e["t"] in ("CalculatedVar", "CalculatedDamageVar", "CalculatedBlockVar"):
            return inner, t
        raise Unsup("类型转换", e["t"])
    if k == "lambda":
        return lift_lambda(e, ctx, "?"), "Fn"
    if k == "query":
        if e.get("others"):
            raise Unsup("LINQ 查询语法", ",".join(e["others"]))
        src, st = lx(e["coll"], ctx)
        elem = elem_type(st)
        ctx.lambda_types[e["v"]] = elem
        try:
            conds = [lx(w, ctx)[0] for w in e["wheres"]]
            sel = e.get("select")
            if not (sel and sel.get("k") == "id" and sel["n"] == e["v"]):
                raise Unsup("LINQ 查询语法", "select 非恒等")
        finally:
            ctx.lambda_types.pop(e["v"], None)
        body = conds[0] if conds else {"bool": True}
        for c in conds[1:]:
            body = {"bin": "&&", "l": body, "r": c}
        ctx.vocab.append(("linq", "Where"))
        return {"linq": "Where", "src": src, "fn": {"lambda": [e["v"]], "body": body}}, st
    if k == "is":
        inner, _ = lx(e["e"], ctx)
        p = e["pat"]
        if p["k"] == "const":
            return {"bin": "==", "l": inner, "r": lx(p["e"], ctx)[0]}, "Bool"
        if p["k"] == "not" and p["p"]["k"] == "const":
            return {"bin": "!=", "l": inner, "r": lx(p["p"]["e"], ctx)[0]}, "Bool"
        if p["k"] == "type" and not p.get("n"):
            ctx.vocab.append(("read", f"is:{p['t']}"))
            return {"istype": p["t"], "e": inner}, "Bool"
        raise Unsup("模式匹配", p["k"])
    if k == "new":
        t = e["t"]
        if t == "CardSelectorPrefs":
            args = e["args"]
            prefs = {"prefs": True}
            if len(args) >= 2:
                prefs["count"] = lx(args[1]["e"], ctx)[0]
            if len(args) >= 3:
                prefs["max"] = lx(args[2]["e"], ctx)[0]
            if e.get("init"):
                for it in e["init"]:
                    if it and it.get("k") == "assign" and it["l"].get("k") == "id":
                        prefs[it["l"]["n"]] = lx(it["r"], ctx)[0]
            return prefs, "Prefs"
        if re.match(r"^(List|HashSet)<\w+>$", t) and not e["args"]:
            et = re.match(r"^\w+<(\w+)>$", t).group(1)
            items = [lx(x, ctx)[0] for x in (e.get("init") or [])]
            return {"list": items}, DECL_TYPES.get(f"List<{et}>", "List")
        if t.startswith("global::_003C_003Ez__ReadOnly") and len(e["args"]) == 1:
            et = re.search(r"<(\w+)>$", t)
            inner, it = lx(e["args"][0]["e"], ctx)
            tt = DECL_TYPES.get(f"List<{et.group(1)}>", "List") if et else "List"
            return ({"list": [inner]} if "List" not in t.split("<")[0][-5:] or "SingleElement" in t else inner), tt
        if GODOT_NODE.match(t) or t in ("Color", "Vector2", "LocString"):
            raise Presentation("new:" + t)
        raise Unsup("对象构造", t)
    if k == "index":
        recv = e["e"]
        if recv.get("k") == "mem" and recv["n"] == "DynamicVars" and recv["e"]["k"] in ("base", "this"):
            a = e["args"][0]["e"]
            if a["k"] == "lit":
                return {"varref": a["v"]}, "Var"
        raise Unsup("下标访问", A.render(e)[:60])
    if k == "outvar":
        if e["n"] == "_":
            return {"discard": True}, "?"
        raise Unsup("out 参数", e["n"])
    if k == "array":
        items = [lx(x, ctx)[0] for x in (e.get("items") or [])]
        return {"list": items}, "List"
    if k == "typeof":
        return {"typeref": e["t"]}, "Type"
    if k == "str":
        return {"str": "<interp>"}, "Str"
    if k == "assign":
        raise Unsup("赋值用作表达式", "")
    raise Unsup("语法:" + (e.get("syn") or k), "")


def elem_type(t):
    if t and t.endswith("List") and t != "List":
        return t[: -len("List")] or "?"
    if t == "ResultListList":
        return "ResultList"
    return "?"


def lift_lambda(e, ctx, param_type):
    ps = e["ps"]
    types = param_type if isinstance(param_type, list) else [param_type] * len(ps)
    for p, t in zip(ps, types):
        ctx.lambda_types[p] = t
    try:
        if e.get("body") is not None:
            body, _ = lx(e["body"], ctx)
        else:
            blk = e.get("block") or []
            if len(blk) == 1 and blk[0]["k"] == "return":
                body, _ = lx(blk[0]["e"], ctx)
            else:
                raise Unsup("多语句 lambda", f"{len(blk)} 条语句")
    finally:
        for p in ps:
            ctx.lambda_types.pop(p, None)
    return {"lambda": ps, "body": body}


def lift_own_member(n, ctx, args=None):
    """本类自己定义的属性/方法：表达式体或单条 return 的就地内联；否则判失败。"""
    if ctx.inline_depth > 4:
        raise Unsup("本类辅助成员", "递归内联")
    if n in ctx.own_fields:
        ctx.vocab.append(("state", f"{ctx.cls['name']}.{n}"))
        return {"own_field": n}, "?"
    if n in ctx.own_props:
        p = ctx.own_props[n]
        body = p.get("expr")
        if body is None and isinstance(p.get("get"), list) and len(p["get"]) == 1 and p["get"][0]["k"] == "return":
            body = p["get"][0]["e"]
        if body is None:
            if isinstance(p.get("get"), list) and p.get("set"):
                # 带 AssertMutable 的私有状态属性：视为卡牌私有状态
                ctx.vocab.append(("state", f"{ctx.cls['name']}.{n}"))
                return {"own_field": n}, "Num"
            raise Unsup("本类辅助成员", f"属性 {n}（多语句）")
        ctx.inline_depth += 1
        try:
            return lx(rewrite_condaccess(body), ctx)
        finally:
            ctx.inline_depth -= 1
    m = ctx.own_methods[n]
    body = m.get("body") or []
    if len(body) == 1 and body[0]["k"] == "return" and body[0].get("e") is not None:
        # 形参替换为实参：把形参名作为 lambda 局部
        saved = dict(ctx.lambda_types)
        subst = {}
        for p, a in zip(m["params"], args or []):
            subst[p["n"]] = a
        ctx.inline_depth += 1
        try:
            ir, t = lx(rewrite_condaccess(body[0]["e"]), ctx_with_params(ctx, m["params"]))
        finally:
            ctx.inline_depth -= 1
            ctx.lambda_types = saved
        if subst:
            ir = {"let_in": [[p, a] for p, a in subst.items()], "e": ir}
        return ir, t
    raise Unsup("本类辅助成员", f"方法 {n}（{len(body)} 条语句）")


def ctx_with_params(ctx, params):
    for p in params:
        ctx.lambda_types[p["n"]] = DECL_TYPES.get(p.get("t"), p.get("t") or "?")
    return ctx


def is_static_type(e, ctx):
    return e.get("k") == "id" and A.STATIC_LIKE.match(e["n"]) and e["n"] not in ctx.all_locals() \
        and e["n"] not in ctx.own_props and e["n"] not in ctx.own_fields


def lift_member(recv, n, whole, ctx):
    # DynamicVars
    if recv.get("k") == "mem" and recv["n"] == "DynamicVars" and recv["e"]["k"] in ("base", "this"):
        return {"varref": lift_var_name(n)}, "Var"
    if recv.get("k") == "index":
        r, rt = lx(recv, ctx)
        if rt == "Var":
            return var_field(r, n, ctx)
    # 静态枚举/类型成员
    if is_static_type(recv, ctx):
        tn = recv["n"]
        if tn in ENUM_TYPES:
            return {"enum": f"{tn}.{n}"}, "Enum"
        if GODOT_NODE.match(tn) or tn in PRESENTATION_STATIC:
            raise Presentation(f"{tn}.{n}")
        if tn == "CardSelectorPrefs":
            return {"str": f"{tn}.{n}"}, "Str"
        ctx.vocab.append(("read", f"{tn}.{n}"))
        return {"static": f"{tn}.{n}"}, STATIC_TYPES.get(f"{tn}.{n}", "?")
    r, rt = lx(recv, ctx)
    if rt == "Var":
        return var_field(r, n, ctx)
    if r.get("ctx") == "self" and ctx.entity == "Card":
        if n == "IsUpgraded":
            return {"upgraded": True}, "Bool"
        if n == "Owner":
            return {"ctx": "player"}, "Player"
        if n == "CombatState":
            return {"ctx": "combat"}, "Combat"
        if n == "SelectionScreenPrompt":
            return {"str": "prompt"}, "Str"
        if n in ctx.own_props or n in ctx.own_fields:
            return lift_own_member(n, ctx)
    if r.get("ctx") == "self" and ctx.entity in ("Power", "Relic"):
        if n == "Owner":
            return ({"ctx": "owner"}, "Creature") if ctx.entity == "Power" else ({"ctx": "player"}, "Player")
        if n == "CombatState":
            return {"ctx": "combat"}, "Combat"
        if n in ctx.own_props or n in ctx.own_fields:
            return lift_own_member(n, ctx)
    if r.get("ctx") == "player" and n == "Creature":
        return {"ctx": "owner"}, "Creature"
    if r.get("ctx") == "card_play" and n == "Target":
        return {"ctx": "target"}, "Creature"
    if rt == "Player" and n == "RunState":
        return {"ctx": "run"}, "Run"
    if rt == "Run" and n == "Rng":
        return {"ctx": "rng"}, "Rng"
    if rt == "Rng":
        return {"rngstream": n}, "RngStream"
    if rt == "Enum" and n in ("Hand", "Draw", "Discard", "Exhaust", "Play"):
        pass
    key = f"{rt}.{n}"
    ctx.vocab.append(("read", key))
    out = {"read": n, "of": r, "on": rt}
    if whole.get("nullsafe"):
        out["nullsafe"] = True
    return out, PROP_TYPES.get((rt, n), "?")


def var_field(r, n, ctx):
    if "varref" not in r:
        ctx.vocab.append(("read", f"Var.{n}"))
        return {"read": n, "of": r, "on": "Var"}, "?"
    name = r["varref"]
    if n == "BaseValue":
        return {"var": name}, "Num"
    if n == "IntValue":
        return {"var": name, "int": True}, "Num"
    if n == "Props":
        return {"varprops": name}, "Enum"
    ctx.vocab.append(("read", f"Var.{n}"))
    raise Unsup("变量成员", n)


def lift_args(args, ctx, types=None):
    out = []
    for i, a in enumerate(args):
        e = a["e"]
        if e["k"] == "lambda":
            ir = lift_lambda(e, ctx, (types or {}).get(i, "?"))
        else:
            ir, _ = lx(e, ctx)
        if a.get("name"):
            out.append({"name": a["name"], "e": ir})
        else:
            out.append({"e": ir})
    return out


def lift_call(call, ctx):
    L = ctx.all_locals()
    key = A.call_key(call, L)
    if is_presentation_key(key, call):
        raise Presentation(key)
    f = call["f"]
    if f["k"] == "id":
        n = f["n"]
        if n in ctx.own_methods:
            return lift_own_member(n, ctx, [lx(a["e"], ctx)[0] for a in call["args"]])
        # 基类方法
        api = f"{self_type(ctx)}.{n}"
        ctx.vocab.append(("api", api))
        return {"api": api, "recv": {"ctx": "self"}, "args": lift_args(call["args"], ctx)}, API_RET.get(api, "?")
    if f["k"] != "mem":
        raise Unsup("调用形式", f["k"])
    meth = f["n"]
    recv = f["e"]
    targs = f.get("targs")
    if A.chain_root(call, L) == "DamageCmd.Attack" or key == "DamageCmd.Attack":
        raise Unsup("攻击命令用作表达式", "")
    # PileType.X.GetPile(owner)
    if meth == "GetPile" and recv.get("k") == "mem" and recv["e"].get("k") == "id" and recv["e"]["n"] == "PileType":
        ctx.vocab.append(("api", "PileType.GetPile"))
        return {"pile": recv["n"], "owner": lx(call["args"][0]["e"], ctx)[0]}, "Pile"
    if meth == "ThrowIfNull" and key == "ArgumentNullException.ThrowIfNull":
        return {"require": lx(call["args"][0]["e"], ctx)[0]}, "Void"
    if is_static_type(recv, ctx):
        api = f"{recv['n']}.{meth}"
        ctx.vocab.append(("api", api))
        out = {"api": api, "args": lift_args(call["args"], ctx, {1: "Card"} if meth == "FromHand" else None)}
        if targs:
            out["targs"] = targs
        return out, API_RET.get(api, "?")
    r, rt = lx(recv, ctx)
    if rt == "Var":
        if meth == "Calculate":
            return {"calc": r["varref"], "target": lx(call["args"][0]["e"], ctx)[0]}, "Num"
        ctx.vocab.append(("api", f"Var.{meth}"))
        raise Unsup("变量方法", meth)
    if meth in LINQ:
        ctx.vocab.append(("linq", meth))
        et = elem_type(rt)
        args = lift_args(call["args"], ctx, {0: et})
        out = {"linq": meth, "src": r}
        if targs:
            out["targs"] = targs
        if args:
            out["args"] = args
        if meth in ("Where", "ToList", "ToArray", "Take", "Skip", "Reverse", "Distinct", "OrderBy", "Cast"):
            t = rt
        elif meth == "OfType":
            t = "CardList" if rt == "CardList" else rt
        elif meth in ("FirstOrDefault", "First", "Last", "LastOrDefault", "Single", "SingleOrDefault", "MinBy", "MaxBy"):
            t = et
        elif meth in ("Count", "Sum", "Min", "Max"):
            t = "Num"
        elif meth in ("Any", "All", "Contains"):
            t = "Bool"
        elif meth == "SelectMany":
            t = "ResultList" if rt == "ResultListList" else "?"
            if rt == "ResultListList":
                t = "ResultList"
        else:
            t = "?"
        if meth == "SelectMany" and rt == "ResultListList":
            t = "ResultList"
        return out, t
    if meth in RNG_LINQ or (rt == "RngStream" and meth in ("NextItem", "NextInt", "NextFloat", "NextBool")):
        ctx.vocab.append(("rng", meth))
        args = lift_args(call["args"], ctx)
        if rt == "RngStream":
            return {"rng": meth, "stream": r.get("rngstream", "?"), "args": args}, elem_type(lx(call["args"][0]["e"], ctx)[1]) if call["args"] else "Num"
        return {"rng": meth, "src": r, "args": args}, rt if meth != "NextItem" else elem_type(rt)
    if meth == "Add" and rt in ("CardList", "CreatureList", "List"):
        ctx.vocab.append(("linq", "Add"))
        return {"list_add": r, "e": lx(call["args"][0]["e"], ctx)[0]}, "Void"
    api = f"{rt}.{meth}"
    ctx.vocab.append(("api", api))
    out = {"api": api, "recv": r, "args": lift_args(call["args"], ctx)}
    if targs:
        out["targs"] = targs
    if f.get("nullsafe"):
        out["nullsafe"] = True
    return out, API_RET.get(api, "?")


# ---------------------------------------------------------------- 攻击命令


def attack_chain(e, ctx):
    """DamageCmd.Attack(x).A(..).B(..)…[.Execute(ctx)] → 攻击语句；返回 (stmt, executed)。"""
    chain = []
    cur = e
    while True:
        if cur["k"] == "await":
            cur = cur["e"]
            continue
        if cur["k"] != "call" or cur["f"]["k"] != "mem":
            raise Unsup("攻击命令", "链形式")
        recv = cur["f"]["e"]
        name = cur["f"]["n"]
        if recv.get("k") == "id" and recv["n"] == "DamageCmd" and name == "Attack":
            root_arg = cur["args"][0]["e"]
            break
        chain.append((name, cur["args"]))
        cur = recv
    chain.reverse()
    dmg, dt = lx(root_arg, ctx)
    st = {"s": "attack", "dmg": dmg, "hits": {"num": "1"}, "target": None, "src": None}
    executed = False
    ctx.vocab.append(("api", "DamageCmd.Attack"))
    for name, args in chain:
        if name in ATTACK_PRESENTATION:
            ctx.ignored.append("AttackCommand." + name)
            continue
        ctx.vocab.append(("api", "AttackCommand." + name))
        if name == "FromCard":
            st["src"] = {"card": True}
        elif name == "FromOsty":
            st["src"] = {"osty": lx(args[0]["e"], ctx)[0]}
        elif name == "Targeting":
            st["target"] = {"single": lx(args[0]["e"], ctx)[0]}
        elif name == "TargetingAllOpponents":
            st["target"] = {"all": True}
        elif name == "TargetingRandomOpponents":
            st["target"] = {"random": True}
            if len(args) > 1:
                st["target"]["dup"] = lx(args[1]["e"], ctx)[0]
        elif name == "WithHitCount":
            st["hits"] = lx(args[0]["e"], ctx)[0]
        elif name == "Unpowered":
            st["unpowered"] = True
        elif name == "FromArrow":
            st["from_arrow"] = True
        elif name in ("BeforeDamage", "AfterAttackerAnim"):
            lam = args[0]["e"]
            body = lift_block(lam.get("block") or [], ctx) if lam.get("block") is not None else []
            body = [s for s in body if not (s.get("s") == "return")]
            if body:
                st["before_damage" if name == "BeforeDamage" else "after_anim"] = body
            else:
                ctx.ignored.append("AttackCommand." + name + "(仅表现)")
        elif name == "Execute":
            executed = True
        else:
            raise Unsup("攻击构造器方法", name)
    return st, executed


def is_attack_expr(e, ctx):
    cur = e
    while cur and cur.get("k") in ("await", "call"):
        if cur["k"] == "await":
            cur = cur["e"]
            continue
        f = cur["f"]
        if f["k"] != "mem":
            return False
        if f["e"].get("k") == "id" and f["e"]["n"] == "DamageCmd" and f["n"] == "Attack":
            return True
        cur = f["e"]
    return False


# ---------------------------------------------------------------- 语句


def lift_block(stmts, ctx):
    out = []
    for s in stmts:
        out.extend(lift_stmt(s, ctx))
    return out


def lvalue(e, ctx):
    k = e["k"]
    if k == "id":
        n = e["n"]
        if n in ctx.locals:
            return {"local": n}
        if n in ctx.own_props or n in ctx.own_fields:
            ctx.vocab.append(("state", f"{ctx.cls['name']}.{n}"))
            return {"own_field": n}
        raise Unsup("赋值目标", n)
    if k == "mem":
        ir, t = lx(e, ctx)
        if "var" in ir:
            ctx.vocab.append(("state", "Var.BaseValue="))
            return {"var": ir["var"]}
        if "read" in ir:
            ctx.vocab.append(("write", f"{ir['on']}.{ir['read']}"))
            return {"write": ir["read"], "of": ir["of"], "on": ir["on"]}
        raise Unsup("赋值目标", A.render(e)[:60])
    raise Unsup("赋值目标", k)


def lift_stmt(s, ctx):
    k = s["k"]
    L = ctx.all_locals()
    try:
        if k == "expr":
            e = rewrite_condaccess(s["e"])
            inner = e["e"] if e["k"] == "await" else e
            if inner["k"] == "call":
                key = A.call_key(inner, L)
                if key == "CardCmd.PreviewCardPileAdd":
                    ctx.ignored.append(key)
                    return lift_stmt({"k": "expr", "e": inner["args"][0]["e"], "line": s["line"]}, ctx)
                if is_attack_expr(inner, ctx):
                    st, executed = attack_chain(inner, ctx)
                    if not executed:
                        raise Unsup("攻击命令", "未 Execute")
                    return [st]
                # 分步构建的攻击：local.Execute(ctx) / local.WithXxx(..)
                f = inner["f"]
                if f["k"] == "mem" and f["e"].get("k") == "id" and f["e"]["n"] in ctx.pending_attacks:
                    nm = f["e"]["n"]
                    if f["n"] == "Execute":
                        st = ctx.pending_attacks.pop(nm)
                        return [st]
                    if f["n"] in ATTACK_PRESENTATION:
                        ctx.ignored.append("AttackCommand." + f["n"])
                        return []
                    raise Unsup("攻击构造器分步构建", f["n"])
            if inner["k"] == "assign":
                if inner["l"].get("k") == "id" and inner["l"]["n"] in ctx.dead:
                    ctx.ignored.append("表现局部赋值")
                    return []
                lhs = lvalue(inner["l"], ctx)
                rhs, _ = lx(inner["r"], ctx)
                return [{"s": "set", "lhs": lhs, "op": inner["op"], "e": rhs}]
            if inner["k"] == "un" and inner["op"] in ("++", "--"):
                lhs = lvalue(inner["e"], ctx)
                return [{"s": "set", "lhs": lhs, "op": "+=" if inner["op"] == "++" else "-=", "e": {"num": "1"}}]
            ir, _ = lx(inner, ctx)
            if "require" in ir:
                return [{"s": "require_target", "e": ir["require"]}]
            return [{"s": "do", "e": ir}]
        if k == "let":
            out = []
            for d in s["decls"]:
                n = d["n"]
                init = rewrite_condaccess(d["e"]) if d["e"] else None
                t = DECL_TYPES.get(s["t"], s["t"])
                if init is not None and is_attack_expr(init, ctx):
                    st, executed = attack_chain(init, ctx)
                    ctx.locals[n] = "Attack"
                    if executed:
                        st["bind"] = n
                        out.append(st)
                    else:
                        st["bind"] = n
                        ctx.pending_attacks[n] = st
                    continue
                if init is not None and init["k"] == "call" and A.call_key(init, L) == "CardCmd.PreviewCardPileAdd":
                    init = init["args"][0]["e"]
                if init is not None and (contains_presentation(init, L) or s["t"] in ("float",) and init["k"] == "lit"):
                    try:
                        ir, it = lx(init, ctx)
                    except Presentation as p:
                        ctx.locals[n] = t
                        ctx.dead.add(n)
                        ctx.ignored.append(p.key)
                        continue
                    if s["t"] == "float":
                        ctx.locals[n] = t
                        ctx.dead.add(n)
                        ctx.ignored.append("float 局部（表现参数）")
                        continue
                ir, it = lx(init, ctx) if init is not None else ({"null": True}, t)
                ctx.locals[n] = t if t not in ("var", None) and t in DECL_TYPES.values() else (it if s["t"] == "var" else DECL_TYPES.get(s["t"], it))
                out.append({"s": "let", "n": n, "e": ir})
            return out
        if k == "if":
            try:
                c, _ = lx(rewrite_condaccess(s["c"]), ctx)
            except Presentation as p:
                then = lift_block(s["then"], ctx)
                els = lift_block(s.get("else") or [], ctx)
                if all(x.get("s") == "return" for x in then + els):
                    ctx.ignored.append(p.key)
                    return []
                raise Unsup("表现调用嵌入逻辑", p.key)
            then = lift_block(s["then"], ctx)
            els = lift_block(s.get("else") or [], ctx)
            if not then and not els:
                ctx.ignored.append("if（分支只有表现）")
                return []
            st = {"s": "if", "c": c, "then": then}
            if els:
                st["else"] = els
            return [st]
        if k == "foreach":
            coll, ct = lx(rewrite_condaccess(s["coll"]), ctx)
            t = DECL_TYPES.get(s["t"], elem_type(ct) if s["t"] == "var" else s["t"])
            ctx.locals[s["v"]] = t
            body = lift_block(s["body"], ctx)
            if not body:
                ctx.ignored.append("foreach（循环体只有表现）")
                return []
            return [{"s": "foreach", "v": s["v"], "coll": coll, "body": body}]
        if k == "for":
            init = s.get("init") or []
            cond = s.get("cond")
            if cond and cond["k"] == "bin" and cond["l"].get("k") == "cast":
                cond = dict(cond, l=cond["l"]["e"])
            incr = s.get("incr") or []
            if len(init) == 1 and cond and cond["k"] == "bin" and cond["op"] == "<" and cond["l"].get("k") == "id" \
                    and cond["l"]["n"] == init[0]["n"] and len(incr) == 1 and incr[0]["k"] == "un" and incr[0]["op"] == "++":
                v = init[0]["n"]
                ctx.locals[v] = "Num"
                frm, _ = lx(init[0]["e"], ctx)
                to, _ = lx(cond["r"], ctx)
                body = lift_block(s["body"], ctx)
                return [{"s": "repeat", "v": v, "from": frm, "to": to, "body": body}]
            raise Unsup("for 循环形式", "")
        if k in ("while", "do"):
            c, _ = lx(rewrite_condaccess(s["c"]), ctx)
            body = lift_block(s["body"], ctx)
            return [{"s": "while", "c": c, "body": body, "do": k == "do"}]
        if k == "return":
            if s.get("e") is not None:
                ir, _ = lx(rewrite_condaccess(s["e"]), ctx)
                return [{"s": "return", "e": ir}]
            return [{"s": "return"}]
        if k == "block":
            return lift_block(s["body"], ctx)
        if k == "break":
            return [{"s": "break"}]
        if k == "continue":
            return [{"s": "continue"}]
        if k == "empty":
            return []
        if k == "throw":
            raise Unsup("throw 语句", "")
        if k == "switch":
            raise Unsup("switch 语句", "")
        if k == "try":
            raise Unsup("try 语句", "")
        raise Unsup("语法:" + s.get("syn", k), "")
    except Presentation as p:
        if k in ("expr", "let"):
            # 顶层是游戏逻辑调用、只是参数里用到了表现值（如 Debt 的 Mathf.Min 结果传给 PlayerCmd.LoseGold）时，
            # 不能整句丢掉——记为失败，否则会静默生成一个空实现
            tops = [s.get("e")] if k == "expr" else [d.get("e") for d in s.get("decls", [])]
            for top in tops:
                while isinstance(top, dict) and top.get("k") == "await":
                    top = top.get("e")
                if isinstance(top, dict) and top.get("k") == "call":
                    try:
                        key = A.call_key(top, ctx.locals)
                    except Exception:
                        key = "?"
                    if not is_presentation_key(key, top) and key.split(".")[-1] not in ("Execute",):
                        raise Unsup("表现调用嵌入逻辑", f"{p.key} → {key}")
            ctx.ignored.append(p.key)
            return []
        raise Unsup("表现调用嵌入逻辑", p.key)


def lift_method(cls, method, entity="Card"):
    ctx = Ctx(cls, method, entity)
    issues = []
    body = []
    for s in method.get("body") or []:
        try:
            body.extend(lift_stmt(s, ctx))
        except Unsup as u:
            issues.append({"where": method["name"], "cat": u.cat, "detail": u.detail, "line": s.get("line")})
            body.append({"s": "unsupported", "cat": u.cat, "detail": u.detail})
        except (KeyError, TypeError, IndexError, AttributeError) as x:
            # 提升器自身没覆盖到的形态（不是语法错误）：同样记失败，类别单列
            issues.append({"where": method["name"], "cat": "提升器未覆盖", "detail": type(x).__name__, "line": s.get("line")})
            body.append({"s": "unsupported", "cat": "提升器未覆盖", "detail": type(x).__name__})
    for n in ctx.pending_attacks:
        issues.append({"where": method["name"], "cat": "攻击命令", "detail": f"{n} 未 Execute"})
    return body, issues, ctx


# ---------------------------------------------------------------- 卡牌元数据、变量、升级


def lift_vars(cls, issues):
    p = A.find_prop(cls, "CanonicalVars")
    if not p:
        return []
    e = p.get("expr")
    items = None
    if e and e["k"] == "new":
        if e.get("init"):
            items = e["init"]
        elif e["args"]:
            a = e["args"][0]["e"]
            if a["k"] == "array":
                items = a.get("items") or []
            else:
                items = [a]
    if items is None:
        issues.append({"where": "CanonicalVars", "cat": "变量声明形式", "detail": ""})
        return []
    out = []
    for it in items:
        mult = None
        cur = it
        if cur["k"] == "call" and cur["f"]["k"] == "mem" and cur["f"]["n"] == "WithMultiplier":
            mult = cur["args"][0]["e"]
            cur = cur["f"]["e"]
        if cur["k"] == "call" and cur["f"]["k"] == "mem" and cur["f"]["n"] in ("FromOsty",):
            cur = cur["f"]["e"]
        if cur["k"] != "new":
            issues.append({"where": "CanonicalVars", "cat": "变量声明形式", "detail": A.render(cur)[:50]})
            continue
        t = cur["t"]
        m = re.match(r"^(\w+?)(?:<(\w+)>)?$", t)
        kind, targ = m.group(1), m.group(2)
        args = cur["args"]
        name = None
        vals = []
        props = None
        for a in args:
            x = a["e"]
            if x["k"] == "lit" and x["lt"] == "String":
                name = x["v"]
            elif x["k"] == "lit" and x["lt"] == "Numeric":
                vals.append(num_str(x["v"]))
            elif x["k"] == "un" and x["op"] == "-" and x["e"]["k"] == "lit":
                vals.append("-" + num_str(x["e"]["v"]))
            elif x["k"] in ("bin", "mem") and "ValueProp" in A.render(x):
                props = A.render(x).replace("ValueProp.", "").replace("(", "").replace(")", "")
            elif x["k"] == "mem" and x["e"].get("k") == "id" and x["e"]["n"] in ENUM_TYPES:
                vals.append(A.render(x))
            else:
                vals.append("?" + A.render(x)[:30])
        if name is None:
            if kind == "PowerVar":
                name = targ
            elif kind == "DynamicVar":
                name = "?"
            else:
                name = kind[:-3] if kind.endswith("Var") else kind
        v = {"name": name, "kind": kind, "base": vals[0] if vals else None}
        if targ:
            v["power"] = targ
        if props:
            v["props"] = props
        if mult is not None:
            c = Ctx(cls, {"params": [], "name": "CanonicalVars"})
            try:
                v["mult"] = lift_lambda(rewrite_condaccess(mult), c, ["Card", "Creature"])
                # 第一个参数是牌，第二个是目标
                v["mult_params"] = mult["ps"]
            except (Unsup, Presentation) as u:
                issues.append({"where": "CanonicalVars", "cat": getattr(u, "cat", "表现调用嵌入逻辑"), "detail": getattr(u, "detail", "")})
        out.append(v)
    return out


def lift_upgrade(cls, vars_, issues):
    m = A.find_method(cls, "OnUpgrade")
    if not m:
        return []
    out = []
    for s in m.get("body") or []:
        ok = False
        if s["k"] == "expr" and s["e"]["k"] == "call":
            c = s["e"]
            f = c["f"]
            r = A.render(c)
            mm = re.match(r"^base\.DynamicVars(?:\.(\w+)|\[\"(\w+)\"\])\.UpgradeValueBy\((-?[\d.]+)\)$", r)
            if mm:
                out.append({"op": "var", "name": lift_var_name(mm.group(1) or mm.group(2)), "delta": num_str(mm.group(3))})
                ok = True
            mm = re.match(r"^base\.EnergyCost\.UpgradeBy\(\(?(-?[\d.]+)\)?\)$", r)
            if mm:
                out.append({"op": "cost", "delta": num_str(mm.group(1))})
                ok = True
            mm = re.match(r"^(?:base\.)?(AddKeyword|RemoveKeyword)\(CardKeyword\.(\w+)\)$", r)
            if mm:
                out.append({"op": "keyword_" + ("add" if mm.group(1) == "AddKeyword" else "remove"), "kw": mm.group(2)})
                ok = True
            mm = re.match(r"^base\.DynamicVars(?:\.(\w+)|\[\"(\w+)\"\])\.UpgradeValueBy\(\(-([\d.]+)\)\)$", r)
            if not ok and mm:
                out.append({"op": "var", "name": lift_var_name(mm.group(1) or mm.group(2)), "delta": "-" + num_str(mm.group(3))})
                ok = True
        if not ok:
            issues.append({"where": "OnUpgrade", "cat": "升级语句形式", "detail": A.render(s.get("e"))[:60] if s.get("e") else s["k"]})
            out.append({"op": "unsupported"})
    return out


def prop_value(cls, name):
    p = A.find_prop(cls, name)
    if not p:
        return None
    e = p.get("expr")
    if e is None and isinstance(p.get("get"), list) and len(p["get"]) == 1 and p["get"][0]["k"] == "return":
        e = p["get"][0]["e"]
    return e


def lift_meta(cls, issues):
    ct = cls["ctors"][0] if cls["ctors"] else None
    meta = {}
    if not ct or ct.get("init") != "base":
        issues.append({"where": "ctor", "cat": "构造函数形式", "detail": ""})
        return meta
    a = ct["args"]

    def ev(x):
        if x["k"] == "lit":
            return int(x["v"]) if x["lt"] == "Numeric" else x["v"]
        if x["k"] == "un" and x["op"] == "-":
            return -int(x["e"]["v"])
        if x["k"] == "mem":
            return x["n"]
        return "?"

    meta["cost"] = ev(a[0]["e"])
    meta["type"] = ev(a[1]["e"])
    meta["rarity"] = ev(a[2]["e"])
    meta["target"] = ev(a[3]["e"])
    for pn, key in (("HasEnergyCostX", "x_cost"), ("HasStarCostX", "x_star"), ("CanonicalStarCost", "star_cost"),
                    ("MaxUpgradeLevel", "max_upgrade")):
        e = prop_value(cls, pn)
        if e is not None:
            if e["k"] == "lit":
                meta[key] = (e["v"] == "true") if e["lt"] in ("True", "False") else int(e["v"])
            elif e["k"] == "un" and e["op"] == "-" and e["e"]["k"] == "lit":
                meta[key] = -int(e["e"]["v"])
            else:
                meta[key] = "?" + A.render(e)[:30]
    kws = []
    e = prop_value(cls, "CanonicalKeywords")
    if e is not None:
        for n in A.walk(e):
            if n.get("k") == "mem" and n["e"].get("k") == "id" and n["e"]["n"] == "CardKeyword":
                kws.append(n["n"])
    meta["keywords"] = kws
    tags = []
    e = prop_value(cls, "CanonicalTags")
    if e is not None:
        for n in A.walk(e):
            if n.get("k") == "mem" and n["e"].get("k") == "id" and n["e"]["n"] == "CardTag":
                tags.append(n["n"])
    meta["tags"] = tags
    return meta


CARD_HOOKS_IGNORED = {"OnEnqueuePlayVfx", "GetPortraitFilename", "GetPortraitPath", "GetVfxNode", "SpawnVfx",
                      "AddExtraArgsToDescription", "GetResultLocationForCardPlay"}


LIFTED_CARD_HOOKS = ("OnTurnEndInHand",)


def lift_card(cls, pool):
    issues = []
    card = {"id": cls["name"], "pool": pool}
    card["meta"] = lift_meta(cls, issues)
    card["vars"] = lift_vars(cls, issues)
    card["upgrade"] = lift_upgrade(cls, card["vars"], issues)
    m = A.find_method(cls, "OnPlay")
    vocab = []
    ignored = []
    if m:
        body, iss, ctx = lift_method(cls, m)
        card["on_play"] = body
        issues.extend(iss)
        vocab.extend(ctx.vocab)
        ignored.extend(ctx.ignored)
    else:
        card["on_play"] = None
    # 变量里的乘数 lambda 也计入词汇
    for v in card["vars"]:
        if v.get("mult"):
            for n in A.walk(v["mult"]):
                if "read" in n:
                    vocab.append(("read", f"{n['on']}.{n['read']}"))
                if "api" in n:
                    vocab.append(("api", n["api"]))
    card["other_methods"] = [x["name"] for x in cls["methods"] if x["name"] not in ("OnPlay", "OnUpgrade")]
    # 牌的其它钩子（目前只提升 OnTurnEndInHand；问题单独记，不影响 OnPlay 的结构完整率）
    card["hooks"] = {}
    for hk in LIFTED_CARD_HOOKS:
        hm = A.find_method(cls, hk)
        if hm:
            hbody, hiss, _ = lift_method(cls, hm)
            card["hooks"][hk] = {"body": hbody, "issues": hiss}
    card["issues"] = issues
    card["vocab"] = sorted(set(f"{a}:{b}" for a, b in vocab))
    card["ignored"] = sorted(set(ignored))
    return card


def lift_potion(cls):
    """药水：变量 + OnUse(choiceContext, target)。没有升级。"""
    issues = []
    pot = {"id": cls["name"], "vars": lift_vars(cls, issues), "upgrade": [], "pool": "Potion"}
    m = A.find_method(cls, "OnUse")
    if m:
        body, iss, ctx = lift_method(cls, m, entity="Potion")
        pot["on_play"] = body
        issues.extend(iss)
        pot["vocab"] = sorted(set(f"{a}:{b}" for a, b in ctx.vocab))
    else:
        pot["on_play"] = None
        pot["vocab"] = []
    pot["issues"] = issues
    return pot
