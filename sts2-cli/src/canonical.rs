//! `diff-state --canonical`：把 `LiveStateJson` 里的柄号引用换成内容引用，去掉纯编号字段。
//!
//! 背景：抓取器（上游 `InCombatLiveStateCapturer`）每次抓取都把牌柄、生物柄从 1 重新编号，
//! 而 `sts2 step` 推进后的状态沿用推进前的编号、新牌接着往后编。两份「之后」状态的柄号因此不可直接比。
//!
//! 规范化规则（字段表见 `docs/LOCKSTEP-2026-11-30.md`）：
//! - 牌：按 `player.{hand,draw,discard,exhaust,play,deck}Handles` 的顺序给每张牌一个位置引用
//!   `<牌堆>[<位置>]:<cardId>+<upgradeLevel>`（一张牌在多个牌堆出现时取第一个）。
//!   `player.*Handles` 换成同名去掉 `Handles` 的数组（`hand`、`draw`…），元素是牌的完整内容（去掉 `handle`）。
//!   不在任何牌堆里的牌（只被历史记录、私有字段引用）放进 `offPileCards`，按内容排序，引用写作 `off:<cardId>+<升级>`。
//!   顶层 `cards` 删除。
//! - 生物：玩家键 `player`，其余按 `combatId` 键为 `c<combatId>`（缺 combatId 时 `noid<序号>`）；
//!   `creatures` 从数组换成以此为键的对象（与顺序无关），元素去掉 `handle`。
//!   值里引用生物时写作 `player` 或 `c<combatId>:<monsterId>`。
//! - 引用柄的字段：`deckCardHandle`、`cloneOfHandle`、`powers[].applierCreatureHandle`、
//!   顶层 `allyHandles` 等六个生物柄数组、`damageHistory[]` 的三个生物柄与 `cardSourceHandle`、
//!   各处 `privateFields`/`setupFields` 里 kind 为 `CardHandle`/`CreatureHandle`/`*HandleArray`/
//!   `CardIntMap`/`CreatureDecimalMap`/`CardPairArray` 的值，全部换成上面的引用串；两种 Map 按引用串排序。
//! - 牌的 `localKeywords`/`keywordsAddedFromOutside`/`keywordsRemovedFromOutside` 是集合，按字符串排序。
//! - `privateFields`/`setupFields` 里取默认值的项（Int/Decimal 为 0、Bool 为 false、NullableInt 为 null、
//!   String 为空、各种数组/Map 为空、CardHandle/CreatureHandle 为 null 或 0）删除：抓取器把已建立的私有字段都列出，Rust 新建的能力/怪物只在写过时才有这一项，
//!   读取时都显式给默认值（如 `get_bool_field(.., "SmoggyPower._skillCardPlayStartedThisTurn", false)`），缺失与默认等价。
//! - `removedHandles` 是集合（Rust 只做 contains/push），按引用串排序。
//! - 已死亡且已脱离战斗的生物（`isDetached` 为 true 且 `currentHp <= 0`）去掉 `monster`：抓取器在怪物
//!   MoveStateMachine 已清空时不导出它（`InCombatLiveStateCapturer.cs` CaptureCreature），Rust 仍保留。
//! - 牌的 `localEnergyModifiers` 换成等价的规范形（`canon_energy_modifiers`）：`Free*` 写成同过期时机、amount 0 的 `Set*`；
//!   相邻、同 kind、非 reduceOnly 的相对修正合并求和，和为 0 的去掉。依据见该函数注释。
//! - `damageHistory` 按条目内容排序，当多重集比较：Rust 里读它的地方都只计数或查存在（见函数注释），顺序没有战斗含义。
//! - 解析不到的柄写作 `?card#<柄>` / `?creature#<柄>`，照常参与比较（会显示为差异，不静默吞掉）。
//!
//! 不改动的：`nextCreatureId`（游戏真实状态，下一只生物的 CombatId）、`combatId`、其余所有字段。

use serde_json::{Map, Value};
use std::collections::HashMap;

/// 牌堆字段 → 规范化后的键名，顺序决定一张牌出现在多处时用哪个位置。
pub const PILES: &[(&str, &str)] = &[
    ("handHandles", "hand"),
    ("drawHandles", "draw"),
    ("discardHandles", "discard"),
    ("exhaustHandles", "exhaust"),
    ("playHandles", "play"),
    ("deckHandles", "deck"),
];

/// 顶层的生物柄数组。
pub const CREATURE_LISTS: &[&str] =
    &["allyHandles", "enemyHandles", "escapedHandles", "removedHandles", "spawnedEnemyHandles", "petHandles"];

/// `damageHistory[]` 里的生物柄字段。
const DAMAGE_CREATURE_FIELDS: &[&str] =
    &["receiverCreatureHandle", "dealerCreatureHandle", "originalTargetCreatureHandle"];

struct Refs {
    cards: HashMap<i64, String>,
    /// 生物柄 → (对象键, 值里的引用串)
    creatures: HashMap<i64, (String, String)>,
}

impl Refs {
    fn card(&self, v: &Value) -> Value {
        match v.as_i64() {
            Some(h) => Value::String(self.cards.get(&h).cloned().unwrap_or_else(|| format!("?card#{h}"))),
            None => v.clone(),
        }
    }
    fn creature(&self, v: &Value) -> Value {
        match v.as_i64() {
            Some(h) => Value::String(
                self.creatures.get(&h).map(|(_, r)| r.clone()).unwrap_or_else(|| format!("?creature#{h}")),
            ),
            None => v.clone(),
        }
    }
}

fn short_card(c: &Map<String, Value>) -> String {
    let id = c.get("cardId").and_then(Value::as_str).unwrap_or("?");
    let upg = c.get("upgradeLevel").and_then(Value::as_i64).unwrap_or(0);
    format!("{id}+{upg}")
}

fn arr<'a>(m: &'a Map<String, Value>, k: &str) -> &'a [Value] {
    m.get(k).and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[])
}

/// 规范化一份状态（`LiveStateJson` 的顶层对象）。不认识的结构原样保留。
pub fn canonicalize(top: &Map<String, Value>) -> Map<String, Value> {
    let empty = Map::new();
    let player = top.get("player").and_then(Value::as_object).unwrap_or(&empty);

    let mut by_handle: HashMap<i64, &Map<String, Value>> = HashMap::new();
    let mut order: Vec<i64> = Vec::new();
    for c in arr(top, "cards") {
        if let (Some(obj), Some(h)) = (c.as_object(), c.get("handle").and_then(Value::as_i64)) {
            if by_handle.insert(h, obj).is_none() {
                order.push(h);
            }
        }
    }

    // ---- 引用表 ----
    let mut refs = Refs { cards: HashMap::new(), creatures: HashMap::new() };
    for (field, name) in PILES {
        for (i, h) in arr(player, field).iter().enumerate() {
            let Some(h) = h.as_i64() else { continue };
            let content = by_handle.get(&h).map(|c| short_card(c)).unwrap_or_else(|| "?".to_owned());
            refs.cards.entry(h).or_insert_with(|| format!("{name}[{i}]:{content}"));
        }
    }
    let off_pile: Vec<i64> = order.iter().copied().filter(|h| !refs.cards.contains_key(h)).collect();
    for h in &off_pile {
        refs.cards.insert(*h, format!("off:{}", short_card(by_handle[h])));
    }
    for (i, c) in arr(top, "creatures").iter().enumerate() {
        let Some(h) = c.get("handle").and_then(Value::as_i64) else { continue };
        let is_player = c.get("isPlayer").and_then(Value::as_bool).unwrap_or(false);
        let (key, shown) = if is_player {
            ("player".to_owned(), "player".to_owned())
        } else {
            let key = match c.get("combatId").and_then(Value::as_i64) {
                Some(cid) => format!("c{cid}"),
                None => format!("noid{i}"),
            };
            let mid = c.get("monsterId").and_then(Value::as_str).unwrap_or("?");
            let shown = format!("{key}:{mid}");
            (key, shown)
        };
        refs.creatures.insert(h, (key, shown));
    }

    // ---- 改写 ----
    let mut out = Map::new();
    for (k, v) in top {
        match k.as_str() {
            "cards" => {
                let mut off: Vec<Value> = off_pile.iter().map(|h| canon_card(by_handle[h], &refs)).collect();
                off.sort_by_cached_key(|v| serde_json::to_string(v).unwrap_or_default());
                out.insert("offPileCards".to_owned(), Value::Array(off));
            }
            "player" => {
                let Some(p) = v.as_object() else {
                    out.insert(k.clone(), v.clone());
                    continue;
                };
                let mut np = Map::new();
                for (pk, pv) in p {
                    match PILES.iter().find(|(f, _)| f == pk) {
                        Some((_, name)) => {
                            let cards = pv
                                .as_array()
                                .into_iter()
                                .flatten()
                                .map(|h| match h.as_i64().and_then(|h| by_handle.get(&h)) {
                                    Some(c) => canon_card(c, &refs),
                                    None => refs.card(h),
                                })
                                .collect();
                            np.insert((*name).to_owned(), Value::Array(cards));
                        }
                        None => {
                            np.insert(pk.clone(), pv.clone());
                        }
                    }
                }
                out.insert(k.clone(), Value::Object(np));
            }
            "creatures" => {
                let mut m = Map::new();
                for (i, c) in v.as_array().into_iter().flatten().enumerate() {
                    let key = c
                        .get("handle")
                        .and_then(Value::as_i64)
                        .and_then(|h| refs.creatures.get(&h))
                        .map(|(k, _)| k.clone())
                        .unwrap_or_else(|| format!("nohandle{i}"));
                    m.insert(key, canon_creature(c, &refs));
                }
                out.insert(k.clone(), Value::Object(m));
            }
            "relics" => {
                let list = v.as_array().into_iter().flatten().map(|r| with_fields(r, &refs, &["privateFields"])).collect();
                out.insert(k.clone(), Value::Array(list));
            }
            "damageHistory" => {
                let mut list: Vec<Value> = v
                    .as_array()
                    .into_iter()
                    .flatten()
                    .map(|e| {
                        let Some(o) = e.as_object() else { return e.clone() };
                        let mut o = o.clone();
                        for f in DAMAGE_CREATURE_FIELDS {
                            if let Some(x) = o.get_mut(*f) {
                                *x = refs.creature(x);
                            }
                        }
                        if let Some(x) = o.get_mut("cardSourceHandle") {
                            *x = refs.card(x);
                        }
                        Value::Object(o)
                    })
                    .collect();
                // 多重集：见模块注释与 docs/LOCKSTEP-FREERUN-2026-11-30.md B 类。
                // Rust 读取方：cards/ironclad.rs:292（查存在）、:304（计数）、relics/batch_a_m.rs:2064（查存在）、
                // cards/colorless_special.rs:1231 与 cards/regent.rs:577（按条件计数）、state.rs:6003（按回合裁剪）；
                // 原版 v0.114.0 的追加顺序是先原目标、后 Osty 等转移目标（CreatureCmd.Damage + DamageResults.AllResults），
                // Rust 现已同序（commands/damage.rs）；仍按多重集比较，因为没有读取方依赖顺序。
                list.sort_by_cached_key(|v| serde_json::to_string(v).unwrap_or_default());
                out.insert(k.clone(), Value::Array(list));
            }
            kk if CREATURE_LISTS.contains(&kk) => {
                let mut list: Vec<Value> = v.as_array().into_iter().flatten().map(|h| refs.creature(h)).collect();
                if kk == "removedHandles" {
                    list.sort_by_cached_key(|v| serde_json::to_string(v).unwrap_or_default());
                }
                out.insert(k.clone(), Value::Array(list));
            }
            // 只有 Rust 自己导出时才写的宿主元数据与计数（上游抓取器不写）：幕/地图坐标由宿主另给，
            // 柄号计数在规范化后没有意义（柄号本身已换成内容引用）。两边不可比，不进比较。
            kk if HOST_ONLY_KEYS.contains(&kk) => {}
            _ => {
                out.insert(k.clone(), v.clone());
            }
        }
    }
    out
}

/// `LiveStateJson` 里只有 Rust 导出才会写的顶层键（见 `sts2_kernel::snapshot::LiveStateJson`）。
pub const HOST_ONLY_KEYS: &[&str] =
    &["actIndex", "mapCol", "mapRow", "nextCardHandle", "nextPowerHandle", "nextAttackId"];

/// 牌上的关键词数组：游戏里是集合，抓取器按游戏内部顺序列出，Rust 按位标志的固定顺序导出，顺序无战斗含义。
pub const KEYWORD_SETS: &[&str] = &["localKeywords", "keywordsAddedFromOutside", "keywordsRemovedFromOutside"];

fn canon_card(c: &Map<String, Value>, refs: &Refs) -> Value {
    let mut o = c.clone();
    o.remove("handle");
    for k in KEYWORD_SETS {
        if let Some(Value::Array(a)) = o.get_mut(*k) {
            a.sort_by_cached_key(|v| serde_json::to_string(v).unwrap_or_default());
        }
    }
    for f in ["deckCardHandle", "cloneOfHandle"] {
        if let Some(x) = o.get_mut(f) {
            *x = refs.card(x);
        }
    }
    if let Some(Value::Array(m)) = o.get_mut("localEnergyModifiers") {
        *m = canon_energy_modifiers(m);
    }
    if let Some(Value::Object(pf)) = o.get_mut("privateFields") {
        canon_fields(pf, refs);
    }
    if let Some(Value::Object(en)) = o.get_mut("enchantment") {
        if let Some(Value::Object(pf)) = en.get_mut("privateFields") {
            canon_fields(pf, refs);
        }
    }
    Value::Object(o)
}

/// 本地费用修正的规范形。两条规则都只改写法，不改 Rust 求值结果与过期时机：
/// 1. `FreeThisTurn/FreeUntilPlayed/FreeThisCombat`（amount 0）→ `SetThisTurn/SetUntilPlayed/SetThisCombat`（amount 0）。
///    Rust 侧这三对 kind 在 `is_absolute`/`clears_after_play`/`clears_at_end_of_turn`（sts2-types/src/ids.rs:225-262）上
///    取值完全相同，求值 `ordering::resolve_local_energy_cost_card` 对绝对修正只看 amount；原版没有 Free 种类，
///    `CardModel.SetToFreeThisCombat` 就是 `EnergyCost.SetThisCombat(0)`，抓取器因此只会写 `SetThisCombat`。
/// 2. 相邻、同 kind、都不是 reduceOnly 的相对修正（`Add*`）合并为一条（求和，和为 0 则去掉）。
///    这正是 Rust `CardExtension::push_local_energy_modifier`（sts2-kernel/src/state.rs:1099）的合并规则；
///    原版 `CardEnergyCost.GetWithModifiers` 逐条 `cur + amount`，相邻相对修正满足结合律，
///    同 kind 意味着同一过期时机（打出/回合末一起清），升级压值 `UpgradeBy` 只动绝对修正。
/// 两边都过一遍，所以比较的是等价类。
pub fn canon_energy_modifiers(mods: &[Value]) -> Vec<Value> {
    let mut out: Vec<Value> = Vec::with_capacity(mods.len());
    for m in mods {
        let Some(mo) = m.as_object() else {
            out.push(m.clone());
            continue;
        };
        let mut mo = mo.clone();
        let kind = mo.get("kind").and_then(Value::as_str).unwrap_or("").to_owned();
        let amount_zero = mo.get("amount").is_none_or(|a| a.is_null() || a.as_f64() == Some(0.0));
        let mapped = match kind.as_str() {
            "FreeThisTurn" if amount_zero => Some("SetThisTurn"),
            "FreeUntilPlayed" if amount_zero => Some("SetUntilPlayed"),
            "FreeThisCombat" if amount_zero => Some("SetThisCombat"),
            _ => None,
        };
        if let Some(k) = mapped {
            mo.insert("kind".to_owned(), Value::String(k.to_owned()));
            mo.insert("amount".to_owned(), Value::from(0));
        }
        let kind = mo.get("kind").and_then(Value::as_str).unwrap_or("").to_owned();
        let reduce_only = mo.get("isReduceOnly").and_then(Value::as_bool).unwrap_or(false);
        let relative = kind.starts_with("Add");
        if relative && !reduce_only {
            if let Some(last) = out.last_mut().and_then(Value::as_object_mut) {
                let same = last.get("kind").and_then(Value::as_str) == Some(kind.as_str())
                    && !last.get("isReduceOnly").and_then(Value::as_bool).unwrap_or(false);
                let (a, b) = (
                    last.get("amount").and_then(Value::as_f64),
                    mo.get("amount").and_then(Value::as_f64),
                );
                if let (true, Some(a), Some(b)) = (same, a, b) {
                    let sum = a + b;
                    if sum == 0.0 {
                        out.pop();
                    } else {
                        last.insert("amount".to_owned(), num_value(sum));
                    }
                    continue;
                }
            }
        }
        out.push(Value::Object(mo));
    }
    out
}

fn num_value(x: f64) -> Value {
    if x.fract() == 0.0 && x.abs() < 1e15 { Value::from(x as i64) } else { Value::from(x) }
}

fn canon_creature(c: &Value, refs: &Refs) -> Value {
    let Some(o) = c.as_object() else { return c.clone() };
    let mut o = o.clone();
    o.remove("handle");
    let detached = o.get("isDetached").and_then(Value::as_bool).unwrap_or(false);
    let dead = o.get("currentHp").and_then(Value::as_i64).is_some_and(|hp| hp <= 0);
    if detached && dead {
        o.remove("monster");
    }
    if let Some(Value::Array(powers)) = o.get_mut("powers") {
        for p in powers.iter_mut() {
            if let Some(po) = p.as_object_mut() {
                if let Some(x) = po.get_mut("applierCreatureHandle") {
                    *x = refs.creature(x);
                }
                if let Some(Value::Object(pf)) = po.get_mut("privateFields") {
                    canon_fields(pf, refs);
                }
            }
        }
    }
    if let Some(Value::Object(m)) = o.get_mut("monster") {
        for f in ["setupFields", "privateFields"] {
            if let Some(Value::Object(pf)) = m.get_mut(f) {
                canon_fields(pf, refs);
            }
        }
    }
    Value::Object(o)
}

fn with_fields(v: &Value, refs: &Refs, keys: &[&str]) -> Value {
    let Some(o) = v.as_object() else { return v.clone() };
    let mut o = o.clone();
    for k in keys {
        if let Some(Value::Object(pf)) = o.get_mut(*k) {
            canon_fields(pf, refs);
        }
    }
    Value::Object(o)
}

/// 改写一个 `privateFields`/`setupFields` 映射（值为 `FieldValueDto`）。
fn canon_fields(fields: &mut Map<String, Value>, refs: &Refs) {
    fields.retain(|_, fv| !is_default_field(fv));
    for fv in fields.values_mut() {
        let Some(o) = fv.as_object_mut() else { continue };
        let kind = o.get("kind").and_then(Value::as_str).unwrap_or("").to_owned();
        match kind.as_str() {
            "CardHandle" => map_key(o, "intValue", |x| refs.card(x)),
            "CreatureHandle" => map_key(o, "intValue", |x| refs.creature(x)),
            "CardHandleArray" => map_array(o, "intArrayValue", |x| refs.card(x)),
            "CreatureHandleArray" => map_array(o, "intArrayValue", |x| refs.creature(x)),
            "CardIntMap" => map_entries(o, "cardIntMapValue", "cardHandle", |x| refs.card(x), true),
            "CreatureDecimalMap" => map_entries(o, "creatureDecimalMapValue", "creatureHandle", |x| refs.creature(x), true),
            "CardPairArray" => {
                map_entries(o, "cardPairArrayValue", "originalCardHandle", |x| refs.card(x), false);
                map_entries(o, "cardPairArrayValue", "cloneCardHandle", |x| refs.card(x), false);
            }
            _ => {}
        }
    }
}

/// `FieldValueDto` 是否为该 kind 的默认值（见模块注释）。柄类（CardHandle/CreatureHandle）不算。
fn is_default_field(fv: &Value) -> bool {
    let Some(o) = fv.as_object() else { return false };
    let empty_arr = |k: &str| o.get(k).is_none_or(|v| v.is_null() || v.as_array().is_some_and(Vec::is_empty));
    let zero = |k: &str| {
        o.get(k).is_none_or(|v| v.is_null() || v.as_f64() == Some(0.0) || v.as_str().is_some_and(|s| s.parse::<f64>() == Ok(0.0)))
    };
    match o.get("kind").and_then(Value::as_str).unwrap_or("") {
        "Int" => zero("intValue"),
        "Decimal" => zero("decimalValue"),
        "Bool" => o.get("boolValue").is_none_or(|v| v.is_null() || v == &Value::Bool(false)),
        "NullableInt" => o.get("intValue").is_none_or(Value::is_null),
        "String" => o.get("stringValue").is_none_or(|v| v.is_null() || v.as_str() == Some("")),
        "IntArray" | "CardHandleArray" | "CreatureHandleArray" => empty_arr("intArrayValue"),
        "CardIntMap" => empty_arr("cardIntMapValue"),
        "CreatureDecimalMap" => empty_arr("creatureDecimalMapValue"),
        "CardPairArray" => empty_arr("cardPairArrayValue"),
        // 空柄：抓取器写 intValue=null，Rust 导入时 `unwrap_or(0)` 变成柄 0 再导出 0（M1 往返实测）。
        // 柄从 1 编起，0 不指向任何东西；读取方是否把 0 当成「无」是 Rust 内核自己的事，错了会在别处（如格挡）暴露。
        "CardHandle" | "CreatureHandle" => zero("intValue"),
        _ => false,
    }
}

fn map_key(o: &mut Map<String, Value>, key: &str, f: impl Fn(&Value) -> Value) {
    if let Some(x) = o.get_mut(key) {
        *x = f(x);
    }
}

fn map_array(o: &mut Map<String, Value>, key: &str, f: impl Fn(&Value) -> Value) {
    if let Some(Value::Array(a)) = o.get_mut(key) {
        for x in a.iter_mut() {
            *x = f(x);
        }
    }
}

/// 改写对象数组里每个元素的 `field`；`sort` 时再按改写后的该字段排序（Map 语义，顺序无意义）。
fn map_entries(o: &mut Map<String, Value>, key: &str, field: &str, f: impl Fn(&Value) -> Value, sort: bool) {
    if let Some(Value::Array(a)) = o.get_mut(key) {
        for e in a.iter_mut() {
            if let Some(x) = e.as_object_mut().and_then(|eo| eo.get_mut(field)) {
                *x = f(x);
            }
        }
        if sort {
            a.sort_by_cached_key(|e| serde_json::to_string(&e[field]).unwrap_or_default());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::diff_state::diff_values;
    use serde_json::json;

    fn card(h: i64, id: &str, upg: i64, deck: Option<i64>) -> Value {
        json!({"handle": h, "cardId": id, "upgradeLevel": upg, "deckCardHandle": deck, "baseEnergyCost": 1,
               "localKeywords": ["Exhaust", "Ethereal"]})
    }

    /// 同一局面，抓取器编号（牌 1..，生物 1..）与 Rust 沿用的另一套编号。
    fn state(card_base: i64, cre_base: i64, creature_order_swapped: bool) -> Value {
        let (d1, d2, h1, h2) = (card_base, card_base + 1, card_base + 2, card_base + 3);
        let (pl, m1, m2) = (cre_base, cre_base + 1, cre_base + 2);
        let mut creatures = vec![
            json!({"handle": pl, "combatId": 0, "isPlayer": true, "currentHp": 70, "powers": []}),
            json!({"handle": m1, "combatId": 1, "isPlayer": false, "monsterId": "MONSTER.NIBBIT", "currentHp": 40,
                   "powers": [{"powerId": "POWER.WEAK_POWER", "amount": 2, "applierCreatureHandle": pl}]}),
            json!({"handle": m2, "combatId": 2, "isPlayer": false, "monsterId": "MONSTER.NIBBIT", "currentHp": 30, "powers": []}),
        ];
        if creature_order_swapped {
            creatures.swap(1, 2);
        }
        json!({
            "nextCreatureId": 3,
            "cards": [card(d1, "CARD.STRIKE", 0, None), card(d2, "CARD.DEFEND", 1, None),
                      card(h1, "CARD.STRIKE", 0, Some(d1)), card(h2, "CARD.DEFEND", 1, Some(d2))],
            "player": {"energy": 3, "handHandles": [h1], "drawHandles": [h2], "discardHandles": [],
                       "exhaustHandles": [], "playHandles": [], "deckHandles": [d1, d2]},
            "creatures": creatures,
            "enemyHandles": [m1, m2],
            "damageHistory": [{"receiverCreatureHandle": m1, "dealerCreatureHandle": pl,
                               "originalTargetCreatureHandle": m1, "cardSourceHandle": h1, "unblockedDamage": 6}],
            "relics": [{"relicId": "RELIC.X", "privateFields": {
                "lastCard": {"kind": "CardHandle", "intValue": h2},
                "seen": {"kind": "CardIntMap", "cardIntMapValue": [{"cardHandle": h2, "value": 1}, {"cardHandle": h1, "value": 2}]}}}]
        })
    }

    fn canon(v: &Value) -> Value {
        Value::Object(canonicalize(v.as_object().unwrap()))
    }

    #[test]
    fn host_only_keys_are_dropped() {
        let mut v = state(1, 1, false);
        v["actIndex"] = json!(2);
        v["nextCardHandle"] = json!(99);
        assert_eq!(canon(&v), canon(&state(1, 1, false)));
    }

    #[test]
    fn renumbered_handles_compare_equal() {
        let a = canon(&state(1, 1, false));
        let b = canon(&state(40, 7, true));
        let d = diff_values(&a, &b);
        assert!(d.is_empty(), "{:?}", d.iter().map(|d| d.path.clone()).collect::<Vec<_>>());
        // 不规范化时柄号处处不同
        assert!(!diff_values(&state(1, 1, false), &state(40, 7, true)).is_empty());
    }

    #[test]
    fn references_are_resolved_to_content() {
        let c = canon(&state(1, 1, false));
        assert!(c.get("cards").is_none());
        assert_eq!(c["player"]["hand"][0]["cardId"], "CARD.STRIKE");
        assert!(c["player"]["hand"][0].get("handle").is_none());
        assert_eq!(c["player"]["hand"][0]["deckCardHandle"], "deck[0]:CARD.STRIKE+0");
        assert_eq!(c["player"]["draw"][0]["deckCardHandle"], "deck[1]:CARD.DEFEND+1");
        assert_eq!(c["creatures"]["c1"]["powers"][0]["applierCreatureHandle"], "player");
        assert!(c["creatures"]["c1"].get("handle").is_none());
        assert_eq!(c["enemyHandles"], json!(["c1:MONSTER.NIBBIT", "c2:MONSTER.NIBBIT"]));
        assert_eq!(c["damageHistory"][0]["cardSourceHandle"], "hand[0]:CARD.STRIKE+0");
        assert_eq!(c["damageHistory"][0]["dealerCreatureHandle"], "player");
        let pf = &c["relics"][0]["privateFields"];
        assert_eq!(pf["lastCard"]["intValue"], "draw[0]:CARD.DEFEND+1");
        // CardIntMap 按引用串排序
        assert_eq!(pf["seen"]["cardIntMapValue"][0]["cardHandle"], "draw[0]:CARD.DEFEND+1");
        assert_eq!(pf["seen"]["cardIntMapValue"][1]["cardHandle"], "hand[0]:CARD.STRIKE+0");
        assert_eq!(c["nextCreatureId"], 3);
    }

    #[test]
    fn real_content_difference_is_kept() {
        let a = state(1, 1, false);
        let mut b = state(40, 7, false);
        b["cards"][2]["baseEnergyCost"] = json!(0); // 手牌里那张 Strike 的费用变了
        b["creatures"][1]["currentHp"] = json!(35);
        let d = diff_values(&canon(&a), &canon(&b));
        let paths: Vec<String> = d.iter().map(|d| d.plain_path()).collect();
        assert_eq!(paths, vec!["creatures.c1.currentHp", "player.hand[0].baseEnergyCost"]);
    }

    #[test]
    fn pile_order_and_unknown_handles_are_visible() {
        let a = state(1, 1, false);
        let mut b = state(1, 1, false);
        b["player"]["handHandles"] = json!([4]);
        b["player"]["drawHandles"] = json!([3]);
        b["damageHistory"][0]["dealerCreatureHandle"] = json!(99);
        let d = diff_values(&canon(&a), &canon(&b));
        let paths: Vec<String> = d.iter().map(|d| d.plain_path()).collect();
        assert!(paths.contains(&"player.hand[0].cardId".to_owned()), "{paths:?}");
        let dealer = d.iter().find(|d| d.plain_path() == "damageHistory[0].dealerCreatureHandle").unwrap();
        assert_eq!(dealer.b, json!("?creature#99"));
    }

    #[test]
    fn keyword_order_is_ignored_but_content_is_not() {
        let a = state(1, 1, false);
        let mut b = state(1, 1, false);
        b["cards"][0]["localKeywords"] = json!(["Ethereal", "Exhaust"]);
        assert!(diff_values(&canon(&a), &canon(&b)).is_empty());
        b["cards"][0]["localKeywords"] = json!(["Ethereal"]);
        assert!(!diff_values(&canon(&a), &canon(&b)).is_empty());
    }

    #[test]
    fn default_private_fields_equal_missing() {
        let a = state(1, 1, false);
        let mut b = state(1, 1, false);
        let pf = b["relics"][0]["privateFields"].as_object_mut().unwrap();
        pf.insert("flag".into(), json!({"kind": "Bool", "boolValue": false}));
        pf.insert("n".into(), json!({"kind": "Int", "intValue": 0}));
        pf.insert("m".into(), json!({"kind": "CardIntMap", "cardIntMapValue": []}));
        pf.insert("c".into(), json!({"kind": "CardHandle"}));
        pf.insert("c0".into(), json!({"kind": "CardHandle", "intValue": 0}));
        assert!(diff_values(&canon(&a), &canon(&b)).is_empty());
        b["relics"][0]["privateFields"]["n"] = json!({"kind": "Int", "intValue": 2});
        let d = diff_values(&canon(&a), &canon(&b));
        assert_eq!(d.len(), 1);
        assert_eq!(d[0].plain_path(), "relics[0].privateFields.n");
    }

    #[test]
    fn removed_set_and_dead_monster() {
        let mut a = state(1, 1, false);
        let mut b = state(1, 1, false);
        for s in [&mut a, &mut b] {
            s["creatures"][1]["currentHp"] = json!(0);
            s["creatures"][1]["isDetached"] = json!(true);
            s["creatures"][2]["currentHp"] = json!(0);
            s["creatures"][2]["isDetached"] = json!(true);
        }
        a["creatures"][1]["monster"] = json!({"nextMoveId": "X"});
        a["removedHandles"] = json!([2, 3]);
        b["removedHandles"] = json!([3, 2]);
        assert!(diff_values(&canon(&a), &canon(&b)).is_empty());
        // 活着的怪物 monster 照比
        a["creatures"][1]["currentHp"] = json!(5);
        b["creatures"][1]["currentHp"] = json!(5);
        assert!(!diff_values(&canon(&a), &canon(&b)).is_empty());
    }

    #[test]
    fn energy_modifiers_free_equals_set_zero_and_adjacent_adds_merge() {
        let m = |k: &str, a: i64, r: bool| json!({"kind": k, "amount": a, "isReduceOnly": r});
        // FreeThisCombat ≡ SetThisCombat 0（实测 f05-s013 那种）
        assert_eq!(canon_energy_modifiers(&[m("FreeThisCombat", 0, false)]), vec![m("SetThisCombat", 0, false)]);
        // 两条 AddUntilPlayed -1 ≡ 一条 -2（Rust 合并后的写法）
        assert_eq!(
            canon_energy_modifiers(&[m("AddUntilPlayed", -1, false), m("AddUntilPlayed", -1, false)]),
            canon_energy_modifiers(&[m("AddUntilPlayed", -2, false)])
        );
        // 和为 0 去掉
        assert!(canon_energy_modifiers(&[m("AddThisTurn", -1, false), m("AddThisTurn", 1, false)]).is_empty());
        // 不同 kind、reduceOnly、或中间隔着绝对修正：不合并（顺序与过期时机有含义）
        assert_eq!(canon_energy_modifiers(&[m("AddThisTurn", -1, false), m("AddUntilPlayed", -1, false)]).len(), 2);
        assert_eq!(canon_energy_modifiers(&[m("AddThisTurn", -1, true), m("AddThisTurn", -1, false)]).len(), 2);
        assert_eq!(
            canon_energy_modifiers(&[m("AddThisTurn", -1, false), m("SetThisTurn", 1, false), m("AddThisTurn", -1, false)]).len(),
            3
        );
        // 绝对修正的 amount 不同仍是差异
        assert_ne!(canon_energy_modifiers(&[m("SetThisCombat", 1, false)]), canon_energy_modifiers(&[m("FreeThisCombat", 0, false)]));
        // 规范化挂在牌上
        let mut a = state(1, 1, false);
        let mut b = state(1, 1, false);
        a["cards"][2]["localEnergyModifiers"] = json!([m("FreeThisCombat", 0, false)]);
        b["cards"][2]["localEnergyModifiers"] = json!([m("SetThisCombat", 0, false)]);
        assert!(diff_values(&canon(&a), &canon(&b)).is_empty());
        b["cards"][2]["localEnergyModifiers"] = json!([m("SetThisTurn", 0, false)]);
        assert!(!diff_values(&canon(&a), &canon(&b)).is_empty());
    }

    #[test]
    fn damage_history_is_a_multiset_but_content_still_counts() {
        let mut a = state(1, 1, false);
        let e1 = json!({"receiverCreatureHandle": 1, "dealerCreatureHandle": 2, "unblockedDamage": 5});
        let e2 = json!({"receiverCreatureHandle": 3, "dealerCreatureHandle": 2, "unblockedDamage": 0});
        a["damageHistory"] = json!([e1.clone(), e2.clone()]);
        let mut b = state(1, 1, false);
        b["damageHistory"] = json!([e2.clone(), e1.clone()]);
        assert!(diff_values(&canon(&a), &canon(&b)).is_empty());
        // dealer 为空是内容差异，照报
        let mut e1n = e1.clone();
        e1n["dealerCreatureHandle"] = Value::Null;
        b["damageHistory"] = json!([e2, e1n]);
        assert!(!diff_values(&canon(&a), &canon(&b)).is_empty());
    }

    #[test]
    fn off_pile_cards_are_sorted_by_content() {
        let mut a = state(1, 1, false);
        a["cards"].as_array_mut().unwrap().push(card(9, "CARD.Z", 0, None));
        a["cards"].as_array_mut().unwrap().push(card(10, "CARD.A", 0, None));
        let mut b = state(20, 1, false);
        b["cards"].as_array_mut().unwrap().push(card(50, "CARD.A", 0, None));
        b["cards"].as_array_mut().unwrap().push(card(51, "CARD.Z", 0, None));
        let (ca, cb) = (canon(&a), canon(&b));
        assert_eq!(ca["offPileCards"][0]["cardId"], "CARD.A");
        assert!(diff_values(&ca, &cb).is_empty());
    }
}
