"""M2：IR → Rust 代码生成（OnPlay）。

生成代码只调用内核命令层和 harness/src/rt.rs 的适配层，写法贴近 sts2-content/src/cards/ironclad.rs。
不能生成的牌记原因（生成器不支持的 IR 形态），不输出代码。

用法：python3 gen.py <ir/cards.json> <api_map.tsv> <输出 .rs> --pool Ironclad [--report 输出 json]
"""
import json
import re
import sys

import vocab

POWER_TARGET_LIST = {"creatures"}


class GenUnsup(Exception):
    def __init__(self, cat, detail=""):
        super().__init__(f"{cat}: {detail}")
        self.cat = cat
        self.detail = detail


def snake(n):
    s = re.sub(r"(?<!^)(?=[A-Z])", "_", n).lower()
    return re.sub(r"[^a-z0-9_]", "_", s)


def rust_int(numstr):
    f = float(numstr)
    if f != int(f):
        raise GenUnsup("非整数常量", numstr)
    return int(f)


class CardGen:
    def __init__(self, card, hook=None):
        self.card = card
        self.hook = hook
        self.potion = hook == "Potion"
        self.self_code = "this" if hook else "ctx.card"
        self.vars = {v["name"]: v for v in card["vars"]}
        self.deltas = {}
        for u in card["upgrade"]:
            if u["op"] == "var":
                self.deltas[u["name"]] = self.deltas.get(u["name"], 0) + rust_int(u["delta"])
        self.locals = {}  # name -> type
        self.sel_points = []  # (step, binding, kind, continuation stmts list-of-lists)
        self.uses_target = False
        self.power_targets = {}
        self.used_vars = set()
        self.mut_locals = set()
        self.tmp = 0

    # ------------------------------------------------------------ 变量
    def var_value(self, name):
        v = self.vars.get(name)
        if v is None:
            raise GenUnsup("未声明的变量", name)
        if v["kind"].startswith("Calculated"):
            raise GenUnsup("计算变量当普通值用", name)
        if v["base"] is None or v["base"].startswith("?"):
            raise GenUnsup("变量基础值不是常量", name)
        self.used_vars.add(name)
        return f"v_{snake(name)}"

    def var_decls(self):
        out = []
        for i, name in enumerate(sorted(self.used_vars)):
            v = self.vars[name]
            base = rust_int(v["base"])
            delta = self.deltas.get(name, 0)
            if self.potion:
                out.append(f"let v_{snake(name)} = rt::d({base});")
            else:
                out.append(f"let v_{snake(name)} = rt::up_at(CardId::{self.card['id']}, {i}, {base}, {delta}, lvl);")
        self.n_slots = len(self.used_vars)
        return out

    def var_props(self, name):
        v = self.vars.get(name)
        props = (v or {}).get("props") or "Move"
        parts = [p.strip() for p in props.split("|")]
        return " | ".join(f"ValueProp::{snake(p).upper()}" for p in parts)

    def calc(self, name, target_code):
        """CalculatedVar.Calculate(target) = 基数变量 + 增量变量 × 乘数(card, target)。"""
        v = self.vars.get(name)
        if not v or not v.get("mult"):
            raise GenUnsup("计算变量没有乘数", name)
        base_name = "CalculationBase"
        extra_name = "CalculationExtra" if "CalculationExtra" in self.vars else "ExtraDamage"
        if base_name not in self.vars or extra_name not in self.vars:
            raise GenUnsup("计算变量缺基数/增量", name)
        lam = v["mult"]
        ps = lam["lambda"]
        saved = dict(self.locals)
        self.locals[ps[0]] = ("self_card", None)
        if len(ps) > 1:
            self.locals[ps[1]] = ("creature", target_code)
        try:
            m, t = self.ex(lam["body"])
        finally:
            self.locals = saved
        m = self.as_dec(m, t)
        b = self.var_value(base_name)
        e = self.var_value(extra_name)
        return f"{b}.checked_add({e}.checked_mul({m})?)?", "dec"

    # ------------------------------------------------------------ 表达式
    def as_dec(self, code, t):
        if t == "dec":
            return code
        raise GenUnsup("期望数值", t)

    def as_i32(self, code, t):
        if t == "dec":
            return f"rt::to_i32({code})?"
        raise GenUnsup("期望整数", t)

    def creature(self, e):
        c, t = self.ex(e)
        if t != "creature":
            raise GenUnsup("期望生物", t)
        return c

    def ex(self, e):
        if "num" in e:
            return f"rt::d({rust_int(e['num'])})", "dec"
        if "bool" in e:
            return ("true" if e["bool"] else "false"), "bool"
        if "var" in e:
            return self.var_value(e["var"]), "dec"
        if "calc" in e:
            tgt = self.creature(e["target"]) if e.get("target") and "null" not in e["target"] else "None"
            return self.calc(e["calc"], tgt)
        if "upgraded" in e:
            return "upg", "bool"
        if "ctx" in e:
            k = e["ctx"]
            if k == "target":
                self.uses_target = True
                return "target", "creature"
            if k == "owner":
                return "owner", "creature"
            if k == "self":
                if self.potion:
                    return "()", "potion"
                return self.self_code, "card"
            if k == "card_play" and self.hook:
                raise GenUnsup("钩子里引用 cardPlay", "")
            return k, k
        if "param" in e:
            if self.potion and e["param"] == "target":
                return "rt::potion_target(target)?", "creature"
            raise GenUnsup("参数", e["param"])
        if "varref" in e and self.potion:
            return e["varref"], "varref"
        if "local" in e:
            n = e["local"]
            if n not in self.locals:
                raise GenUnsup("未知局部", n)
            t, code = self.locals[n]
            if t == "self_card":
                return self.self_code, "card"
            if t == "creature" and code is not None:
                return code, "creature"
            return (code or n), t
        if "enum" in e:
            ty, val = e["enum"].split(".")
            if ty == "PileType":
                return f"PileType::{val}", "pile_type"
            if ty == "CardType":
                return f"CardType::{val}", "card_type"
            if ty == "CardPilePosition":
                return f"CardPilePosition::{val}", "pos"
            if ty == "ValueProp":
                return f"ValueProp::{snake(val).upper()}", "props"
            raise GenUnsup("枚举", e["enum"])
        if "pile" in e:
            return f"PileType::{e['pile']}", "pile"
        if "varprops" in e:
            return self.var_props(e["varprops"]), "props"
        if "static" in e:
            if e["static"] == "CardPile.MaxCardsInHand":
                return "rt::len(card_pile::MAX_CARDS_IN_HAND)", "dec"
            raise GenUnsup("静态成员", e["static"])
        if "bin" in e:
            return self.binop(e)
        if "not" in e:
            c, t = self.ex(e["not"])
            if t != "bool":
                raise GenUnsup("非布尔取反", t)
            return f"!({c})", "bool"
        if "neg" in e:
            c, t = self.ex(e["neg"])
            return f"{self.as_dec(c, t)}.checked_neg()?", "dec"
        if "cond" in e:
            c, ct = self.ex(e["cond"])
            a, at = self.ex(e["t"])
            b, bt = self.ex(e["f"])
            if ct != "bool" or at != bt:
                raise GenUnsup("条件表达式类型", f"{ct}/{at}/{bt}")
            return f"(if {c} {{ {a} }} else {{ {b} }})", at
        if "cast" in e:
            c, t = self.ex(e["e"])
            if e["cast"] == "int" and t == "dec":
                return f"{c}.trunc()", "dec"
            return c, t
        if "read" in e:
            return self.read(e)
        if "linq" in e:
            return self.linq(e)
        if "api" in e:
            return self.api_expr(e)
        if "rng" in e:
            if e["rng"] == "NextItem" and e.get("stream"):
                src, st = self.ex(e["args"][0]["e"])
                if st != "cards":
                    raise GenUnsup("随机取物的集合类型", st)
                return f"rt::rng_next_item(state, RunRngType::{e['stream']}, &{src})", "ocard"
            raise GenUnsup("随机", e["rng"])
        if "let_in" in e:
            for name, val in e["let_in"]:
                c, t = self.ex(val)
                self.locals[name] = (t, c)
            return self.ex(e["e"])
        if "null" in e:
            return "None", "null"
        if "list" in e and e["list"] == []:
            return "rt::Cards::new()", "cards"
        raise GenUnsup("IR 表达式", next(iter(e)))

    def binop(self, e):
        op = e["bin"]
        if op == "??" and e["l"].get("api") in ("Creature.GetPowerAmount", "Card.GetPowerAmount") and e["r"].get("num") == "0":
            return self.ex(e["l"])
        if op == "??":
            # GetPower<T>()?.Amount ?? 0
            l = e["l"]
            if l.get("read") == "Amount" and l["of"].get("api") == "Creature.GetPower":
                g = l["of"]
                who = self.creature(g["recv"])
                return f"rt::power_amount(state, {who}, PowerId::{g['targs'][0]})", "dec"
            if e["r"].get("num") == "0" and l.get("nullsafe"):
                # target?.X ?? 0：生成代码里目标总是确定的（计算变量的目标为 None 时上面就拒绝了）
                c, t = self.ex(dict(l, nullsafe=False))
                return c, t
            raise GenUnsup("?? 运算", "")
        l, lt = self.ex(e["l"])
        r, rt_ = self.ex(e["r"])
        if op in ("&&", "||"):
            if lt != "bool" or rt_ != "bool":
                raise GenUnsup("逻辑运算类型", f"{lt}/{rt_}")
            return f"({l} {op} {r})", "bool"
        if op in ("==", "!=") and (rt_ == "null" or lt == "null"):
            val, vt = (l, lt) if rt_ == "null" else (r, rt_)
            if vt in ("ocard", "power"):
                return (f"{val}.is_some()" if op == "!=" else f"{val}.is_none()"), "bool"
            if vt in ("card", "creature"):
                return ("true" if op == "!=" else "false"), "bool"
            if vt == "combat":
                return ("true" if op == "!=" else "false"), "bool"
            raise GenUnsup("与 null 比较", vt)
        if op in ("==", "!=", "<", ">", "<=", ">="):
            if lt == rt_ and lt in ("dec", "card_type", "creature", "card"):
                return f"({l} {op} {r})", "bool"
            raise GenUnsup("比较类型", f"{lt}/{rt_}")
        if op in ("+", "-", "*", "/"):
            fn = {"+": "checked_add", "-": "checked_sub", "*": "checked_mul", "/": "checked_div"}[op]
            return f"{self.as_dec(l, lt)}.{fn}({self.as_dec(r, rt_)})?", "dec"
        if op == "|" and lt == rt_ == "props":
            return f"{l} | {r}", "props"
        raise GenUnsup("运算符", op)

    def read(self, e):
        n = e["read"]
        of = e["of"]
        on = e.get("on")
        if on == "?" and n in ("Type", "IsUpgradable", "EnergyCost", "Rarity"):
            try:
                _, ot = self.ex(of)
            except GenUnsup:
                ot = None
            if ot in ("card", "cardid", "ocard"):
                on = "Card"
        if n == "Cards" and "pile" in of:
            ow = of.get("owner")
            if ow is not None and ow.get("read") == "Player" and ow.get("on") == "Creature":
                pc, _ = self.ex(ow)
                return f"{{ let _ = {pc}; rt::pile_cards(state, PileType::{of['pile']}) }}", "cards"
            if ow is not None and ow.get("ctx") != "player" and not (ow.get("read") == "Owner" and ow["of"].get("local") and self.locals.get(ow["of"]["local"], ("",))[0] == "self_card") and not (ow.get("read") == "Owner" and ow["of"].get("ctx") == "self"):
                raise GenUnsup("别人的牌堆", json.dumps(ow)[:60])
            return f"rt::pile_cards(state, PileType::{of['pile']})", "cards"
        if n == "Cards" and of.get("local"):
            c, t = self.ex(of)
            if t == "pile":
                return f"rt::pile_cards(state, {c})", "cards"
        if n == "HittableEnemies" and (of.get("ctx") == "combat" or on == "Combat"):
            return "rt::hittable_enemies(state, content)?", "creatures"
        if n == "Count" and on in ("CardList", "CreatureList"):
            c, t = self.ex(of)
            return f"rt::len({c}.len())", "dec"
        if n == "Owner" and of.get("local") and self.locals.get(of["local"], ("",))[0] == "self_card":
            return "player", "player"
        if n == "Creature" and on == "Player":
            return "owner", "creature"
        if n == "Creature" and of.get("read") == "Owner" and of["of"].get("ctx") == "self":
            return "owner", "creature"
        if on == "Result" and of.get("local") and self.locals.get(of["local"], ("",))[0] == "result":
            fld = {"TotalDamage": "(r.blocked_damage + r.unblocked_damage)", "OverkillDamage": "r.overkill_damage",
                   "UnblockedDamage": "r.unblocked_damage", "BlockedDamage": "r.blocked_damage",
                   "IntendedHpLoss": "r.intended_hp_loss"}.get(n)
            if fld:
                return f"rt::d({fld})", "dec"
            if n == "WasTargetKilled":
                return "r.was_target_killed", "bool"
        if n == "Gold" and on == "Player":
            return "rt::d(state.player.gold)", "dec"
        if n == "Energy" and on == "PlayerCombat":
            return "rt::d(state.player.energy)", "dec"
        if n == "Length" and on == "CardList":
            c, t = self.ex(of)
            self.need(t, "cards")
            return f"rt::len({c}.len())", "dec"
        if n in ("BaseValue", "Props") and on == "Var" and of.get("local"):
            t, code = self.locals.get(of["local"], ("?", None))
            if t == "varref":
                return (self.var_value(code), "dec") if n == "BaseValue" else (self.var_props(code), "props")
        if n == "Player" and on == "Creature":
            c = self.creature(of)
            return f"rt::player_of(state, {c})?", "player"
        if n == "AllCards" and on == "PlayerCombat":
            return "rt::all_combat_cards(state)", "cards"
        if n == "Cards" and on == "Pile" and of.get("read") in ("ExhaustPile", "DrawPile", "DiscardPile", "Hand", "PlayPile") \
                and of["of"].get("read") == "PlayerCombatState" and of["of"]["of"].get("ctx") == "player":
            pt = {"ExhaustPile": "Exhaust", "DrawPile": "Draw", "DiscardPile": "Discard", "Hand": "Hand", "PlayPile": "Play"}[of["read"]]
            return f"rt::pile_cards(state, PileType::{pt})", "cards"
        if n == "IsOstyAlive" and on == "Player":
            return "!rt::osty_missing(state)", "bool"
        if n == "IsOstyMissing" and on == "Player":
            return "rt::osty_missing(state)", "bool"
        if n == "Osty" and on == "Player":
            return "rt::osty(state)?", "creature"
        if n == "Stars" and on in ("PlayerCombat", "Player", "PlayerCombatState"):
            return "rt::d(state.player.stars)", "dec"
        if n == "Count" and on == "OrbList":
            return "rt::len(state.player.orbs.len())", "dec"
        if n == "Capacity" and on in ("OrbQueue", "?"):
            return "rt::d(state.player.orb_capacity)", "dec"
        if n in ("MaxHp", "CurrentHp") and on == "Creature":
            fld = "max_hp" if n == "MaxHp" else "current_hp"
            return f"rt::d(state.creature({self.creature(of)}).map_or(0, |c| c.{fld}))", "dec"
        if n == "Block" and on == "Creature":
            return f"rt::block_of(state, {self.creature(of)})", "dec"
        if n == "IsAlive" and on == "Creature":
            return f"rt::is_alive(state, {self.creature(of)})", "bool"
        if n == "Type" and on == "Card":
            c, t = self.ex(of)
            if t == "card":
                return f"rt::card_type(state, content, {c})?", "card_type"
            if t == "cardid":
                return f"generated_card_meta({c}).card_type", "card_type"
            if t == "ocard":
                return f"rt::card_type(state, content, {c}.unwrap_or(CardHandle(0)))?", "card_type"
        if n == "IsUpgradable" and on == "Card":
            c, t = self.ex(of)
            return f"rt::is_upgradable(state, content, {c})?", "bool"
        if n == "CostsX" and on == "EnergyCost" and of.get("read") == "EnergyCost":
            c, t = self.ex(of["of"])
            return f"rt::costs_x(state, content, {c})?", "bool"
        if n == "EnergyCost" and on == "Card":
            c, t = self.ex(of)
            return c, "energy_cost"
        raise GenUnsup("成员读取", f"{on}.{n}")

    def lambda_pred(self, lam, elem_type, elem_code):
        p = lam["lambda"][0]
        saved = dict(self.locals)
        self.locals[p] = (elem_type, elem_code)
        try:
            c, t = self.ex(lam["body"])
        finally:
            self.locals = saved
        if t != "bool":
            raise GenUnsup("谓词不是布尔", t)
        return c

    def linq(self, e):
        op = e["linq"]
        if op == "Count" and e.get("src", {}).get("api") == "CardPile.GetCards":
            pile = e["src"]["args"][1]["e"]["enum"].split(".")[1]
            return f"rt::len(state.player.{pile.lower()}.len())", "dec"
        if op == "Any" and e["src"].get("linq") == "OfType" and e["src"]["src"].get("read") == "Entries":
            return self.history(e, "any")
        if op == "Count" and e["src"].get("linq") == "OfType" and e["src"]["src"].get("read") == "Entries":
            return self.history(e, "count")
        if op == "All" and e["src"].get("read") == "Powers":
            fn = e["args"][0]["e"]
            if fn["body"].get("api") == "Power.ShouldOwnerDeathTriggerFatal":
                who = self.creature(e["src"]["of"])
                return f"hooks::should_owner_death_trigger_fatal(state, content, {who})?", "bool"
        if op == "Any" and e["src"].get("linq") == "SelectMany":
            inner = e["src"]
            if inner["src"].get("read") == "Results" and inner["src"]["of"].get("local"):
                src, st = self.ex(inner["src"]["of"])
            else:
                src, st = self.ex(inner["src"])
            if st == "results":
                fn = e["args"][0]["e"]
                if fn["body"].get("read") == "WasTargetKilled":
                    return f"{src}.iter().any(|r| r.was_target_killed)", "bool"
        if op == "Where":
            fn = e.get("fn") or e["args"][0]["e"]
            src = e["src"]
            if src.get("api") == "CardPool.GetUnlockedCards":
                pred = self.lambda_pred(fn, "cardid", "id")
                return f"|id: CardId| {pred}", "pool_pred"
            s, st = self.ex(src)
            if st == "cards":
                pred = self.lambda_pred(fn, "card", "c")
                return f"{{ let mut o = rt::Cards::new(); for c in {s} {{ if {pred} {{ o.push(c); }} }} o }}", "cards"
            raise GenUnsup("Where 的集合类型", st)
        if op == "Count" and e.get("src", {}).get("read") == "CardPlaysFinished":
            # 模式级适配：内核在出牌结束、AfterCardPlayed 之前计数（engine.rs record_card_played）
            if not e.get("args"):
                return "rt::d(state.player.counters.cards_played_this_combat)", "dec"
            body = json.dumps(e["args"][0]["e"].get("body"))
            if "HappenedThisTurn" in body and '"Player"' in body:
                for ty, fld in (("CardType.Attack", "attack_cards_played_this_turn"), ("CardType.Skill", "skill_cards_played_this_turn")):
                    if ty in body and body.count("CardType.") == 1:
                        return f"rt::d(state.player.counters.{fld})", "dec"
            raise GenUnsup("战斗历史查询", "CardPlaysFinished")
        if e.get("src", {}).get("read") in ("CardPlaysFinished", "Entries"):
            raise GenUnsup("战斗历史查询", e["src"]["read"])
        if op in ("Count", "Any") and e.get("src", {}).get("read") != "AllCards" and not (op == "Any" and e["src"].get("linq")):
            try:
                cs_, cst = self.ex(e["src"])
            except GenUnsup:
                cst = None
            if cst == "cards":
                if e.get("args"):
                    pred = self.lambda_pred(e["args"][0]["e"], "card", "c")
                    if op == "Count":
                        return f"{{ let mut n = 0; for c in {cs_}.clone() {{ if {pred} {{ n += 1; }} }} rt::d(n) }}", "dec"
                    return f"{{ let mut any = false; for c in {cs_}.clone() {{ if {pred} {{ any = true; }} }} any }}", "bool"
                if op == "Count":
                    return f"rt::len({cs_}.len())", "dec"
                return f"!{cs_}.is_empty()", "bool"
        if op == "Sum" and e["src"].get("linq") == "SelectMany" and e["src"]["src"].get("read") == "Results" and e.get("args"):
            src, st = self.ex(e["src"]["src"]["of"])
            if st != "results":
                raise GenUnsup("Sum 的集合类型", st)
            lam = e["args"][0]["e"]
            saved = dict(self.locals)
            self.locals[lam["lambda"][0]] = ("result", "r")
            try:
                body, bt = self.ex(lam["body"])
            finally:
                self.locals = saved
            return f"{{ let mut acc = Dec::ZERO; for r in {src}.iter() {{ acc = acc.checked_add({self.as_dec(body, bt)})?; }} acc }}", "dec"
        if op == "Count" and e.get("args") and e["src"].get("read") == "AllCards":
            fn = e["args"][0]["e"]
            pred = self.lambda_pred(fn, "card", "c")
            return f"{{ let mut n = 0; for c in rt::all_combat_cards(state) {{ if {pred} {{ n += 1; }} }} rt::d(n) }}", "dec"
        if op == "Contains" and e["src"].get("read") == "Keywords":
            c, t = self.ex(e["src"]["of"])
            self.need(t, "card")
            kw = e["args"][0]["e"]["enum"].split(".")[1]
            return f"rt::card_has_keyword(state, content, {c}, CardKeywords::{snake(kw).upper()})?", "bool"
        if op == "OfType" and not e.get("args"):
            s_, st = self.ex(e["src"])
            ty = e["targs"][0]
            if st == "cards" and ty in CARD_IDS:
                return f"{{ let mut o = rt::Cards::new(); for c in {s_}.clone() {{ if rt::card_id_is(state, c, CardId::{ty}) {{ o.push(c); }} }} o }}", "cards"
            raise GenUnsup("集合运算", "OfType")
        if op == "Contains" and e["src"].get("read") == "Tags":
            c, t = self.ex(e["src"]["of"])
            tag = e["args"][0]["e"]["enum"].split(".")[1]
            self.need(t, "card")
            return f"rt::card_has_tag(state, {c}, CardTags::{snake(tag).upper()})", "bool"
        if op == "ToList":
            s, st = self.ex(e["src"])
            return s, st
        if op == "FirstOrDefault":
            s, st = self.ex(e["src"])
            if st == "cards":
                return f"{s}.first().copied()", "ocard"
            if st == "sel":
                return s, "sel_first"
            raise GenUnsup("FirstOrDefault 的集合类型", st)
        raise GenUnsup("集合运算", op)

    def history(self, e, mode):
        """战斗历史查询的模式级适配：只认两种条目。"""
        entry = e["src"]["targs"][0]
        fn = e["args"][0]["e"]
        body = json.dumps(fn["body"])
        if entry == "CardExhaustedEntry" and mode == "any" and "HappenedThisTurn" in body and '"Actor"' in body:
            return "rt::history_exhausted_this_turn(state, owner)", "bool"
        if entry == "DamageReceivedEntry" and "UnblockedDamage" in body and '"Receiver"' in body:
            if mode == "any" and "HappenedThisTurn" in body:
                return "rt::history_damage_received_this_turn(state, owner)", "bool"
            if mode == "count" and "HappenedThisTurn" not in body:
                return "rt::history_damage_received_count(state, owner)", "dec"
        raise GenUnsup("战斗历史查询", entry)

    def pos_args(self, e):
        return [a["e"] for a in e["args"] if not a.get("name")]

    def named(self, e, name):
        for a in e["args"]:
            if a.get("name") == name:
                return a["e"]
        return None

    def api_expr(self, e):
        self.check_named(e)
        api = e["api"]
        a = self.pos_args(e)
        if api == "CardSelectCmd.FromHandForUpgrade":
            return "SEL:hand_upgrade", "sel"
        if api in ("CardSelectCmd.FromHand", "CardSelectCmd.FromCombatPile"):
            return "SEL:" + api, "sel"
        if api in ("Math.Min", "Math.Max") and len(a) == 2:
            x, xt = self.ex(a[0])
            y, yt = self.ex(a[1])
            fn = "min" if api.endswith("Min") else "max"
            return f"{self.as_dec(x, xt)}.{fn}({self.as_dec(y, yt)})", "dec"
        if api == "CreatureCmd.GainBlock" and len(a) >= 2 and "varref" in a[1]:
            tgt = self.creature(a[0])
            amt = self.var_value(a[1]["varref"])
            props = self.var_props(a[1]["varref"])
            return f"rt::gain_block(state, content, {tgt}, {amt}, {props}, ctx)?", "dec"
        if api == "CardPileCmd.Draw":
            n, nt = self.ex(a[1])
            return f"rt::draw(state, content, {self.as_i32(n, nt)})?", "cards"
        if api == "Shiv.CreateInHand" and len(a) == 3:
            n, nt = self.ex(a[1])
            return f"rt::shiv_create_in_hand(state, content, {self.as_i32(n, nt)})?", "cards"
        if api == "Combat.GetTeammatesOf":
            # 单人战斗没有队友（游戏：同一侧的其他玩家生物）
            return "rt::Creatures::new()", "creatures"
        if api == "Soul.Create" and len(a) == 3:
            n, nt = self.ex(a[1])
            return f"rt::create_cards(state, content, CardId::Soul, {self.as_i32(n, nt)})?", "cards"
        if api == "MelodyCmd.MelodiesThisTurn":
            return "rt::d(sts2_kernel::commands::melody::melodies_this_turn(state))", "dec"
        if api == "ArrowCmd.CreatureIsImpaledByArrow":
            return f"rt::has_power(state, {self.creature(a[0])}, PowerId::ImpaledPower)", "bool"
        if api == "ArrowCmd.CreatureIsImpaledByPlayersArrow":
            return f"rt::impaled_by(state, {self.creature(a[0])}, owner)", "bool"
        if api == "ArrowCmd.PlayerHasAnyArrows":
            return "sts2_kernel::commands::arrow::player_has_any_arrows(state)", "bool"
        if api == "Osty.CheckMissingWithAnim":
            return "rt::osty_missing(state)", "bool"
        if api == "Card.ResolveEnergyXValue":
            return "rt::resolve_x(content, state, ctx)?", "dec"
        if api == "Card.CreateClone" and e["recv"].get("ctx") == "self":
            return "rt::create_clone(state, ctx.card)?", "card"
        if api == "Creature.HasPower":
            return f"rt::has_power(state, {self.creature(e['recv'])}, PowerId::{e['targs'][0]})", "bool"
        if api in ("Creature.GetPowerAmount", "Card.GetPowerAmount") and e.get("targs"):
            return f"rt::power_amount(state, {self.creature(e['recv'])}, PowerId::{e['targs'][0]})", "dec"
        if api == "Creature.GetPowerAmount":
            return f"rt::power_amount(state, {self.creature(e['recv'])}, PowerId::{e['targs'][0]})", "dec"
        if api == "Combat.CreateCard":
            return f"rt::create_card(state, content, CardId::{e['targs'][0]})?", "card"
        if api in ("CardFactory.GetDistinctForCombat", "CardFactory.GetForCombat"):
            pool = a[1]
            if pool.get("api") == "CardPool.GetUnlockedCards":
                pred = "|_id: CardId| true"
                kind = self.pool_kind(pool)
            else:
                pred, pt = self.ex(pool)
                if pt != "pool_pred":
                    raise GenUnsup("牌池表达式", pt)
                kind = self.pool_kind(pool["src"])
            n, nt = self.ex(a[2])
            stream = a[3].get("rngstream")
            if not stream:
                raise GenUnsup("牌池随机流", "")
            distinct = "true" if api.endswith("Distinct" + "ForCombat") else "false"
            return f"rt::factory_for_combat(state, content, rt::Pool::{kind}, {distinct}, {self.as_i32(n, nt)} as usize, RunRngType::{stream}, {pred})?", "cards"
        if api == "PowerCmd.Apply":
            return self.power_apply(e), "power"
        raise GenUnsup("API", api)

    def pool_kind(self, unlocked):
        """CardPool.GetUnlockedCards 的接收者 → 适配层的牌池种类。"""
        r = unlocked.get("recv", {})
        if r.get("read") == "CardPool" and r.get("of", {}).get("read") == "Character":
            return "Character"
        if r.get("api") == "ModelDb.CardPool":
            k = {"ColorlessCardPool": "Colorless", "FoolCardPool": "Fool"}.get(r["targs"][0])
            if k:
                return k
        raise GenUnsup("牌池", json.dumps(r)[:80])

    def power_apply(self, e):
        a = self.pos_args(e)
        pid = e["targs"][0]
        tgt, tt = self.ex(a[1])
        amt, at = self.ex(a[2])
        amt = self.as_dec(amt, at)
        src_self = a[4].get("ctx") == "self" or (a[4].get("read") == "Card" and a[4]["of"].get("ctx") == "card_play")
        if self.potion and (a[4].get("null") or a[4].get("ctx") == "self"):
            src_self = True
        if a[3].get("ctx") == "owner":
            applier = "Some(owner)"
        elif a[3].get("null"):
            applier = "None"
        else:
            try:
                applier = f"Some({self.creature(a[3])})"
            except GenUnsup:
                raise GenUnsup("PowerCmd.Apply 的施加者/来源", "")
        if not src_self:
            raise GenUnsup("PowerCmd.Apply 的施加者/来源", "")
        csrc = "None" if self.potion else f"Some({self.self_code})"
        if tt == "creature":
            return f"rt::apply_power(state, content, PowerId::{pid}, {tgt}, {amt}, {applier}, {csrc})?"
        if tt == "creatures":
            self.tmp += 1
            return (f"{{ let ts = {tgt}; let a = {amt}; let mut last = None; for t in ts {{ last = rt::apply_power(state, content, "
                    f"PowerId::{pid}, t, a, {applier}, {csrc})?; }} last }}")
        raise GenUnsup("PowerCmd.Apply 的目标类型", tt)

    # ------------------------------------------------------------ 语句
    # 生成器认识的命名参数；出现别的命名参数就拒绝（防止静默丢掉语义参数，如 reduceOnly）
    ALLOWED_NAMED = {
        "CardPileCmd.AutoPlayFromDrawPile": {"forceExhaust"},
        "OrbCmd.EvokeNext": {"dequeue"}, "OrbCmd.EvokeLast": {"dequeue"},
        "EnergyCost.SetThisCombat": {"reduceOnly"}, "EnergyCost.SetThisTurnOrUntilPlayed": {"reduceOnly"},
        "EnergyCost.AddThisCombat": {"reduceOnly"},
    }

    def check_named(self, e):
        api = e.get("api")
        if not api or api.startswith("CardSelectCmd."):
            return
        names = {a["name"] for a in e.get("args", []) if a.get("name")}
        extra = names - self.ALLOWED_NAMED.get(api, set())
        if extra:
            raise GenUnsup("未处理的命名参数", f"{api}({', '.join(sorted(extra))})")

    def stmt_do(self, e, out, ind):
        self.check_named(e)
        if "list_add" in e:
            p = "    " * ind
            lst = e["list_add"].get("local")
            if not lst or self.locals.get(lst, ("",))[0] != "cards":
                raise GenUnsup("列表追加", "")
            c, t = self.ex(e["e"])
            self.need(t, "card")
            self.mut_locals.add(lst)
            out.append(f"{p}{{ let lc = {c}; {lst}.push(lc); }}")
            return
        api = e.get("api")
        a = self.pos_args(e) if api else []
        p = "    " * ind
        if api == "CreatureCmd.GainBlock" and len(a) >= 3 and a[-1].get("null"):
            tgt = self.creature(a[0])
            if "varref" in a[1]:
                amt = self.var_value(a[1]["varref"])
                props = self.var_props(a[1]["varref"])
            else:
                amt, at = self.ex(a[1])
                amt = self.as_dec(amt, at)
                props, pt = self.ex(a[2])
            src = "None" if (self.potion or self.hook) else "Some(ctx.card)"
            out.append(f"{p}let _ = rt::gain_block_ex(state, content, {tgt}, {amt}, {props}, {src}, None)?;")
            return
        if api == "CreatureCmd.GainBlock":
            if self.hook:
                raise GenUnsup("钩子里的 GainBlock", "")
            tgt = self.creature(a[0])
            if "varref" in a[1]:
                amt = self.var_value(a[1]["varref"])
                props = self.var_props(a[1]["varref"])
            else:
                amt, at = self.ex(a[1])
                amt = self.as_dec(amt, at)
                props, pt = self.ex(a[2])
            out.append(f"{p}let _ = rt::gain_block(state, content, {tgt}, {amt}, {props}, ctx)?;")
            return
        if api == "CreatureCmd.Damage":
            # 按 C# 重载解析：Damage(ctx, target, DamageVar|amount+props, [dealer], [cardSource, cardPlay])；
            # 只给 cardSource 时 dealer = cardSource?.Owner.Creature
            tgt = self.creature(a[1])
            if "varref" in a[2]:
                amt = self.var_value(a[2]["varref"])
                props = self.var_props(a[2]["varref"])
                rest = a[3:]
            else:
                amt, at = self.ex(a[2])
                amt = self.as_dec(amt, at)
                props, _ = self.ex(a[3])
                rest = a[4:]
            def kind(x):
                if x.get("null"):
                    return "null"
                if x.get("ctx") == "self":
                    return "card"
                if x.get("ctx") == "card_play":
                    return "play"
                return "creature"
            ks = [kind(x) for x in rest]
            dealer, csrc, play = "None", "None", "None"
            if ks and ks[0] == "creature":
                dealer = f"Some({self.creature(rest[0])})"
                ks2, rest2 = ks[1:], rest[1:]
            else:
                ks2, rest2 = ks, rest
                if ks2 and ks2[0] == "card":
                    dealer = "Some(owner)"
            if ks2:
                if ks2[0] == "card":
                    csrc = f"Some({self.self_code})"
                elif ks2[0] != "null":
                    raise GenUnsup("Damage 的牌来源", ks2[0])
                if len(ks2) > 1:
                    if ks2[1] == "play":
                        if self.hook:
                            raise GenUnsup("钩子里引用 cardPlay", "")
                        play = "Some(*ctx)"
                    elif ks2[1] != "null":
                        raise GenUnsup("Damage 的 cardPlay", ks2[1])
            out.append(f"{p}let _ = rt::damage_ex(state, content, {tgt}, {amt}, {props}, {dealer}, {csrc}, {play})?;")
            return
        if api == "PowerCmd.Apply":
            out.append(f"{p}{self.power_apply(e)};")
            return
        if api == "Power.IncrementSelfDamage":
            inner = e["recv"]
            pid = inner["targs"][0]
            out.append(f"{p}let idx = {self.power_apply(inner)};")
            out.append(f"{p}rt::increment_self_damage(state, owner, PowerId::{pid}, idx)?;")
            return
        if api == "CardPileCmd.Draw":
            n, nt = self.ex(a[1])
            if len(a) > 2:
                pc, pt = self.ex(a[2])
                if pt != "player":
                    raise GenUnsup("抽牌的玩家", pt)
                if pc != "player":
                    out.append(f"{p}let _ = {pc};")
            out.append(f"{p}let _ = card_pile::draw(state, content, {self.as_i32(n, nt)}, false)?;")
            return
        if api == "PlayerCmd.GainEnergy":
            n, nt = self.ex(a[0])
            out.append(f"{p}gold::gain_energy(state, content, {self.as_dec(n, nt)})?;")
            return
        if api == "CreatureCmd.Heal":
            n, nt = self.ex(a[1])
            out.append(f"{p}creature::heal(state, content, {self.creature(a[0])}, {self.as_dec(n, nt)})?;")
            return
        if api == "CreatureCmd.GainMaxHp":
            n, nt = self.ex(a[1])
            out.append(f"{p}creature::gain_max_hp(state, content, {self.creature(a[0])}, {self.as_dec(n, nt)})?;")
            return
        if api == "CardCmd.Exhaust":
            c, t = self.ex(a[1])
            self.need(t, "card")
            out.append(f"{p}card_pile::exhaust(state, content, {c}, false)?;")
            return
        if api == "CardCmd.Upgrade":
            c, t = self.ex(a[0])
            if t == "card":
                out.append(f"{p}card_cmd::upgrade(state, content, {c})?;")
            elif t == "cards":
                out.append(f"{p}for c in {c}.clone() {{ card_cmd::upgrade(state, content, c)?; }}")
            else:
                raise GenUnsup("Upgrade 的参数类型", t)
            return
        if api == "Card.SetToFreeThisTurn":
            c, t = self.ex(e["recv"])
            self.need(t, "card")
            out.append(f"{p}rt::set_to_free_this_turn(state, {c});")
            return
        if api in ("EnergyCost.SetThisCombat", "EnergyCost.AddThisCombat", "EnergyCost.SetThisTurnOrUntilPlayed"):
            if e["recv"].get("read") != "EnergyCost":
                raise GenUnsup("费用修正的接收者", "")
            c, t = self.ex(e["recv"]["of"])
            self.need(t, "card")
            n, nt = self.ex(a[0])
            ro = self.named(e, "reduceOnly")
            if ro is None and len(a) > 1:
                ro = a[1]
            for x in e["args"]:
                if x.get("name") not in (None, "reduceOnly"):
                    raise GenUnsup("费用修正的命名参数", x["name"])
            roc = "false"
            if ro is not None:
                roc, rt_ = self.ex(ro)
                self.need(rt_, "bool")
            kind = api.split(".")[1]
            fn = "energy_add_this_combat" if kind == "AddThisCombat" else "energy_set"
            if fn == "energy_set":
                out.append(f"{p}rt::energy_set(state, {c}, LocalEnergyModifierKind::{kind}, {self.as_i32(n, nt)}, {roc});")
            else:
                out.append(f"{p}rt::energy_add_this_combat(state, {c}, {self.as_i32(n, nt)}, {roc});")
            return
        if api == "EnergyCost.AddUntilPlayed":
            if len(e["args"]) > 1:
                raise GenUnsup("费用修正的额外参数", "")
            c, t = self.ex(e["recv"])
            n, nt = self.ex(a[0])
            out.append(f"{p}rt::energy_add_until_played(state, {c}, {self.as_i32(n, nt)});")
            return
        if api in ("CardPileCmd.AddGeneratedCardToCombat", "CardPileCmd.AddGeneratedCardsToCombat"):
            c, t = self.ex(a[0])
            pile, _ = self.ex(a[1])
            cr = a[2]
            if cr.get("null"):
                creator = "None"
            elif cr.get("ctx") == "player" or (cr.get("read") == "Owner" and cr["of"].get("ctx") == "self"):
                creator = "Some(owner)"
            else:
                raise GenUnsup("生成牌的生成者", json.dumps(cr)[:60])
            pos = "CardPilePosition::Bottom"
            if len(a) > 3:
                pos, pt = self.ex(a[3])
                self.need(pt, "pos")
            if t == "card":
                out.append(f"{p}{{ let gc = {c}; rt::add_generated(state, content, gc, {pile}, {pos}, {creator})?; }}")
            elif t == "cards":
                out.append(f"{p}for c in {c}.clone() {{ rt::add_generated(state, content, c, {pile}, {pos}, {creator})?; }}")
            else:
                raise GenUnsup("生成牌参数类型", t)
            return
        if api == "CardPileCmd.Add":
            c, t = self.ex(a[0])
            pile, _ = self.ex(a[1])
            pos, _ = self.ex(a[2]) if len(a) > 2 else ("CardPilePosition::Bottom", "pos")
            if t == "cards":
                out.append(f"{p}{{ let cs = {c}; rt::pile_add_many(state, content, &cs, {pile}, {pos})?; }}")
                return
            self.need(t, "card")
            out.append(f"{p}rt::pile_add(state, content, {c}, {pile}, {pos})?;")
            return
        if api == "CardPileCmd.AutoPlayFromDrawPile":
            n, nt = self.ex(a[2])
            force = self.named(e, "forceExhaust")
            fc = "true" if force and force.get("bool") else "false"
            out.append(f"{p}let _ = autoplay::from_top_of_draw_pile(state, content, {self.as_i32(n, nt)}.max(0) as usize, {fc}, choice_queue)?;")
            return
        if api == "ArrowCmd.ShootArrowAtTarget" and len(a) == 4 and "attack_spec" in a[2]:
            # ShootArrowAtTarget(target, player, attackCommand, ctx)：攻击命令带 FromArrow，由射箭命令执行
            sp = a[2]["attack_spec"]
            if sp.get("src") != {"card": True} or sp.get("before_damage") or sp.get("after_anim") or sp.get("unpowered") \
                    or not sp.get("from_arrow") or "single" not in (sp.get("target") or {}):
                raise GenUnsup("射箭的攻击命令", "")
            tgt = self.creature(a[0])
            st = self.creature(sp["target"]["single"])
            dmg = sp["dmg"]
            if "varref" in dmg:
                dc, dt = self.calc(dmg["varref"], st)
            else:
                dc, dt = self.ex(dmg)
            hc, ht = self.ex(sp["hits"])
            out.append(f"{p}let (atk_d, atk_n) = ({self.as_dec(dc, dt)}, {self.as_i32(hc, ht)});")
            out.append(f"{p}let _ = rt::shoot_arrow_at_target(state, content, {tgt}, owner, ctx, atk_d, atk_n, {st})?;")
            return
        if api == "ArrowCmd.GainArrowSlot":
            out.append(f"{p}sts2_kernel::commands::arrow::gain_arrow_slot(state);")
            return
        if api == "PlayerCmd.GainGold":
            if len(e["args"]) > 2:
                raise GenUnsup("GainGold 的额外参数", "")
            n, nt = self.ex(a[0])
            out.append(f"{p}gold::gain_gold(state, content, {self.as_dec(n, nt)})?;")
            return
        if api == "CreatureCmd.LoseBlock":
            c = self.creature(a[1])
            n, nt = self.ex(a[2])
            rem = "None" if a[3].get("null") else f"Some({self.creature(a[3])})"
            out.append(f"{p}sts2_kernel::commands::block::lose_block_by(state, content, {c}, {self.as_dec(n, nt)}, {rem})?;")
            return
        if api == "CreatureCmd.SetCurrentHp":
            c = self.creature(a[0])
            n, nt = self.ex(a[1])
            out.append(f"{p}creature::set_current_hp(state, content, {c}, {self.as_dec(n, nt)})?;")
            return
        if api == "PowerCmd.Remove" and e.get("targs"):
            c = self.creature(a[0])
            out.append(f"{p}let _ = sts2_kernel::commands::power::remove_by_id(state, content, {c}, PowerId::{e['targs'][0]})?;")
            return
        if api == "PotionModel.AssertValidForTargetedPotion":
            c = self.creature(a[0])
            out.append(f"{p}let _ = {c};")
            return
        if api == "OrbCmd.Channel":
            if not e.get("targs"):
                raise GenUnsup("充能球实例参数", "")
            out.append(f"{p}rt::channel(state, content, OrbId::{e['targs'][0]})?;")
            return
        if api in ("OrbCmd.AddSlots", "OrbCmd.RemoveSlots"):
            n, nt = self.ex(a[1])
            fn = "add_orb_slots" if api.endswith("AddSlots") else "remove_orb_slots"
            out.append(f"{p}rt::{fn}(state, content, {self.as_i32(n, nt)})?;")
            return
        if api == "OstyCmd.Summon":
            n, nt = self.ex(a[2])
            if a[3].get("ctx") != "self":
                raise GenUnsup("召唤的来源", "")
            out.append(f"{p}rt::summon_osty(state, content, {self.as_dec(n, nt)})?;")
            return
        if api == "PlayerCmd.GainStars":
            n, nt = self.ex(a[0])
            out.append(f"{p}rt::gain_stars(state, content, {self.as_dec(n, nt)})?;")
            return
        if api == "ForgeCmd.Forge":
            n, nt = self.ex(a[0])
            if a[2].get("ctx") != "self":
                raise GenUnsup("铸造的来源", "")
            out.append(f"{p}rt::forge(state, content, {self.as_dec(n, nt)})?;")
            return
        if api == "Shiv.CreateInHand":
            if len(a) == 2:
                cnt = "1"
            else:
                n, nt = self.ex(a[1])
                cnt = self.as_i32(n, nt)
            out.append(f"{p}let _ = rt::shiv_create_in_hand(state, content, {cnt})?;")
            return
        if api == "CreatureCmd.Kill":
            c = self.creature(a[0])
            src = "Some(ctx.card)" if len(a) > 1 and a[1].get("ctx") == "self" else "None"
            out.append(f"{p}rt::kill(state, content, {c}, {src})?;")
            return
        if api == "CardCmd.Discard":
            c, t = self.ex(a[1])
            if t == "card":
                out.append(f"{p}rt::discard(state, content, &[{c}])?;")
            elif t == "cards":
                out.append(f"{p}{{ let cs = {c}; rt::discard(state, content, &cs)?; }}")
            else:
                raise GenUnsup("Discard 的参数类型", t)
            return
        if api in ("OrbCmd.EvokeNext", "OrbCmd.EvokeLast"):
            dq = self.named(e, "dequeue")
            if dq is None and len(a) > 2:
                dq = a[2]
            if dq is None:
                dqc = "true"
            else:
                dqc, dt = self.ex(dq)
                self.need(dt, "bool")
            fn = "evoke_next" if api.endswith("Next") else "evoke_last"
            out.append(f"{p}rt::{fn}(state, content, {dqc})?;")
            return
        if api == "CardCmd.TransformTo":
            c, t = self.ex(a[0])
            self.need(t, "card")
            out.append(f"{p}let _ = rt::transform_to(state, content, {c}, CardId::{e['targs'][0]}, 0)?;")
            return
        if api == "_TransformNew":
            c, t = self.ex(e["item"])
            self.need(t, "card")
            lv = "if upg { 1 } else { 0 }" if e["upg"] else "0"
            out.append(f"{p}let _ = rt::transform_to(state, content, {c}, CardId::{e['id']}, {lv})?;")
            return
        if api == "CardCmd.Transform":
            raise GenUnsup("内核 API 语义不同", "CardCmd.Transform 传入已建好的新牌；内核 transform 自己建牌")
        raise GenUnsup("语句 API", api or next(iter(e)))

    def need(self, t, want):
        if t != want:
            raise GenUnsup("参数类型", f"要 {want} 得 {t}")

    def attack(self, s, out, ind):
        if self.hook:
            raise GenUnsup("钩子里的攻击", "")
        p = "    " * ind
        tg = s["target"]
        src = s.get("src") or {}
        attacker = "owner"
        if src.get("osty") is not None:
            attacker = self.creature(src["osty"])
        elif src != {"card": True}:
            raise GenUnsup("攻击来源/目标", json.dumps(s.get("src")))
        if tg is None:
            raise GenUnsup("攻击来源/目标", "无目标")
        if s.get("before_damage") or s.get("after_anim") or s.get("unpowered") or s.get("from_arrow"):
            raise GenUnsup("攻击附加", "回调/无力量/箭")
        if "single" in tg:
            t = self.creature(tg["single"])
            spec = f"AttackTargetSpec::Single({t})"
            calc_target = t
        elif "all" in tg:
            spec = "AttackTargetSpec::AllOpponents"
            calc_target = "None"
        else:
            dup = tg.get("dup")
            spec = f"AttackTargetSpec::RandomOpponents {{ allow_duplicates: {'false' if dup and not dup.get('bool', True) else 'true'} }}"
            calc_target = "None"
        dmg = s["dmg"]
        if "varref" in dmg:
            if calc_target == "None":
                raise GenUnsup("计算伤害打多个目标", "")
            dc, dt = self.calc(dmg["varref"], calc_target)
        elif "var" in dmg and rt_card_var(self.card["id"], dmg["var"]):
            dc, dt = self.mutable_var(dmg["var"]), "dec"
        else:
            dc, dt = self.ex(dmg)
        hc, ht = self.ex(s["hits"])
        bind = s.get("bind")
        lhs = f"let {bind} = " if bind else "let _ = "
        # 先求值参数（参数里可能有要可变借用 state 的调用）
        out.append(f"{p}let (atk_d, atk_n) = ({self.as_dec(dc, dt)}, {self.as_i32(hc, ht)});")
        if attacker != "owner":
            out.append(f"{p}let atk_by = {attacker};")
            attacker = "atk_by"
        out.append(f"{p}{lhs}rt::attack(state, content, {attacker}, ctx, atk_d, atk_n, {spec})?;")
        if bind:
            self.locals[bind] = ("results", bind)

    def wrap_skip(self, emit, out, ind):
        """变异测试「删一条效果」：每条效果语句包一层 if !rt::skip(牌, 序号)。"""
        p = "    " * ind
        if self.potion:
            emit(out, ind)
            return
        idx = self.n_effects
        self.n_effects += 1
        inner = []
        emit(inner, ind + 1)
        out.append(f"{p}if !rt::skip(CardId::{self.card['id']}, {idx}) {{")
        out.extend(inner)
        out.append(f"{p}}}")

    def mutable_var(self, name):
        v = self.vars[name]
        key = rt_card_var(self.card["id"], name)
        base = rust_int(v["base"])
        delta = self.deltas.get(name, 0)
        return f"rt::card_var_get(state, ctx.card, \"{key}\", rt::up({base}, {delta}, lvl))"

    def block(self, stmts, out, ind, rest_stack):
        for i, s in enumerate(stmts):
            self.stmt(s, out, ind, [stmts[i + 1:]] + rest_stack)

    def stmt(self, s, out, ind, rest_stack):
        p = "    " * ind
        k = s["s"]
        if k == "unsupported":
            raise GenUnsup("IR 未完整", s["cat"])
        if k == "require_target":
            if not self.uses_target_decl:
                out.append(f"{p}let target = rt::require_target(ctx)?;")
                self.uses_target_decl = True
            return
        if k == "attack" and not s.get("bind"):
            self.wrap_skip(lambda o, i: self.attack(s, o, i), out, ind)
            return
        if k == "attack":
            self.attack(s, out, ind)
            return
        if k == "do":
            self.wrap_skip(lambda o, i: self.stmt_do(s["e"], o, i), out, ind)
            return
        if k == "let":
            e = s["e"]
            n = s["n"]
            # 选牌点
            sel = e.get("linq") == "FirstOrDefault" and str(e["src"].get("api", "")).startswith("CardSelectCmd.") \
                or str(e.get("api", "")).startswith("CardSelectCmd.FromHandForUpgrade")
            msel = (e.get("linq") in ("ToList", "ToArray") and e["src"].get("api") in self.SEL_ORDER) \
                or e.get("api") in self.SEL_ORDER
            if sel or msel:
                self.selection(n, e, out, ind, rest_stack, multi=bool(msel and not sel))
                return
            if "pile" in e:
                self.locals[n] = ("pile", f"PileType::{e['pile']}")
                return
            if "null" in e:
                self.locals[n] = ("ocard", n)
                out.append(f"{p}let mut {n}: Option<CardHandle> = None;")
                return
            c, t = self.ex(e)
            if t in ("sel", "sel_first"):
                raise GenUnsup("选牌结果的用法", "")
            if t == "power" and e.get("api") == "PowerCmd.Apply":
                self.power_targets[n] = self.creature(self.pos_args(e)[1])
            if t == "varref":
                self.locals[n] = ("varref", c)
                return
            mut = "mut " if n in self.mut_locals else ""
            out.append(f"{p}let {mut}{n} = {c};")
            self.locals[n] = (t, n)
            return
        if k == "set":
            lhs = s["lhs"]
            if "var" in lhs:
                key = rt_card_var(self.card["id"], lhs["var"])
                if not key:
                    raise GenUnsup("改写牌变量（无内核存储约定）", lhs["var"])
                rhs, rt_ = self.ex(s["e"])
                cur = self.mutable_var(lhs["var"])
                if s["op"] == "+=":
                    out.append(f"{p}{{ let nv = {cur}.checked_add({self.as_dec(rhs, rt_)})?; rt::card_var_set(state, ctx.card, \"{key}\", nv); }}")
                    return
                raise GenUnsup("改写牌变量的运算", s["op"])
            if lhs.get("write") == "SkipNextDurationTick" and lhs["of"].get("local") in self.power_targets:
                n = lhs["of"]["local"]
                v, vt = self.ex(s["e"])
                self.need(vt, "bool")
                out.append(f"{p}rt::power_set_skip_next_duration_tick(state, {self.power_targets[n]}, {n}, {v});")
                return
            if "own_field" in lhs:
                # 只有逐张核对过「只供 AfterDowngraded 恢复用」的记账字段才能跳过（OnPlay 的可见行为不依赖它）
                if (self.card["id"], lhs["own_field"]) in DOWNGRADE_ONLY_FIELDS:
                    out.append(f"{p}// 跳过：{lhs['own_field']} 只供 AfterDowngraded 使用")
                    return
                raise GenUnsup("改写牌自身字段（无内核存储约定）", lhs["own_field"])
            if "local" in lhs:
                n = lhs["local"]
                t, _ = self.locals.get(n, ("?", None))
                e = s["e"]
                if s["op"] == "=" and e.get("api") == "CardPileCmd.Draw" and t == "ocard":
                    out.append(f"{p}{n} = card_pile::draw(state, content, 1, false)?.first().copied();")
                    return
                rhs, rt_ = self.ex(e)
                if s["op"] == "+=" and t == "dec":
                    out.append(f"{p}{n} = {n}.checked_add({self.as_dec(rhs, rt_)})?;")
                    return
                if s["op"] == "=":
                    out.append(f"{p}{n} = {rhs};")
                    return
            raise GenUnsup("赋值", json.dumps(lhs))
        if k == "if":
            c = s["c"]
            # if (x != null) { … } —— Option 解包
            if c.get("bin") == "!=" and c["r"].get("null") and c["l"].get("local"):
                n = c["l"]["local"]
                t, code = self.locals.get(n, ("?", None))
                if t == "ocard":
                    out.append(f"{p}if let Some({n}) = {code or n} {{")
                    saved = dict(self.locals)
                    self.locals[n] = ("card", n)
                    self.block(s["then"], out, ind + 1, rest_stack[1:] if False else rest_stack)
                    self.locals = saved
                    if s.get("else"):
                        out.append(f"{p}}} else {{")
                        self.block(s["else"], out, ind + 1, rest_stack)
                    out.append(f"{p}}}")
                    return
            cc, ct = self.ex(c)
            if ct != "bool":
                raise GenUnsup("if 条件类型", ct)
            out.append(f"{p}if {cc} {{")
            self.block(s["then"], out, ind + 1, rest_stack)
            if s.get("else"):
                out.append(f"{p}}} else {{")
                self.block(s["else"], out, ind + 1, rest_stack)
            out.append(f"{p}}}")
            return
        if k == "foreach":
            coll, ct = self.ex(s["coll"])
            et = {"cards": "card", "creatures": "creature"}.get(ct)
            if not et:
                raise GenUnsup("foreach 集合类型", ct)
            v = s["v"]
            out.append(f"{p}for {v} in {coll}.clone() {{")
            saved = dict(self.locals)
            self.locals[v] = (et, v)
            self.in_loop += 1
            self.block(s["body"], out, ind + 1, [])
            self.in_loop -= 1
            self.locals = saved
            out.append(f"{p}}}")
            return
        if k == "repeat":
            to, tt = self.ex(s["to"])
            frm, ft = self.ex(s["from"])
            v = s.get("v") or "_i"
            out.append(f"{p}for {v}_n in {self.as_i32(frm, ft)}..{self.as_i32(to, tt)} {{")
            out.append(f"{p}    let {v} = rt::d({v}_n);")
            saved = dict(self.locals)
            self.locals[v] = ("dec", v)
            self.in_loop += 1
            self.block(s["body"], out, ind + 1, [])
            self.in_loop -= 1
            self.locals = saved
            out.append(f"{p}}}")
            return
        if k == "while":
            out.append(f"{p}loop {{")
            self.in_loop += 1
            if s.get("do"):
                self.block(s["body"], out, ind + 1, [])
                cc, ct = self.ex(s["c"])
                out.append(f"{p}    if !({cc}) {{ break; }}")
            else:
                cc, ct = self.ex(s["c"])
                out.append(f"{p}    if !({cc}) {{ break; }}")
                self.block(s["body"], out, ind + 1, [])
            self.in_loop -= 1
            out.append(f"{p}}}")
            return
        if k == "return":
            out.append(f"{p}return Ok(Some(CardPlayOutcome::default()));")
            return
        raise GenUnsup("IR 语句", k)

    SEL_ORDER = {
        "CardSelectCmd.FromHand": ["context", "player", "prefs", "filter", "source"],
        "CardSelectCmd.FromCombatPile": ["context", "pile", "player", "prefs", "filter"],
        # 游戏里 FromHandForDiscard 只多设一个界面高亮回调，然后调 FromHand
        "CardSelectCmd.FromHandForDiscard": ["context", "player", "prefs", "filter", "source"],
    }

    def sel_args(self, api, src):
        pos = self.pos_args(src)
        d = dict(zip(self.SEL_ORDER.get(api, []), pos))
        for a in src["args"]:
            if a.get("name"):
                d[a["name"]] = a["e"]
        return d

    def sel_filter(self, filt):
        if filt is None or filt.get("null"):
            return "|_: &BattleState, _: CardHandle| -> Result<bool, KernelError> { Ok(true) }"
        if "lambda" not in filt:
            raise GenUnsup("选牌过滤器", "非 lambda")
        saved = dict(self.locals)
        self.locals[filt["lambda"][0]] = ("card", "c")
        try:
            body, bt = self.ex(filt["body"])
        finally:
            self.locals = saved
        self.need(bt, "bool")
        return f"|state: &BattleState, c: CardHandle| -> Result<bool, KernelError> {{ Ok({body}) }}"

    def selection(self, n, e, out, ind, rest_stack, multi):
        if self.hook:
            raise GenUnsup("钩子/药水里选牌", "")
        if self.in_loop:
            raise GenUnsup("循环里的选牌", "")
        p = "    " * ind
        step = len(self.sel_points) + 1
        src = e["src"] if e.get("linq") in ("FirstOrDefault", "ToList", "ToArray") else e
        api = src["api"]
        source = f"CardId::{self.card['id']}.model_id_str()"
        if api == "CardSelectCmd.FromHandForUpgrade":
            call = f"rt::select_from_hand_for_upgrade(state, content, {source}, choice_queue)?"
        elif api in self.SEL_ORDER:
            d = self.sel_args(api, src)
            prefs = d.get("prefs")
            if not prefs or not prefs.get("prefs"):
                raise GenUnsup("选牌参数", "prefs")
            cnt, ct = self.ex(prefs["count"])
            mn = f"{self.as_i32(cnt, ct)} as usize"
            mx = mn
            if prefs.get("max") is not None:
                m, mt = self.ex(prefs["max"])
                mx = f"{self.as_i32(m, mt)} as usize"
            fc = self.sel_filter(d.get("filter"))
            if api in ("CardSelectCmd.FromHand", "CardSelectCmd.FromHandForDiscard"):
                if d.get("source", {}).get("ctx") not in ("self", None):
                    raise GenUnsup("选牌来源", "")
                call = f"rt::select_from_hand(state, {mn}, {mx}, {fc}, {source}, choice_queue)?"
            else:
                pile = d.get("pile") or {}
                if "pile" not in pile:
                    raise GenUnsup("选牌牌堆", json.dumps(pile)[:60])
                call = f"rt::select_from_combat_pile(state, content, PileType::{pile['pile']}, {mn}, {mx}, {fc}, {source}, choice_queue)?"
        else:
            raise GenUnsup("选牌 API", api)
        if multi:
            out.append(f"{p}let {n}: rt::Cards = match {call} {{")
            out.append(f"{p}    SelectResult::Selected(sel) => sel.iter().copied().collect(),")
            self.locals[n] = ("cards", n)
        else:
            out.append(f"{p}let {n}: Option<CardHandle> = match {call} {{")
            out.append(f"{p}    SelectResult::Selected(sel) => sel.first().copied(),")
            self.locals[n] = ("ocard", n)
        out.append(f"{p}    SelectResult::NeedsChoice(req) => return Ok(Some(CardPlayOutcome::with_choice(req, {step}))),")
        out.append(f"{p}}};")
        cont = [x for x in rest_stack]
        self.sel_points.append((step, n, cont, dict(self.locals), multi))

    @staticmethod
    def rewrite_transform(stmts):
        """let x = CreateCard<T>; [if (IsUpgraded) Upgrade(x);] Transform(item, x)  →  _TransformNew(item, T, 升级?)。
        内核的变形命令自己建新牌（不接收建好的牌），这个模式可以等价改写；别的用法仍然拒绝。"""
        out = []
        i = 0
        while i < len(stmts):
            s0 = stmts[i]
            for k in ("then", "else", "body"):
                if isinstance(s0.get(k), list):
                    s0 = dict(s0, **{k: CardGen.rewrite_transform(s0[k])})
            if s0.get("s") == "let" and s0["e"].get("api") == "Combat.CreateCard":
                x = s0["n"]
                j = i + 1
                upg = False
                if j < len(stmts) and stmts[j].get("s") == "if" and stmts[j]["c"].get("upgraded") and not stmts[j].get("else") \
                        and len(stmts[j]["then"]) == 1 and stmts[j]["then"][0].get("e", {}).get("api") == "CardCmd.Upgrade" \
                        and stmts[j]["then"][0]["e"]["args"][0]["e"].get("local") == x:
                    upg = True
                    j += 1
                if j < len(stmts) and stmts[j].get("s") == "do" and stmts[j]["e"].get("api") == "CardCmd.Transform" \
                        and len(stmts[j]["e"]["args"]) == 2 and stmts[j]["e"]["args"][1]["e"].get("local") == x:
                    out.append({"s": "do", "e": {"api": "_TransformNew", "item": stmts[j]["e"]["args"][0]["e"],
                                                 "id": s0["e"]["targs"][0], "upg": upg, "args": []}})
                    i = j + 1
                    continue
            out.append(s0)
            i += 1
        return out

    SEL_APIS = ("CardSelectCmd.FromHand", "CardSelectCmd.FromCombatPile", "CardSelectCmd.FromHandForDiscard")

    @staticmethod
    def hoist_selections(stmts, counter=None):
        """选牌直接当参数用（Add(FromCombatPile(..), Hand)、Discard(FromHandForDiscard(..))、foreach (x in FromHand(..))）：
        先 let 一个多选结果再用，语义不变（C# 也是先 await 选牌再调外层命令）。"""
        counter = counter if counter is not None else [0]
        out = []
        for s0 in stmts:
            s0 = dict(s0)
            for k in ("then", "else", "body"):
                if isinstance(s0.get(k), list):
                    s0[k] = CardGen.hoist_selections(s0[k], counter)
            if s0.get("s") == "do" and isinstance(s0.get("e"), dict):
                e = dict(s0["e"])
                args = []
                for a in e.get("args", []):
                    if isinstance(a.get("e"), dict) and a["e"].get("api") in CardGen.SEL_APIS:
                        counter[0] += 1
                        n = f"sel_h{counter[0]}"
                        out.append({"s": "let", "n": n, "e": {"linq": "ToList", "src": a["e"]}})
                        a = dict(a, e={"local": n})
                    args.append(a)
                e["args"] = args
                s0["e"] = e
            if s0.get("s") == "foreach" and isinstance(s0.get("coll"), dict) and s0["coll"].get("api") in CardGen.SEL_APIS:
                counter[0] += 1
                n = f"sel_h{counter[0]}"
                out.append({"s": "let", "n": n, "e": {"linq": "ToList", "src": s0["coll"]}})
                s0["coll"] = {"local": n}
            out.append(s0)
        return out

    def gen(self):
        import astlib as A
        self.card = dict(self.card, on_play=CardGen.hoist_selections(CardGen.rewrite_transform(self.card["on_play"])))
        for n in A.walk(self.card["on_play"]):
            if n.get("s") == "set" and "local" in n["lhs"]:
                self.mut_locals.add(n["lhs"]["local"])
            if isinstance(n, dict) and isinstance(n.get("list_add"), dict) and n["list_add"].get("local"):
                self.mut_locals.add(n["list_add"]["local"])
        self.uses_target_decl = False
        self.in_loop = 0
        self.n_effects = 0
        body = []
        self.block(self.card["on_play"], body, 3, [])
        # 续接函数
        resumes = []
        for step, n, cont, locals_, multi in self.sel_points:
            self.locals = dict(locals_)
            self.uses_target_decl = False
            if multi:
                r = [f"            let {n}: rt::Cards = selected.iter().copied().collect();"]
            else:
                r = [f"            let {n}: Option<CardHandle> = selected.first().copied();"]
            for seg in cont:
                self.block(seg, r, 3, [])
            if any("let target" in x for x in body) and not any("let target" in x for x in r):
                if any("target" in x for x in r):
                    r.insert(0, "            let target = rt::require_target(ctx)?;")
            resumes.append((step, r))
        decls = ["            " + d for d in self.var_decls()]
        return decls + body, [(st, decls + r) for st, r in resumes]


# 牌自身可变变量在内核里的私有字段键名（内核约定，不在游戏源码里；从 sts2-content 的字段名抄来，只是键名）
CARD_VAR_KEYS = {
    ("Rampage", "Damage"): "Rampage._damage", ("Thrash", "Damage"): "Thrash._damage",
    ("Claw", "Damage"): "Claw._damage", ("Maul", "Damage"): "Maul._damage", ("TheBall", "Damage"): "TheBall._damage",
    ("SovereignBlade", "Damage"): "SovereignBlade._damage", ("KinglyPunch", "Damage"): "KinglyPunch._damage",
    ("Bolas", "Damage"): "Bolas._damage", ("ThrummingHatchet", "Damage"): "ThrummingHatchet._damage",
}

# 只供 AfterDowngraded 恢复数值用的字段（逐张读过 C#：OnPlay 之外只有 AfterDowngraded 读它）
DOWNGRADE_ONLY_FIELDS = {("Rampage", "ExtraDamageFromPlays"), ("TheBall", "ExtraDamageFromPlays"), ("Thrash", "ExtraDamage")}

# 内核在出牌后附加的私有记账（游戏里由别的钩子查战斗历史得到；内核改成出牌时记一笔）。生成代码在出牌末尾调用
# rt::kernel_after_play，按内核约定补上，否则下一回合的行为（如 Bolas 回手）会因记账缺失而不同。
KERNEL_AFTER_PLAY = {"Bolas", "ThrummingHatchet", "Bounce"}


CARD_IDS = set()


def rt_card_var(cid, var):
    return CARD_VAR_KEYS.get((cid, var))


HEADER = """// @generated by tools/transpile-pilot/py/gen.py —— 从 IR 生成，不要手改。
use smallvec::SmallVec;
use sts2_kernel::commands::card_select::SelectResult;
use sts2_kernel::commands::damage::AttackTargetSpec;
use sts2_kernel::commands::{autoplay, card as card_cmd, card_pile, creature, gold};
use sts2_kernel::content_dispatch::{CardPlayContext, CardPlayOutcome};
use sts2_kernel::{hooks, BattleState, CardHandle, ContentDispatcher, CreatureHandle, KernelError};
use sts2_types::{LocalEnergyModifierKind, CardId, CardKeywords, CardTags, CardPilePosition, CardType, Dec, OrbId, PileType, PotionId, PowerId, RunRngType, ValueProp, generated_card_meta};
use crate::rt;
"""


def main():
    cards = json.load(open(sys.argv[1], encoding="utf-8"))
    amap = vocab.load_map(sys.argv[2])
    CARD_IDS.update(c["id"] for c in cards)
    out_path = sys.argv[3]
    pool = sys.argv[sys.argv.index("--pool") + 1] if "--pool" in sys.argv else "Ironclad"
    pools = None if pool == "all" else set(pool.split(","))
    report = {"generated": [], "skipped": {}, "pool": {}}
    play_arms = []
    resume_arms = []
    for c in cards:
        if pools is not None and c["pool"] not in pools:
            continue
        report["pool"][c["id"]] = c["pool"]
        if c.get("on_play") is None:
            report["skipped"][c["id"]] = {"cat": "没有 OnPlay", "detail": ""}
            continue
        if c["issues"]:
            report["skipped"][c["id"]] = {"cat": "IR 未完整", "detail": "; ".join(i["cat"] for i in c["issues"])}
            continue
        g = CardGen(c)
        try:
            body, resumes = g.gen()
        except GenUnsup as u:
            report["skipped"][c["id"]] = {"cat": u.cat, "detail": u.detail}
            continue
        except (KeyError, TypeError, IndexError, AttributeError, ValueError) as x:
            report["skipped"][c["id"]] = {"cat": "生成器未处理的 IR 形态", "detail": f"{type(x).__name__}: {x}"}
            continue
        report["generated"].append(c["id"])
        report.setdefault("slots", {})[c["id"]] = sorted(g.used_vars)
        report.setdefault("effects", {})[c["id"]] = g.n_effects
        tail = f"\n            rt::kernel_after_play(state, ctx.card, CardId::{c['id']});" if c["id"] in KERNEL_AFTER_PLAY else ""
        play_arms.append(f"        CardId::{c['id']} => {{\n" + "\n".join(body) + tail +
                         "\n            Ok(Some(CardPlayOutcome::default()))\n        }")
        for step, r in resumes:
            resume_arms.append(f"        (CardId::{c['id']}, {step}) => {{\n" + "\n".join(r) +
                               "\n            Ok(Some(CardPlayOutcome::default()))\n        }")
    # ---- 牌的其它钩子：OnTurnEndInHand
    hook_arms = []
    report["hook_generated"] = []
    report["hook_skipped"] = {}
    for c in cards:
        if pools is not None and c["pool"] not in pools:
            continue
        h = (c.get("hooks") or {}).get("OnTurnEndInHand")
        if not h:
            continue
        if h["issues"]:
            report["hook_skipped"][c["id"]] = {"cat": "IR 未完整", "detail": "; ".join(i["cat"] for i in h["issues"])}
            continue
        if not h["body"]:
            report["hook_skipped"][c["id"]] = {"cat": "提升后为空", "detail": ""}
            continue
        g = CardGen(dict(c, on_play=h["body"]), hook="OnTurnEndInHand")
        try:
            body, resumes = g.gen()
            if resumes:
                raise GenUnsup("钩子里选牌", "")
        except GenUnsup as u:
            report["hook_skipped"][c["id"]] = {"cat": u.cat, "detail": u.detail}
            continue
        except (KeyError, TypeError, IndexError, AttributeError, ValueError) as x:
            report["hook_skipped"][c["id"]] = {"cat": "生成器未处理的 IR 形态", "detail": f"{type(x).__name__}: {x}"}
            continue
        report["hook_generated"].append(c["id"])
        hook_arms.append(f"        CardId::{c['id']} => {{\n" + "\n".join(body) + "\n            Ok(Some(()))\n        }")
    # ---- 药水 OnUse
    pot_arms = []
    report["potion_generated"] = []
    report["potion_skipped"] = {}
    if "--potions" in sys.argv:
        pots = json.load(open(sys.argv[sys.argv.index("--potions") + 1], encoding="utf-8"))
        for c in pots:
            if c.get("on_play") is None:
                report["potion_skipped"][c["id"]] = {"cat": "没有 OnUse", "detail": ""}
                continue
            if c["issues"]:
                report["potion_skipped"][c["id"]] = {"cat": "IR 未完整", "detail": "; ".join(i["cat"] for i in c["issues"])}
                continue
            g = CardGen(c, hook="Potion")
            try:
                body, resumes = g.gen()
                if resumes:
                    raise GenUnsup("药水里选牌", "")
            except GenUnsup as u:
                report["potion_skipped"][c["id"]] = {"cat": u.cat, "detail": u.detail}
                continue
            except (KeyError, TypeError, IndexError, AttributeError, ValueError) as x:
                report["potion_skipped"][c["id"]] = {"cat": "生成器未处理的 IR 形态", "detail": f"{type(x).__name__}: {x}"}
                continue
            report["potion_generated"].append(c["id"])
            pot_arms.append(f"        PotionId::{c['id']} => {{\n" + "\n".join(body) + "\n            Ok(Some(CardPlayOutcome::default()))\n        }")
    src = HEADER
    src += "\npub const GENERATED: &[CardId] = &[" + ", ".join(f"CardId::{x}" for x in report["generated"]) + "];\n"
    src += "\n/// 每张生成牌用到的变量（变异测试的槽位）\npub fn var_slots(id: CardId) -> &'static [&'static str] {\n    match id {\n"
    for cid, names in report.get("slots", {}).items():
        src += f"        CardId::{cid} => &[" + ", ".join(json.dumps(n) for n in names) + "],\n"
    src += "        _ => &[],\n    }\n}\n"
    src += "\n/// 每张生成牌的效果语句数（变异测试「删一条效果」的槽位）\npub fn effect_slots(id: CardId) -> usize {\n    match id {\n"
    for cid, n in report.get("effects", {}).items():
        src += f"        CardId::{cid} => {n},\n"
    src += "        _ => 0,\n    }\n}\n"
    pre = """    let card = *state.card(ctx.card).ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?;
    let lvl = card.upgrade_level;
    let upg = lvl > 0;
    let owner = state.player.creature_handle;
    let player = ();
"""
    src += """
pub fn on_play(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    ctx: &CardPlayContext,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
    _resume_step: u8,
) -> Result<Option<CardPlayOutcome>, KernelError> {
""" + pre + "    match card.id {\n" + "\n".join(play_arms) + "\n        _ => Ok(None),\n    }\n}\n"
    src += """
pub fn on_play_resume(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    ctx: &CardPlayContext,
    selected: &[CardHandle],
    resume_step: u8,
) -> Result<Option<CardPlayOutcome>, KernelError> {
    let mut choice_queue: SmallVec<[Vec<usize>; 2]> = SmallVec::new();
    let choice_queue = &mut choice_queue;
""" + pre + "    match (card.id, resume_step) {\n" + "\n".join(resume_arms) + "\n        _ => Ok(None),\n    }\n}\n"
    src += "\npub const HOOK_TURN_END_GENERATED: &[CardId] = &[" + ", ".join(f"CardId::{x}" for x in report["hook_generated"]) + "];\n"
    src += """
/// OnTurnEndInHand(choiceContext)：回合结束时这张牌在手里
pub fn on_turn_end_in_hand(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    this: CardHandle,
) -> Result<Option<()>, KernelError> {
    let card = *state.card(this).ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?;
    let lvl = card.upgrade_level;
    let upg = lvl > 0;
    let owner = state.player.creature_handle;
    let player = ();
    match card.id {
""" + "\n".join(hook_arms) + "\n        _ => Ok(None),\n    }\n}\n"
    src += "\npub const POTION_GENERATED: &[PotionId] = &[" + ", ".join(f"PotionId::{x}" for x in report["potion_generated"]) + "];\n"
    src += """
/// PotionModel.OnUse(choiceContext, target)
pub fn potion_on_use(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    id: PotionId,
    target: Option<CreatureHandle>,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
) -> Result<Option<CardPlayOutcome>, KernelError> {
    let lvl = 0;
    let upg = false;
    let owner = state.player.creature_handle;
    let player = ();
    match id {
""" + "\n".join(pot_arms) + "\n        _ => Ok(None),\n    }\n}\n"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(src)
    if "--report" in sys.argv:
        json.dump(report, open(sys.argv[sys.argv.index("--report") + 1], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"generated {len(report['generated'])}, skipped {len(report['skipped'])}; "
          f"OnTurnEndInHand generated {len(report['hook_generated'])}, skipped {len(report['hook_skipped'])}")
    for k, v in report["hook_skipped"].items():
        print(f"  hook skip {k}: {v['cat']} {v['detail']}")
    if report["potion_generated"] or report["potion_skipped"]:
        print(f"potions generated {len(report['potion_generated'])}, skipped {len(report['potion_skipped'])}")
        for k, v in report["potion_skipped"].items():
            print(f"  potion skip {k}: {v['cat']} {v['detail']}")
    for k, v in report["skipped"].items():
        print(f"  skip {k}: {v['cat']} {v['detail']}")


if __name__ == "__main__":
    main()
