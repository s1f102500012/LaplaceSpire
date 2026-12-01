//! 场景描述 → 根状态。
//!
//! 场景是一份手写的 JSON：角色、牌组、遗物、药水、敌人和种子。
//! ID 用内核枚举的名字（`Neutralize`、`RingOfTheSnake`、`Nibbit`），牌名后加 `+` 表示升级。
//!
//! 牌和遗物除了字符串写法，还可以写成对象，表达附魔、苦痛、关键词增减、费用、入组层数、
//! 熔化/蜡制/层数与私有计数（见 [`CardObject`]、[`RelicObject`]）。这些都是「进入本场战斗前」
//! 的牌组/遗物状态：建局时写在牌组牌和遗物实例上，再由内核自己开战（开战复制战斗牌、
//! 触发遗物开战效果），与 `import_live_state` 从快照设置同样字段的表示一致。

use serde::Deserialize;
use serde_json::Value;
use smallvec::SmallVec;
use std::collections::BTreeMap;
use std::sync::Arc;
use sts2_content::Sts2Content;
use sts2_kernel::commands::card as card_cmd;
use sts2_kernel::state::AfflictionInst;
use sts2_kernel::{
    ArrowSlotInst, BattleState, CardExtension, CardHandle, CardInst, CardTempFlags, CombatEngine,
    ContentDispatcher, CreatureHandle, CreatureInst, EnchantmentInst, FieldMap, FieldValue,
    MonsterInst, PlayerCounters, PlayerInst, RelicInst, RootStaticContext, SemanticHistory,
    sym_cow,
};
use sts2_types::{
    AfflictionId, ArrowStatus, CardId, CardKeywords, CardStaticFlags, CharacterId, CombatSide, Dec,
    EnchantmentId, EnchantmentStatus, GameMode, MonsterId, PileType, PlayerRngSet,
    PlayerTurnPhase, PotionId, RelicId, Rng, RoomType, RunRngSet,
};

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Scenario {
    pub seed: String,
    pub character: CharacterId,
    #[serde(default)]
    pub ascension: u8,
    #[serde(default = "default_room_type")]
    pub room_type: RoomType,
    #[serde(default)]
    pub encounter_id: Option<String>,
    /// 缺省为 false；遭遇 ID 以 `_WEAK` 结尾时总是 true（与内核 `import_live_state` 的规则一致）。
    #[serde(default)]
    pub encounter_is_weak: bool,
    #[serde(default)]
    pub act_index: i32,
    #[serde(default = "default_total_floor")]
    pub total_floor: i32,
    #[serde(default)]
    pub current_hp: Option<i32>,
    #[serde(default)]
    pub max_hp: Option<i32>,
    #[serde(default)]
    pub max_energy: Option<i32>,
    #[serde(default)]
    pub gold: i32,
    pub deck: Vec<CardEntry>,
    #[serde(default)]
    pub relics: Vec<RelicEntry>,
    /// 按栏位写，`null` 表示空栏位（可以排在药水前面）。
    #[serde(default)]
    pub potions: Vec<Option<PotionId>>,
    #[serde(default = "default_potion_slots")]
    pub potion_slots: usize,
    pub enemies: Vec<EnemySpec>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct EnemySpec {
    pub id: MonsterId,
    pub hp: i32,
    /// 最大生命，缺省同 `hp`。
    #[serde(default)]
    pub max_hp: Option<i32>,
    #[serde(default)]
    pub slot: Option<String>,
}

fn default_room_type() -> RoomType {
    RoomType::Monster
}
fn default_total_floor() -> i32 {
    1
}
fn default_potion_slots() -> usize {
    3
}

/// 牌组里的一张牌：`"Bash+"` 或 [`CardObject`]。
#[derive(Clone, Debug)]
pub enum CardEntry {
    Name(String),
    Object(Box<CardObject>),
}

/// 牌的对象写法。除 `id` 外都可省略，省略时与字符串写法相同。
#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct CardObject {
    /// 卡牌 ID；可以带一个 `+`（等于 `upgrades: 1`，不能再写 `upgrades`）。
    pub id: String,
    #[serde(default)]
    pub upgrades: Option<u8>,
    #[serde(default)]
    pub enchantment: Option<EnchantmentSpec>,
    #[serde(default)]
    pub affliction: Option<AfflictionSpec>,
    /// 额外加上的关键词（`Exhaust` `Ethereal` `Innate` `Retain` `Sly` `Unplayable` `Eternal`），
    /// 记在 `keywords_added_from_outside`。
    #[serde(default)]
    pub keywords_added: Vec<String>,
    /// 额外去掉的关键词，记在 `keywords_removed_from_outside`。
    #[serde(default)]
    pub keywords_removed: Vec<String>,
    /// 升级之后的基础能量费用（`base_energy_cost`）；X 费牌不能写。
    #[serde(default)]
    pub energy_cost: Option<i32>,
    /// 入组层数，缺省 1。
    #[serde(default)]
    pub floor_added_to_deck: Option<i32>,
    /// 牌的私有字段（写在牌扩展上），键名用内核的写法 `<卡牌ID>.<字段>`，值见 [`field_value`]。
    #[serde(default)]
    pub private_fields: BTreeMap<String, Value>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct EnchantmentSpec {
    pub id: EnchantmentId,
    pub amount: i32,
    #[serde(default = "default_enchantment_status")]
    pub status: EnchantmentStatus,
    #[serde(default)]
    pub private_fields: BTreeMap<String, Value>,
}

fn default_enchantment_status() -> EnchantmentStatus {
    EnchantmentStatus::Normal
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct AfflictionSpec {
    pub id: AfflictionId,
    pub amount: i32,
}

/// 一件遗物：`"Anchor"` 或 [`RelicObject`]。
#[derive(Clone, Debug)]
pub enum RelicEntry {
    Id(RelicId),
    Object(Box<RelicObject>),
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct RelicObject {
    pub id: RelicId,
    #[serde(default)]
    pub is_melted: bool,
    #[serde(default)]
    pub is_wax: bool,
    #[serde(default = "default_stack_count")]
    pub stack_count: i32,
    #[serde(default)]
    pub floor_added_to_deck: Option<i32>,
    /// 进入本场战斗前的私有计数/状态，键名用内核的写法 `<遗物ID>.<字段>`，值见 [`field_value`]。
    #[serde(default)]
    pub private_fields: BTreeMap<String, Value>,
}

fn default_stack_count() -> i32 {
    1
}

impl<'de> Deserialize<'de> for CardEntry {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        use serde::de::Error;
        match Value::deserialize(d)? {
            Value::String(s) => Ok(CardEntry::Name(s)),
            v @ Value::Object(_) => {
                let text = v.to_string();
                serde_json::from_value(v)
                    .map(|o| CardEntry::Object(Box::new(o)))
                    .map_err(|e| D::Error::custom(format!("牌 {text}: {e}")))
            }
            other => Err(D::Error::custom(format!("牌要写成字符串或对象，不能是 {other}"))),
        }
    }
}

impl<'de> Deserialize<'de> for RelicEntry {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        use serde::de::Error;
        let v = Value::deserialize(d)?;
        let text = v.to_string();
        match v {
            Value::String(_) => serde_json::from_value(v)
                .map(RelicEntry::Id)
                .map_err(|_| D::Error::custom(format!("不认识的遗物 ID: {text}"))),
            Value::Object(_) => serde_json::from_value(v)
                .map(|o| RelicEntry::Object(Box::new(o)))
                .map_err(|e| D::Error::custom(format!("遗物 {text}: {e}"))),
            other => Err(D::Error::custom(format!("遗物要写成字符串或对象，不能是 {other}"))),
        }
    }
}

/// 私有字段的值：整数 → `Int`，布尔 → `Bool`，字符串 → `String`，`null` → `NullableInt(None)`，
/// 整数数组 → `IntArray`；`{"nullableInt": n}` → `NullableInt(Some(n))`，`{"decimal": "1.5"}` → `Decimal`。
/// 牌柄、生物柄类的字段在场景里没有意义，不支持。
pub fn field_value(key: &str, v: &Value) -> Result<FieldValue, String> {
    let bad = || format!("私有字段 {key} 的值 {v} 不支持（整数/布尔/字符串/null/整数数组/{{\"nullableInt\": n}}/{{\"decimal\": \"x\"}}）");
    Ok(match v {
        Value::Bool(b) => FieldValue::Bool(*b),
        Value::String(s) => FieldValue::String(s.clone()),
        Value::Null => FieldValue::NullableInt(None),
        Value::Number(n) => FieldValue::Int(n.as_i64().and_then(|x| i32::try_from(x).ok()).ok_or_else(bad)?),
        Value::Array(a) => FieldValue::IntArray(
            a.iter()
                .map(|x| x.as_i64().and_then(|x| i32::try_from(x).ok()))
                .collect::<Option<Vec<_>>>()
                .ok_or_else(bad)?,
        ),
        Value::Object(o) if o.len() == 1 => match o.iter().next() {
            Some((k, Value::Number(n))) if k == "nullableInt" => {
                FieldValue::NullableInt(Some(n.as_i64().and_then(|x| i32::try_from(x).ok()).ok_or_else(bad)?))
            }
            Some((k, Value::String(d))) if k == "decimal" => {
                FieldValue::Decimal(serde_json::from_value::<Dec>(Value::String(d.clone())).map_err(|_| bad())?)
            }
            _ => return Err(bad()),
        },
        Value::Object(_) => return Err(bad()),
    })
}

/// 私有字段表：键必须以 `<owner>.` 开头（内核的命名规则，防止写到别的牌/遗物名下）。
fn field_map(owner: &str, what: &str, fields: &BTreeMap<String, Value>) -> Result<FieldMap, String> {
    let mut m = FieldMap::new();
    for (k, v) in fields {
        let ok = k.strip_prefix(owner).is_some_and(|rest| rest.starts_with('.') && rest.len() > 1);
        if !ok {
            return Err(format!("{what} 的私有字段名 {k} 必须写成 {owner}.<字段>"));
        }
        m.insert(sym_cow(k), field_value(k, v)?);
    }
    Ok(m)
}

fn parse_keywords(names: &[String], what: &str) -> Result<CardKeywords, String> {
    let mut out = CardKeywords::empty();
    for n in names {
        out |= CardKeywords::from_keyword_name(n).ok_or_else(|| {
            format!("{what}: 不认识的关键词 {n}（可用 Exhaust Ethereal Innate Retain Sly Unplayable Eternal）")
        })?;
    }
    Ok(out)
}

/// 一张牌解析后的建局参数。
struct DeckCard {
    id: CardId,
    upgrades: u8,
    obj: Option<Box<CardObject>>,
}

fn parse_entry(e: &CardEntry) -> Result<DeckCard, String> {
    match e {
        CardEntry::Name(s) => {
            let (id, up) = parse_card(s)?;
            Ok(DeckCard { id, upgrades: u8::from(up), obj: None })
        }
        CardEntry::Object(o) => {
            let (id, plus) = parse_card(&o.id)?;
            let upgrades = match (plus, o.upgrades) {
                (true, Some(_)) => return Err(format!("牌 {}: 带 + 时不能再写 upgrades", o.id)),
                (true, None) => 1,
                (false, n) => n.unwrap_or(0),
            };
            Ok(DeckCard { id, upgrades, obj: Some(o.clone()) })
        }
    }
}

fn build_relic(e: &RelicEntry) -> Result<RelicInst, String> {
    let content = Sts2Content;
    let (id, o) = match e {
        RelicEntry::Id(id) => (*id, None),
        RelicEntry::Object(o) => (o.id, Some(o)),
    };
    content.relic_meta(id).map_err(|e| format!("遗物 {id:?}: {e}"))?;
    let Some(o) = o else {
        return Ok(RelicInst {
            id,
            is_wax: false,
            is_melted: false,
            stack_count: 1,
            floor_added_to_deck: None,
            private_fields: Default::default(),
        });
    };
    if o.stack_count < 1 {
        return Err(format!("遗物 {id:?}: stackCount={} 必须 ≥ 1", o.stack_count));
    }
    Ok(RelicInst {
        id,
        is_wax: o.is_wax,
        is_melted: o.is_melted,
        stack_count: o.stack_count,
        floor_added_to_deck: o.floor_added_to_deck,
        private_fields: field_map(&format!("{id:?}"), &format!("遗物 {id:?}"), &o.private_fields)?,
    })
}

/// 把牌的对象写法落到牌组牌上：关键词、苦痛、入组层数直接写在牌上；附魔与私有字段写进
/// 牌扩展（与 `import_live_state` 相同，只有非空时才分配扩展）。费用在升级之后另行处理。
fn apply_card_object(
    card: &mut CardInst,
    exts: &mut Vec<CardExtension>,
    o: &CardObject,
    cid: CardId,
) -> Result<(), String> {
    let what = format!("牌 {}", o.id);
    let added = parse_keywords(&o.keywords_added, &what)?;
    let removed = parse_keywords(&o.keywords_removed, &what)?;
    if added.intersects(removed) {
        return Err(format!("{what}: 同一个关键词不能既加又去"));
    }
    card.keywords_added_from_outside = added;
    card.keywords_removed_from_outside = removed;
    if let Some(cost) = o.energy_cost {
        if card.temp_flags.contains(CardTempFlags::COSTS_X_ENERGY) {
            return Err(format!("{what}: X 费牌不能写 energyCost"));
        }
        if !(0..=i32::from(i16::MAX)).contains(&cost) {
            return Err(format!("{what}: energyCost={cost} 必须 ≥ 0"));
        }
        if card.canonical_base_energy_cost < 0 {
            return Err(format!("{what}: 这张牌没有能量费用（不能打出），不能写 energyCost"));
        }
    }
    if let Some(f) = o.floor_added_to_deck {
        card.floor_added_to_deck = sts2_kernel::OptI16::some(f);
    }
    if let Some(a) = &o.affliction {
        card.affliction = Some(AfflictionInst { id: a.id, amount: a.amount });
    }
    let mut ext = CardExtension::default();
    if let Some(e) = &o.enchantment {
        ext.enchantment = Some(EnchantmentInst {
            id: e.id,
            amount: e.amount,
            status: e.status,
            private_fields: field_map(&format!("{:?}", e.id), &format!("{what} 的附魔"), &e.private_fields)?,
        });
    }
    ext.private_fields = field_map(&format!("{cid:?}"), &what, &o.private_fields)?;
    if ext.enchantment.is_some() || !ext.private_fields.is_empty() {
        card.ext_index = Some(exts.len() as u32);
        exts.push(ext);
    }
    Ok(())
}

/// `"Bash"` → (Bash, 未升级)；`"Bash+"` → (Bash, 升级)。
fn parse_card(spec: &str) -> Result<(CardId, bool), String> {
    let (name, upgraded) = match spec.strip_suffix('+') {
        Some(n) => (n, true),
        None => (spec, false),
    };
    serde_json::from_value::<CardId>(serde_json::Value::String(name.to_owned()))
        .map(|id| (id, upgraded))
        .map_err(|_| format!("不认识的卡牌 ID: {name}（原写法 \"{spec}\"，升级只支持一个 +）"))
}

/// 按场景描述建出一个已经开战、抽完第一手牌的根状态。
///
/// 建局骨架来自上游 `sts2-search/tests/bench_throughput.rs` 的 `build_custom_bench_combat`，
/// 这里只把写死的部分换成场景字段。
pub fn build(sc: &Scenario) -> Result<BattleState, String> {
    let content = Sts2Content;
    let character = sc.character;
    let max_hp = sc.max_hp.unwrap_or_else(|| character.starting_hp());
    let current_hp = sc.current_hp.unwrap_or(max_hp);
    if current_hp <= 0 || current_hp > max_hp {
        return Err(format!("currentHp={current_hp} 必须在 1..={max_hp} 之间"));
    }
    if sc.enemies.is_empty() {
        return Err("enemies 不能为空".to_owned());
    }
    if sc.potions.len() > sc.potion_slots {
        return Err(format!("药水栏位写了 {} 个，超过了栏位数 {}", sc.potions.len(), sc.potion_slots));
    }
    let deck = sc.deck.iter().map(parse_entry).collect::<Result<Vec<_>, _>>()?;
    let enemies: Vec<(MonsterId, i32, i32, String)> = sc
        .enemies
        .iter()
        .enumerate()
        .map(|(idx, e)| (e.id, e.hp, e.max_hp.unwrap_or(e.hp), e.slot.clone().unwrap_or_else(|| format!("slot_{idx}"))))
        .collect();
    if let Some((id, hp, _, _)) = enemies.iter().find(|(_, hp, _, _)| *hp <= 0) {
        return Err(format!("敌人 {id:?} 的 hp={hp} 必须大于 0"));
    }
    if let Some((id, hp, max, _)) = enemies.iter().find(|(_, hp, max, _)| hp > max) {
        return Err(format!("敌人 {id:?} 的 hp={hp} 超过了 maxHp={max}"));
    }
    let relics = sc.relics.iter().map(build_relic).collect::<Result<Vec<_>, _>>()?;
    let run_rngs = RunRngSet::from_string_seed(&sc.seed);
    let player_rngs = PlayerRngSet::from_seed(run_rngs.seed);
    let pc_handle = CreatureHandle(1);

    let mut cards = Vec::new();
    let mut card_extensions = Vec::new();
    let mut deck_handles = Vec::new();
    for (idx, dc) in deck.iter().enumerate() {
        let cid = dc.id;
        let meta = content.card_meta(cid).map_err(|e| format!("卡牌 {cid:?}: {e}"))?;
        let mut temp_flags = CardTempFlags::empty();
        if meta.flags.contains(CardStaticFlags::IS_X_ENERGY_COST) {
            temp_flags |= CardTempFlags::COSTS_X_ENERGY;
        }
        let h = CardHandle((idx + 1) as u32);
        deck_handles.push(h);
        cards.push(CardInst {
            handle: h,
            id: cid,
            upgrade_level: 0,
            canonical_base_energy_cost: meta.canonical_energy_cost as i16,
            base_energy_cost: meta.canonical_energy_cost as i16,
            captured_energy_x_value: 0,
            base_replay_count: 0,
            floor_added_to_deck: sts2_kernel::OptI16::some(1),
            deck_card_handle: sts2_kernel::OptCardHandle::some(h),
            clone_of_handle: sts2_kernel::OptCardHandle::NONE,
            temp_star_cost_override_this_turn: sts2_kernel::OptI16::NONE,
            temp_cost_override_this_turn: sts2_kernel::OptI16::NONE,
            temp_cost_override_this_turn_or_until_played: sts2_kernel::OptI16::NONE,
            temp_cost_override_this_combat: sts2_kernel::OptI16::NONE,
            local_keywords: meta.base_keywords,
            keywords_added_from_outside: CardKeywords::empty(),
            keywords_removed_from_outside: CardKeywords::empty(),
            temp_flags,
            affliction: None,
            ext_index: None,
            pile: PileType::Deck,
            removed_from_state: false,
            transform_into_after_play: None,
        });
        if let Some(o) = &dc.obj {
            apply_card_object(cards.last_mut().expect("刚推入"), &mut card_extensions, o, cid)?;
        }
    }

    let mut creatures = vec![CreatureInst {
        handle: pc_handle,
        combat_id: Some(0),
        side: CombatSide::Player,
        slot_name: None,
        is_player: true,
        pet_owner_player_index: None,
        monster_id: None,
        current_hp,
        max_hp,
        block: 0,
        cumulative_hp_lost: 0,
        is_detached: false,
        monster: None,
        has_minion_power: false,
        powers: Vec::new(),
    }];
    let mut enemy_handles = Vec::new();
    let mut encounter_slots = Vec::new();
    for (idx, (mid, hp, max_hp, slot)) in enemies.iter().enumerate() {
        let (mid, hp, max_hp) = (*mid, *hp, *max_hp);
        let eh = CreatureHandle((idx + 2) as u32);
        enemy_handles.push(eh);
        encounter_slots.push(slot.clone());
        creatures.push(CreatureInst {
            handle: eh,
            combat_id: Some((idx + 1) as u32),
            side: CombatSide::Enemy,
            slot_name: Some(std::borrow::Cow::Owned(slot.clone())),
            is_player: false,
            pet_owner_player_index: None,
            monster_id: Some(mid),
            current_hp: hp,
            max_hp,
            block: 0,
            cumulative_hp_lost: 0,
            is_detached: false,
            monster: Some(Box::new(MonsterInst {
                monster_id: mid,
                rng: Rng::from_seed(run_rngs.seed + 1 + idx as u64),
                is_performing_move: false,
                spawned_this_turn: false,
                current_state_id: std::borrow::Cow::Borrowed(""),
                next_move_id: None,
                next_move_can_transition_away: true,
                performed_first_move: false,
                state_log_ids: Vec::new(),
                transient_move_follow_up_state_id: None,
                setup_fields: Default::default(),
                private_fields: Default::default(),
            })),
            has_minion_power: false,
            powers: Vec::new(),
        });
    }

    let mut state = BattleState {
        static_ctx: Arc::new(RootStaticContext {
            encounter_id: sc.encounter_id.clone().unwrap_or_else(|| format!("SCENARIO_{}", sc.seed)),
            encounter_is_weak: sc.encounter_is_weak
                || sc.encounter_id.as_deref().is_some_and(|e| e.ends_with("_WEAK")),
            room_type: sc.room_type,
            encounter_slots,
            game_mode: GameMode::Standard,
            ascension: sc.ascension,
            character_id: character,
            dominion_id: None,
            run_model_ids: Vec::new(),
            card_generation_pools: Vec::new(),
            colorless_card_pool: Vec::new(),
            curse_card_pool: Vec::new(),
            other_character_card_pool: Vec::new(),
            tarot_card_pool: Vec::new(),
            potion_generation_pool: Vec::new(),
            transformation_pools: Vec::new(),
            map_col: 0,
            map_row: 0,
            act_index: sc.act_index,
            total_floor: sc.total_floor,
            ..Default::default()
        }),
        current_side: CombatSide::Player,
        round_number: 1,
        is_in_progress: false,
        is_starting: false,
        won: false,
        is_player_extra_turn: false,
        gold_was_stolen: false,
        battleworn_dummy_timed_out: false,
        end_player_turn_requested: false,
        card_action_boundary_depth: 0,
        next_creature_id: (enemies.len() + 1) as u32,
        initial_encounter_monster_count: enemies.len(),
        next_card_handle: (cards.len() + 1) as u32,
        next_creature_handle: (enemies.len() + 2) as u32,
        next_power_handle: 1,
        next_attack_id: 1,
        run_rngs,
        player_rngs,
        player: PlayerInst {
            creature_handle: pc_handle,
            current_hp,
            max_hp,
            block: 0,
            cumulative_hp_lost: 0,
            gold: sc.gold,
            max_energy: sc.max_energy.unwrap_or_else(|| character.max_energy()),
            base_orb_slot_count: character.base_orb_slot_count(),
            is_active_for_hooks: true,
            can_use_or_remove_potions: true,
            energy: 0,
            stars: 0,
            phase: PlayerTurnPhase::None,
            turn_number: 1,
            counters: PlayerCounters::default(),
            hand: Vec::new(),
            draw: Vec::new(),
            discard: Vec::new(),
            exhaust: Vec::new(),
            play: Vec::new(),
            deck: deck_handles.to_vec(),
            potion_slots: (0..sc.potion_slots).map(|i| sc.potions.get(i).copied().flatten()).collect(),
            combat_generated_potion_mask: 0,
            orb_capacity: character.base_orb_slot_count(),
            orbs: Vec::new(),
            // 原版 PlayerCombatState 构造时按 Character.BaseArrowSlotCount 调 GainArrow，新箭位为 Retrieved。
            arrows: (0..character.base_arrow_slot_count())
                .map(|_| ArrowSlotInst { status: ArrowStatus::Retrieved })
                .collect(),
            relics,
            card_or_potion_effect_depth: 0,
        },
        cards,
        card_extensions,
        creatures,
        power_extensions: Vec::new(),
        ally_handles: vec![pc_handle],
        enemy_handles: enemy_handles.clone(),
        escaped_handles: SmallVec::new(),
        removed_handles: SmallVec::new(),
        spawned_enemy_handles: SmallVec::from_slice(&enemy_handles),
        pet_handles: SmallVec::new(),
        attacking_creatures: SmallVec::new(),
        deferred_death_cleanup: SmallVec::new(),
        damage_history: Vec::new(),
        semantic_history: SemanticHistory::default(),
        pending: None,
        vakuu_auto_select_depth: 0,
        hook_cache: Default::default(),
        deck_dirty: Default::default(),
        relic_dirty_mask: Default::default(),
        handle_layout: Default::default(),
        card_meta_dirty: Default::default(),
        extra_clutter_hint: Default::default(),
        eot_card_cleanup_dirty: Default::default(),
    };

    // 升级在开战前做：走内核自己的升级命令，费用等随升级变化的量由它处理。
    for (h, dc) in deck_handles.iter().zip(deck.iter()) {
        let cid = dc.id;
        for n in 0..dc.upgrades {
            card_cmd::upgrade(&mut state, &content, *h).map_err(|e| format!("升级 {cid:?}: {e}"))?;
            if state.card(*h).map_or(0, |c| c.upgrade_level) != i32::from(n) + 1 {
                return Err(format!("{cid:?} 不能升级到第 {} 级", n + 1));
            }
        }
        // 显式费用在升级之后覆盖基础费用。
        if let Some(cost) = dc.obj.as_ref().and_then(|o| o.energy_cost) {
            if let Some(c) = state.card_mut(*h) {
                c.base_energy_cost = cost as i16;
            }
        }
    }

    CombatEngine::start_combat(&mut state, &content).map_err(|e| format!("开战失败: {e}"))?;
    Ok(state)
}


#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn base(deck: Value) -> Value {
        json!({
            "seed": "SCENARIO_TEST",
            "character": "Silent",
            "deck": deck,
            "enemies": [{"id": "Nibbit", "hp": 48}]
        })
    }

    fn build_json(v: Value) -> Result<BattleState, String> {
        let sc: Scenario = serde_json::from_value(v).map_err(|e| e.to_string())?;
        build(&sc)
    }

    /// 某张牌组牌在战斗里的全部副本（含牌组牌本身）。
    fn copies(state: &BattleState, deck_handle: u32) -> Vec<&CardInst> {
        state.cards.iter().filter(|c| c.deck_card_handle.get() == Some(CardHandle(deck_handle))).collect()
    }

    const FILLER: [&str; 8] = [
        "StrikeSilent", "StrikeSilent", "StrikeSilent", "StrikeSilent", "DefendSilent", "DefendSilent", "DefendSilent", "DefendSilent",
    ];

    // 原版 PlayerCombatState 构造时按 BaseArrowSlotCount 建箭位：愚者 1 个，其他角色 0 个。
    #[test]
    fn fool_starts_with_base_arrow_slot() {
        let mut v = base(json!(["StrikeFool", "StrikeFool", "DefendFool", "DefendFool", "FoolishShot"]));
        v["character"] = json!("Fool");
        let s = build_json(v).unwrap();
        assert_eq!(s.player.arrows.len(), 1);
        assert_eq!(s.player.arrows[0].status, ArrowStatus::Retrieved);
        // 边界：基础箭位为 0 的角色不建
        let s = build_json(base(json!(FILLER))).unwrap();
        assert!(s.player.arrows.is_empty());
    }

    // 导出带上幕/地图坐标与三个计数，往返后不变；不带这些字段的旧状态文件按旧规则导入。
    #[test]
    fn act_map_and_counters_round_trip_and_legacy_files_still_load() {
        use sts2_kernel::snapshot::{export_live_state, import_live_state};
        let mut v = base(json!(FILLER));
        v["actIndex"] = json!(2);
        let mut s = build_json(v).unwrap();
        {
            let ctx = Arc::make_mut(&mut s.static_ctx);
            ctx.map_col = 3;
            ctx.map_row = 5;
        }
        s.next_card_handle += 7;
        s.next_power_handle += 4;
        s.next_attack_id = 42;
        let live = export_live_state(&s).unwrap();
        let back = import_live_state(&live, &Sts2Content).unwrap();
        let ctx = &back.static_ctx;
        assert_eq!((ctx.act_index, ctx.map_col, ctx.map_row), (2, 3, 5));
        assert_eq!(back.next_card_handle, s.next_card_handle);
        assert_eq!(back.next_power_handle, s.next_power_handle);
        assert_eq!(back.next_attack_id, 42);
        // 再导出逐字相同
        let again = serde_json::to_value(export_live_state(&back).unwrap()).unwrap();
        assert_eq!(again, serde_json::to_value(&live).unwrap());

        // 边界：旧文件（没有这 6 个键）照旧：幕/坐标为 0，柄号计数按现存对象重算，攻击编号从 1 起
        let mut old = serde_json::to_value(&live).unwrap();
        for k in ["actIndex", "mapCol", "mapRow", "nextCardHandle", "nextPowerHandle", "nextAttackId"] {
            old.as_object_mut().unwrap().remove(k).expect("新导出应写这个键");
        }
        let old: sts2_kernel::snapshot::LiveStateJson = serde_json::from_value(old).unwrap();
        let legacy = import_live_state(&old, &Sts2Content).unwrap();
        let ctx = &legacy.static_ctx;
        assert_eq!((ctx.act_index, ctx.map_col, ctx.map_row), (0, 0, 0));
        let max_h = legacy.cards.iter().map(|c| c.handle.0).max().unwrap();
        assert_eq!(legacy.next_card_handle, max_h + 1);
        assert_eq!(legacy.next_attack_id, 1);
    }

    // 升级使费用下降的牌（如 BodySlam+）不应带空的 CardExtension：空扩展不改变结算，却进搜索打包，
    // 导入时又被丢弃，造成「场景直接求解」与「导出根状态再求解」展开顺序不同。
    #[test]
    fn cheaper_upgrade_leaves_no_empty_extension_and_round_trips() {
        use sts2_kernel::snapshot::{export_live_state, import_live_state};
        let mut v = base(json!(["BodySlam+", "BodySlam+", "StrikeIronclad", "StrikeIronclad", "DefendIronclad", "DefendIronclad"]));
        v["character"] = json!("Ironclad");
        let s = build_json(v).unwrap();
        assert!(s.card_extensions.is_empty(), "{:?}", s.card_extensions);
        assert!(s.cards.iter().all(|c| c.ext_index.is_none()));
        let back = import_live_state(&export_live_state(&s).unwrap(), &Sts2Content).unwrap();
        assert_eq!(back.card_extensions.len(), s.card_extensions.len());

        // 边界：本来就有扩展（附魔）的牌升级后扩展保留
        let mut v = base(json!([{"id": "BodySlam+", "enchantment": {"id": "Sharp", "amount": 1}}, "StrikeIronclad", "DefendIronclad"]));
        v["character"] = json!("Ironclad");
        let s = build_json(v).unwrap();
        assert!(copies(&s, 1).iter().all(|c| s.card_ext(c.ext_index).is_some_and(|e| e.enchantment.is_some())));
    }

    // 开局停在待选项上的状态（烤手套 ToastyMittens 回合开始要选牌）可以导出：导入后待选项与续行帧照原样，
    // 两边选同一张后导出逐字相同。
    #[test]
    fn pending_choice_at_start_round_trips_through_export() {
        use sts2_kernel::snapshot::{export_live_state, import_live_state};
        let mut v = base(json!(["StrikeNecrobinder", "StrikeNecrobinder", "StrikeNecrobinder", "DefendNecrobinder", "DefendNecrobinder", "DefendNecrobinder", "StrikeNecrobinder", "DefendNecrobinder"]));
        v["character"] = json!("Necrobinder");
        v["relics"] = json!(["ToastyMittens"]);
        let mut s = build_json(v).unwrap();
        assert!(s.pending.is_some(), "场景应停在烤手套的选择上");
        let content = sts2_content::Sts2Content;
        let live = export_live_state(&s).unwrap();
        assert!(live.pending_continuation.is_some());
        let text = serde_json::to_string(&live).unwrap();
        let mut t = import_live_state(&serde_json::from_str(&text).unwrap(), &content).unwrap();
        assert_eq!(t.pending, s.pending);
        assert_eq!(serde_json::to_value(export_live_state(&t).unwrap()).unwrap(), serde_json::to_value(&live).unwrap());
        let a = sts2_kernel::CombatEngine::resume_choice(&mut s, &content, &[0]).unwrap();
        let b = sts2_kernel::CombatEngine::resume_choice(&mut t, &content, &[0]).unwrap();
        assert_eq!(a, b);
        assert_eq!(
            serde_json::to_value(export_live_state(&s).unwrap()).unwrap(),
            serde_json::to_value(export_live_state(&t).unwrap()).unwrap()
        );
        assert!(export_live_state(&s).unwrap().pending_continuation.is_none());
    }

    #[test]
    fn string_form_has_no_extensions() {
        let s = build_json(base(json!(FILLER))).unwrap();
        assert!(s.card_extensions.is_empty());
        assert!(s.cards.iter().all(|c| c.ext_index.is_none() && c.affliction.is_none()));
        assert!(!s.static_ctx.encounter_is_weak);
    }

    #[test]
    fn card_object_sets_enchantment_affliction_keywords_cost_and_floor() {
        let mut deck: Vec<Value> = FILLER.iter().map(|s| json!(s)).collect();
        deck.insert(0, json!({
            "id": "Neutralize+",
            "enchantment": {"id": "Sharp", "amount": 2},
            "affliction": {"id": "Hexed", "amount": 1},
            "keywordsAdded": ["Ethereal"],
            "floorAddedToDeck": 7
        }));
        deck.insert(1, json!({"id": "Survivor", "upgrades": 1, "energyCost": 0, "keywordsRemoved": ["Exhaust"]}));
        deck.insert(2, json!({"id": "GeneticAlgorithm", "privateFields": {"GeneticAlgorithm._currentBlock": 22, "GeneticAlgorithm._increasedBlock": 21}}));
        let s = build_json(base(json!(deck))).unwrap();

        let all = copies(&s, 1);
        assert!(all.len() >= 2, "牌组牌 + 战斗副本");
        for c in &all {
            assert_eq!(c.upgrade_level, 1);
            let e = s.card_ext(c.ext_index).and_then(|x| x.enchantment.as_ref()).expect("附魔跟着复制进战斗");
            assert_eq!((e.id, e.amount, e.status), (EnchantmentId::Sharp, 2, EnchantmentStatus::Normal));
            assert_eq!(c.affliction.map(|a| (a.id, a.amount)), Some((AfflictionId::Hexed, 1)));
            assert!(c.keywords_added_from_outside.contains(CardKeywords::ETHEREAL));
            assert_eq!(c.floor_added_to_deck.get(), Some(7));
        }
        for c in copies(&s, 2) {
            assert_eq!(c.upgrade_level, 1);
            assert_eq!(c.base_energy_cost, 0);
            assert!(c.keywords_removed_from_outside.contains(CardKeywords::EXHAUST));
        }
        for c in copies(&s, 3) {
            let pf = &s.card_ext(c.ext_index).expect("私有字段在扩展上").private_fields;
            assert_eq!(pf.get("GeneticAlgorithm._currentBlock"), Some(&FieldValue::Int(22)));
            assert_eq!(pf.get("GeneticAlgorithm._increasedBlock"), Some(&FieldValue::Int(21)));
        }
    }

    #[test]
    fn card_object_errors_are_clear() {
        let bad = |card: Value| build_json(base(json!([card, "StrikeSilent"]))).unwrap_err();
        assert!(bad(json!({"id": "Neutralize", "enchantment": {"id": "NoSuch", "amount": 1}})).contains("NoSuch"));
        assert!(bad(json!({"id": "Neutralize", "enchantment": {"id": "Sharp"}})).contains("amount"));
        assert!(bad(json!({"id": "Neutralize", "keywordsAdded": ["Retain"], "keywordsRemoved": ["Retain"]})).contains("既加又去"));
        assert!(bad(json!({"id": "Neutralize", "keywordsAdded": ["Flying"]})).contains("不认识的关键词 Flying"));
        assert!(bad(json!({"id": "Neutralize", "privateFields": {"Survivor._x": 1}})).contains("必须写成 Neutralize.<字段>"));
        assert!(bad(json!({"id": "Neutralize", "privateFields": {"Neutralize._x": 1.5}})).contains("不支持"));
        assert!(bad(json!({"id": "Neutralize+", "upgrades": 1})).contains("不能再写 upgrades"));
        assert!(bad(json!({"id": "Neutralize", "upgrades": 2})).contains("不能升级到第 2 级"));
        assert!(bad(json!({"id": "Neutralize", "energyCost": -1})).contains("energyCost"));
        assert!(bad(json!({"id": "Neutralize", "colour": "red"})).contains("colour"));
        assert!(bad(json!(3)).contains("字符串或对象"));
    }

    #[test]
    fn relic_object_sets_flags_and_private_fields() {
        let mut v = base(json!(FILLER));
        v["relics"] = json!([
            "RingOfTheSnake",
            {"id": "Nunchaku", "isWax": true, "isMelted": true, "stackCount": 2, "floorAddedToDeck": 5,
             "privateFields": {"Nunchaku._attacksPlayed": 9}},
            {"id": "VenerableTeaSet", "privateFields": {"VenerableTeaSet._isArmed": true}}
        ]);
        let s = build_json(v).unwrap();
        let n = s.player.relics.iter().find(|r| r.id == RelicId::Nunchaku).unwrap();
        assert!(n.is_wax && n.is_melted);
        assert_eq!((n.stack_count, n.floor_added_to_deck), (2, Some(5)));
        assert_eq!(n.private_fields.get("Nunchaku._attacksPlayed"), Some(&FieldValue::Int(9)));
        // 茶具「下一场战斗开局多 2 能量」在第 1 回合能量重置时兑现一次，标志随即清掉（不重复）
        let t = s.player.relics.iter().find(|r| r.id == RelicId::VenerableTeaSet).unwrap();
        assert_eq!(t.private_fields.get("VenerableTeaSet._isArmed"), Some(&FieldValue::Bool(false)));
        let plain = build_json(base(json!(FILLER))).unwrap();
        assert_eq!(s.player.energy, plain.player.energy + 2);

        let mut v = base(json!(FILLER));
        v["relics"] = json!([{"id": "Nunchaku", "stackCount": 0}]);
        assert!(build_json(v.clone()).unwrap_err().contains("stackCount"));
        v["relics"] = json!([{"id": "Nunchaku", "privateFields": {"Anchor._x": 1}}]);
        assert!(build_json(v.clone()).unwrap_err().contains("Nunchaku.<字段>"));
        v["relics"] = json!(["NoSuchRelic"]);
        assert!(build_json(v).unwrap_err().contains("NoSuchRelic"));
    }

    #[test]
    fn potions_by_slot_allow_gaps() {
        let mut v = base(json!(FILLER));
        v["potions"] = json!([null, "FirePotion", null]);
        let s = build_json(v.clone()).unwrap();
        assert_eq!(s.player.potion_slots.as_slice(), [None, Some(PotionId::FirePotion), None]);
        v["potions"] = json!([null, null, null, "FirePotion"]);
        assert!(build_json(v).unwrap_err().contains("超过了栏位数"));
    }

    #[test]
    fn weak_encounter_flag_and_enemy_max_hp() {
        let mut v = base(json!(FILLER));
        v["encounterId"] = json!("NIBBITS_WEAK");
        v["enemies"] = json!([{"id": "Nibbit", "hp": 30, "maxHp": 48}]);
        let s = build_json(v.clone()).unwrap();
        assert!(s.static_ctx.encounter_is_weak);
        let e = s.creatures.iter().find(|c| c.monster_id == Some(MonsterId::Nibbit)).unwrap();
        assert_eq!((e.current_hp, e.max_hp), (30, 48));

        v["encounterId"] = json!("NIBBITS_NORMAL");
        v["encounterIsWeak"] = json!(true);
        assert!(build_json(v.clone()).unwrap().static_ctx.encounter_is_weak);
        v["enemies"] = json!([{"id": "Nibbit", "hp": 50, "maxHp": 48}]);
        assert!(build_json(v).unwrap_err().contains("超过了 maxHp"));
    }
}
