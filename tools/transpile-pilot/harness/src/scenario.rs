//! 随机局面：建局骨架照 `sts2-cli/src/scenario.rs`（同一工程的代码），在开战后再随机加能力、格挡、消耗堆与本回合历史。

use smallvec::SmallVec;
use std::sync::Arc;
use sts2_content::Sts2Content;
use sts2_kernel::commands::{card as card_cmd, card_pile, damage, power};
use sts2_kernel::{
    BattleState, CardHandle, CardInst, CardTempFlags, CombatEngine, ContentDispatcher, CreatureHandle, CreatureInst,
    MonsterInst, PlayerCounters, PlayerInst, RootStaticContext, SemanticHistory,
};
use sts2_types::{
    CardId, CardKeywords, CardPilePosition, CardStaticFlags, CharacterId, CombatSide, Dec, GameMode, MonsterId,
    PileType, PlayerRngSet, PlayerTurnPhase, PowerId, RelicId, Rng, RoomType, RunRngSet, ValueProp,
    OrbId,
    generated_ids::{
        CARD_POOL_COLORLESS, CARD_POOL_DEFECT, CARD_POOL_FOOL, CARD_POOL_IRONCLAD, CARD_POOL_NECROBINDER,
        CARD_POOL_REGENT, CARD_POOL_SILENT,
    },
};
use sts2_kernel::commands::{arrow, gold, orb, osty};

const CHARS: &[CharacterId] = &[
    CharacterId::Ironclad, CharacterId::Silent, CharacterId::Defect, CharacterId::Regent, CharacterId::Necrobinder,
    CharacterId::Fool,
];

fn char_pool(c: CharacterId) -> &'static [CardId] {
    match c {
        CharacterId::Ironclad => CARD_POOL_IRONCLAD,
        CharacterId::Silent => CARD_POOL_SILENT,
        CharacterId::Defect => CARD_POOL_DEFECT,
        CharacterId::Regent => CARD_POOL_REGENT,
        CharacterId::Necrobinder => CARD_POOL_NECROBINDER,
        CharacterId::Fool => CARD_POOL_FOOL,
    }
}

/// 被测牌所属角色；无色、衍生、事件、状态、诅咒等牌按种子轮换六个角色（让角色专属前置条件都有机会出现）
pub fn character_for(card: CardId, seed: u64) -> CharacterId {
    for &c in CHARS {
        if char_pool(c).contains(&card) {
            return c;
        }
    }
    CHARS[(seed as usize) % CHARS.len()]
}

const ENEMIES: &[MonsterId] = &[
    MonsterId::Nibbit,
    MonsterId::ShrinkerBeetle,
    MonsterId::FuzzyWurmCrawler,
    MonsterId::Toadpole,
    MonsterId::SludgeSpinner,
    MonsterId::CorpseSlug,
    MonsterId::LeafSlimeS,
    MonsterId::TwigSlimeS,
    MonsterId::Flyconid,
    MonsterId::SnappingJaxfruit,
    MonsterId::Chomper,
    MonsterId::Inklet,
    MonsterId::Mawler,
    MonsterId::Seapunk,
    MonsterId::CubexConstruct,
];

const RELICS: &[RelicId] = &[
    RelicId::BagOfMarbles, RelicId::Vajra, RelicId::Anchor, RelicId::BurningBlood, RelicId::Kunai, RelicId::Shuriken,
    RelicId::OrnamentalFan, RelicId::LetterOpener, RelicId::CharonsAshes, RelicId::TheBoot, RelicId::PenNib,
    RelicId::Akabeko, RelicId::StrikeDummy, RelicId::HornCleat, RelicId::Nunchaku, RelicId::ArtOfWar,
    RelicId::GremlinHorn, RelicId::TungstenRod, RelicId::MummifiedHand, RelicId::Pocketwatch, RelicId::RedSkull,
    RelicId::PaperPhrog, RelicId::Brimstone, RelicId::Vambrace, RelicId::GhostSeed, RelicId::ChemicalX,
];

/// 会响应出牌、消耗、格挡、受伤、抽牌的玩家能力（让钩子分发的差异有机会显出来）
const LISTENER_POWERS: &[PowerId] = &[
    PowerId::DarkEmbracePower, PowerId::FeelNoPainPower, PowerId::RagePower, PowerId::JuggernautPower,
    PowerId::CorruptionPower, PowerId::PlatingPower, PowerId::FlameBarrierPower, PowerId::ThornsPower,
];

const EXTRA: &[CardId] = &[CardId::Wound, CardId::Dazed, CardId::Burn, CardId::Slimed, CardId::Injury];

fn ri(rng: &mut Rng, lo: i32, hi_excl: i32) -> i32 {
    rng.next_int_range(lo, hi_excl).unwrap_or(lo)
}

pub fn random_state(card: CardId, upgraded: bool, seed: u64) -> Result<(BattleState, CardHandle), String> {
    let content = Sts2Content;
    let mut rng = Rng::from_seed(seed.wrapping_mul(7919).wrapping_add(card as u64 * 104_729));
    let character = character_for(card, seed);
    let pool = char_pool(character);
    let max_hp = 80;
    let current_hp = ri(&mut rng, 30, 81);
    let mut deck: Vec<(CardId, bool)> = vec![(card, upgraded)];
    let n_other = ri(&mut rng, 6, 16);
    for _ in 0..n_other {
        let c = if ri(&mut rng, 0, 6) == 0 {
            CARD_POOL_COLORLESS[ri(&mut rng, 0, CARD_POOL_COLORLESS.len() as i32) as usize]
        } else {
            pool[ri(&mut rng, 0, pool.len() as i32) as usize]
        };
        if sts2_types::generated_card_meta(c).flags.contains(CardStaticFlags::IS_MULTIPLAYER_ONLY) {
            continue;
        }
        deck.push((c, ri(&mut rng, 0, 3) == 0));
    }
    for _ in 0..ri(&mut rng, 0, 3) {
        deck.push((EXTRA[ri(&mut rng, 0, EXTRA.len() as i32) as usize], false));
    }
    let n_enemies = ri(&mut rng, 1, 4) as usize;
    let enemies: Vec<(MonsterId, i32, String)> = (0..n_enemies)
        .map(|i| (ENEMIES[ri(&mut rng, 0, ENEMIES.len() as i32) as usize], ri(&mut rng, 8, 90), format!("slot_{i}")))
        .collect();

    let seed_str = format!("PILOT_{seed}_{card:?}");
    let run_rngs = RunRngSet::from_string_seed(&seed_str);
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
            monster_id: Some(*mid),
            current_hp: *hp,
            max_hp: *hp,
            block: 0,
            cumulative_hp_lost: 0,
            is_detached: false,
            monster: Some(Box::new(MonsterInst {
                monster_id: *mid,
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
            encounter_id: format!("SCENARIO_{seed_str}"),
            encounter_is_weak: false,
            room_type: RoomType::Monster,
            encounter_slots,
            game_mode: GameMode::Standard,
            ascension: 0,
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
            act_index: 0,
            total_floor: 1,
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
            gold: 99,
            max_energy: character.max_energy(),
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
            potion_slots: smallvec::smallvec![None, None, None],
            combat_generated_potion_mask: 0,
            orb_capacity: character.base_orb_slot_count(),
            orbs: Vec::new(),
            arrows: Vec::new(),
            relics: (0..ri(&mut rng, 0, 4))
                .map(|_| sts2_kernel::RelicInst {
                    id: RELICS[ri(&mut rng, 0, RELICS.len() as i32) as usize],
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
    for (h, &(cid, up)) in deck_handles.iter().zip(deck.iter()) {
        if up {
            card_cmd::upgrade(&mut state, &content, *h).map_err(|e| format!("升级 {cid:?}: {e}"))?;
        }
    }
    CombatEngine::start_combat(&mut state, &content).map_err(|e| format!("开战失败: {e}"))?;
    if !state.is_in_progress {
        return Err("开战后战斗未进行".into());
    }

    // 被测牌：找到它的战斗副本，放进手牌
    let target_deck = deck_handles[0];
    let combat_h = state
        .cards
        .iter()
        .find(|c| c.deck_card_handle == sts2_kernel::OptCardHandle::some(target_deck) && c.pile != PileType::Deck)
        .map(|c| c.handle)
        .ok_or("找不到被测牌的战斗副本")?;
    if state.card(combat_h).map(|c| c.pile) != Some(PileType::Hand) {
        if state.player.hand.len() >= card_pile::MAX_CARDS_IN_HAND {
            let last = *state.player.hand.last().unwrap();
            card_pile::add_sync(&mut state, last, PileType::Discard, CardPilePosition::Bottom);
        }
        card_pile::add_sync(&mut state, combat_h, PileType::Hand, CardPilePosition::Bottom);
    }

    // 随机：消耗几张抽牌堆的牌（同时留下「本回合消耗过」的历史）
    for _ in 0..ri(&mut rng, 0, 4) {
        if let Some(&h) = state.player.draw.first() {
            card_pile::exhaust(&mut state, &content, h, false).map_err(|e| e.to_string())?;
        }
    }
    // 随机：弃几张抽牌堆的牌（给 Headbutt 这类牌候选）
    for _ in 0..ri(&mut rng, 0, 4) {
        if let Some(&h) = state.player.draw.first() {
            card_pile::add_sync(&mut state, h, PileType::Discard, CardPilePosition::Bottom);
        }
    }
    // 随机：本回合玩家掉过血
    if ri(&mut rng, 0, 3) == 0 {
        damage::damage_targets(&mut state, &content, &[pc_handle], Dec::from_i32(3), ValueProp::UNBLOCKABLE | ValueProp::UNPOWERED, None, None, None)
            .map_err(|e| e.to_string())?;
    }
    // 随机：手牌里升级几张
    let hand: Vec<CardHandle> = state.player.hand.clone();
    for h in hand {
        if h != combat_h && ri(&mut rng, 0, 4) == 0 {
            let _ = card_cmd::upgrade(&mut state, &content, h);
        }
    }
    // 随机能力
    let player_powers = [PowerId::StrengthPower, PowerId::DexterityPower, PowerId::VulnerablePower, PowerId::WeakPower, PowerId::FrailPower];
    for pid in player_powers {
        let amt = ri(&mut rng, -1, 4);
        if amt > 0 || (amt < 0 && matches!(pid, PowerId::StrengthPower | PowerId::DexterityPower)) {
            power::apply(&mut state, &content, pid, pc_handle, Dec::from_i32(amt), None, None).map_err(|e| e.to_string())?;
        }
    }
    for _ in 0..ri(&mut rng, 0, 3) {
        let pid = LISTENER_POWERS[ri(&mut rng, 0, LISTENER_POWERS.len() as i32) as usize];
        power::apply(&mut state, &content, pid, pc_handle, Dec::from_i32(ri(&mut rng, 1, 4)), None, None).map_err(|e| e.to_string())?;
    }
    let enemy_powers = [PowerId::VulnerablePower, PowerId::WeakPower, PowerId::StrengthPower, PowerId::ArtifactPower];
    for &eh in &enemy_handles {
        for pid in enemy_powers {
            let amt = if pid == PowerId::ArtifactPower { (ri(&mut rng, 0, 4) == 0) as i32 } else { ri(&mut rng, -2, 4) };
            if amt > 0 && state.creature(eh).is_some_and(|c| c.is_alive()) {
                power::apply(&mut state, &content, pid, eh, Dec::from_i32(amt), None, None).map_err(|e| e.to_string())?;
            }
        }
        let low = ri(&mut rng, 0, 3) == 0;
        let low_hp = ri(&mut rng, 1, 12);
        if let Some(c) = state.creature_mut(eh) {
            c.block = ri(&mut rng, -4, 9).max(0);
            // 三分之一的敌人残血（让「击杀」分支有机会被走到）
            if low && c.is_alive() {
                c.current_hp = low_hp.min(c.max_hp);
            }
        }
    }
    // 角色机制前置：充能球、星、召唤物、箭位（每样有约三分之一的局面为空，让「没有」的分支也走到）
    if ri(&mut rng, 0, 3) != 0 {
        if state.player.orb_capacity == 0 && ri(&mut rng, 0, 2) == 0 {
            orb::add_slots(&mut state, &content, ri(&mut rng, 1, 4)).map_err(|e| e.to_string())?;
        }
        let orbs = [OrbId::LightningOrb, OrbId::FrostOrb, OrbId::DarkOrb, OrbId::PlasmaOrb, OrbId::GlassOrb];
        for _ in 0..ri(&mut rng, 0, state.player.orb_capacity + 1) {
            orb::channel(&mut state, &content, orbs[ri(&mut rng, 0, orbs.len() as i32) as usize]).map_err(|e| e.to_string())?;
        }
    }
    if ri(&mut rng, 0, 3) != 0 {
        gold::gain_stars(&mut state, &content, Dec::from_i32(ri(&mut rng, 1, 11))).map_err(|e| e.to_string())?;
    }
    if (character == CharacterId::Necrobinder || ri(&mut rng, 0, 2) == 0) && ri(&mut rng, 0, 3) != 0 && !state.is_osty_alive() {
        osty::summon(&mut state, &content, Dec::from_i32(ri(&mut rng, 1, 12))).map_err(|e| e.to_string())?;
    }
    if state.player.arrows.is_empty() && ri(&mut rng, 0, 3) == 0 {
        arrow::gain_arrow_slot(&mut state);
    }
    // 玩家的伸展（愚者「Cho」系列牌读它）
    if ri(&mut rng, 0, 3) == 0 {
        power::apply(&mut state, &content, PowerId::StretchPower, pc_handle, Dec::from_i32(ri(&mut rng, 1, 6)), Some(pc_handle), None).map_err(|e| e.to_string())?;
    }
    // 敌人被玩家的箭钉住：真的射一支箭（内核的箭位状态与 ImpaledPower 要一致），射完再补一个可用箭位
    for &eh in &enemy_handles {
        if ri(&mut rng, 0, 4) == 0 && state.creature(eh).is_some_and(|c| c.is_alive()) {
            if !arrow::player_has_any_arrows(&state) {
                arrow::gain_arrow_slot(&mut state);
            }
            arrow::shoot_arrow_at_target_with_action(&mut state, &content, eh, None, |_, _, _| Ok(())).map_err(|e| e.to_string())?;
            if ri(&mut rng, 0, 2) == 0 {
                arrow::gain_arrow_slot(&mut state);
            }
        }
    }
    // 敌人的角色向负面状态（中毒、灾厄）
    for &eh in &enemy_handles {
        for pid in [PowerId::PoisonPower, PowerId::DoomPower] {
            let amt = ri(&mut rng, -3, 6);
            if amt > 0 && state.creature(eh).is_some_and(|c| c.is_alive()) {
                power::apply(&mut state, &content, pid, eh, Dec::from_i32(amt), None, None).map_err(|e| e.to_string())?;
            }
        }
    }
    // 本回合先打过 0–2 张别的牌（让「本回合打过的牌」「旋律」这类条件有机会成立）：
    // 用手写实现打，选牌一律选第 0 张；打出报错、停在选择上或战斗结束就退回打之前的状态
    state.player.energy = 20;
    for _ in 0..ri(&mut rng, 0, 3) {
        let others: Vec<CardHandle> = state.player.hand.iter().copied().filter(|&h| h != combat_h).collect();
        if others.is_empty() {
            break;
        }
        let h = others[ri(&mut rng, 0, others.len() as i32) as usize];
        let target = state.enemy_handles.iter().copied().find(|&e| state.creature(e).is_some_and(|c| c.is_alive()));
        let backup = state.clone();
        let mut q: SmallVec<[Vec<usize>; 2]> = SmallVec::new();
        q.push(vec![0]);
        q.push(vec![0]);
        let ok = matches!(CombatEngine::play_card(&mut state, &content, h, target, &mut q), Ok(sts2_kernel::StepOutcome::Completed))
            && state.is_in_progress
            && state.pending.is_none()
            && state.player.hand.contains(&combat_h);
        if !ok {
            state = backup;
        }
    }
    if let Some(c) = state.creature_mut(pc_handle) {
        c.block = ri(&mut rng, -5, 12).max(0);
    }
    state.player.block = state.creature(pc_handle).map_or(0, |c| c.block);
    state.player.energy = 20;
    state.invalidate_hook_cache();
    if !state.is_in_progress {
        return Err("局面准备时战斗结束".into());
    }
    Ok((state, combat_h))
}
