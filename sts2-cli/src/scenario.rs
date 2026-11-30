//! 场景描述 → 根状态。
//!
//! 场景是一份手写的 JSON：角色、牌组、遗物、药水、敌人和种子。
//! ID 用内核枚举的名字（`Neutralize`、`RingOfTheSnake`、`Nibbit`），牌名后加 `+` 表示升级。

use serde::Deserialize;
use smallvec::SmallVec;
use std::sync::Arc;
use sts2_content::Sts2Content;
use sts2_kernel::commands::card as card_cmd;
use sts2_kernel::{
    BattleState, CardHandle, CardInst, CardTempFlags, CombatEngine, ContentDispatcher,
    CreatureHandle, CreatureInst, MonsterInst, PlayerCounters, PlayerInst, RelicInst,
    RootStaticContext, SemanticHistory,
};
use sts2_types::{
    CardId, CardKeywords, CardStaticFlags, CharacterId, CombatSide, GameMode, MonsterId, PileType,
    PlayerRngSet, PlayerTurnPhase, PotionId, RelicId, Rng, RoomType, RunRngSet,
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
    pub deck: Vec<String>,
    #[serde(default)]
    pub relics: Vec<RelicId>,
    #[serde(default)]
    pub potions: Vec<PotionId>,
    #[serde(default = "default_potion_slots")]
    pub potion_slots: usize,
    pub enemies: Vec<EnemySpec>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct EnemySpec {
    pub id: MonsterId,
    pub hp: i32,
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
        return Err(format!("药水 {} 瓶超过了栏位数 {}", sc.potions.len(), sc.potion_slots));
    }
    let deck = sc.deck.iter().map(|c| parse_card(c)).collect::<Result<Vec<_>, _>>()?;
    let enemies: Vec<(MonsterId, i32, String)> = sc
        .enemies
        .iter()
        .enumerate()
        .map(|(idx, e)| (e.id, e.hp, e.slot.clone().unwrap_or_else(|| format!("slot_{idx}"))))
        .collect();
    if let Some((id, hp, _)) = enemies.iter().find(|(_, hp, _)| *hp <= 0) {
        return Err(format!("敌人 {id:?} 的 hp={hp} 必须大于 0"));
    }
    let run_rngs = RunRngSet::from_string_seed(&sc.seed);
    let player_rngs = PlayerRngSet::from_seed(run_rngs.seed);
    let pc_handle = CreatureHandle(1);

    let mut cards = Vec::new();
    let mut deck_handles = Vec::new();
    for (idx, &(cid, _)) in deck.iter().enumerate() {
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
    for (idx, (mid, hp, slot)) in enemies.iter().enumerate() {
        let (mid, hp) = (*mid, *hp);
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
            max_hp: hp,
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
            encounter_is_weak: false,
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
            potion_slots: (0..sc.potion_slots).map(|i| sc.potions.get(i).copied()).collect(),
            combat_generated_potion_mask: 0,
            orb_capacity: character.base_orb_slot_count(),
            orbs: Vec::new(),
            arrows: Vec::new(),
            relics: sc
                .relics
                .iter()
                .map(|&id| RelicInst {
                    id,
                    is_wax: false,
                    is_melted: false,
                    stack_count: 1,
                    floor_added_to_deck: None,
                    private_fields: Default::default(),
                })
                .collect(),
            card_or_potion_effect_depth: 0,
        },
        cards,
        card_extensions: Vec::new(),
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
    for (h, &(cid, upgraded)) in deck_handles.iter().zip(deck.iter()) {
        if upgraded {
            card_cmd::upgrade(&mut state, &content, *h).map_err(|e| format!("升级 {cid:?}: {e}"))?;
            if state.card(*h).map_or(0, |c| c.upgrade_level) == 0 {
                return Err(format!("{cid:?} 不能升级"));
            }
        }
    }

    CombatEngine::start_combat(&mut state, &content).map_err(|e| format!("开战失败: {e}"))?;
    Ok(state)
}

