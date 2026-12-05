use smallvec::SmallVec;
use std::sync::Arc;
use sts2_content::Sts2Content;
use sts2_kernel::commands::{card_pile, creature, osty, power};
use sts2_kernel::content_dispatch::ContentDispatcher;
use sts2_kernel::{
    ordering, ArrowSlotInst, BattleState, CardHandle, CardInst, CardTempFlags, CombatEngine,
    CreatureHandle, CreatureInst, FieldValue, MonsterInst, PlayerCounters, PlayerInst, RelicInst,
    RootStaticContext, SemanticHistory, StepOutcome,
};
use sts2_types::generated_ids::{
    generated_card_meta, CARD_POOL_NECROBINDER, CARD_POOL_REGENT,
};
use sts2_types::{
    ArrowStatus, CardId, CardKeywords, CardPilePosition, CharacterId, CombatSide, Dec, GameMode,
    MonsterId, PileType, PlayerRngSet, PlayerTurnPhase, PowerId, RelicId, Rng, RoomType,
    RunRngSet,
};

fn build_battle(
    character: CharacterId,
    hand_ids: &[CardId],
    draw_ids: &[CardId],
    discard_ids: &[CardId],
    relics: &[RelicId],
    enemy_count: usize,
    enemy_hp: i32,
) -> (BattleState, Vec<CreatureHandle>) {
    let run_rngs = RunRngSet::from_string_seed("W2TESTSEED");
    let player_rngs = PlayerRngSet::from_seed(run_rngs.seed);
    let pc_handle = CreatureHandle(1);

    let mut cards = Vec::new();
    let mut next_h = 1u32;
    let mut hand = Vec::new();
    let mut draw = Vec::new();
    let mut discard = Vec::new();
    let mut deck = Vec::new();

    let mut push_card = |cid: CardId, pile: PileType, target_vec: &mut Vec<CardHandle>| {
        let meta = generated_card_meta(cid);
        let h = CardHandle(next_h);
        next_h += 1;
        let dh = CardHandle(next_h);
        next_h += 1;
        let mut temp_flags = CardTempFlags::empty();
        if meta.flags.contains(sts2_types::CardStaticFlags::IS_X_ENERGY_COST) {
            temp_flags |= CardTempFlags::COSTS_X_ENERGY;
        }
        cards.push(CardInst {
            handle: dh,
            id: cid,
            upgrade_level: 0,
            canonical_base_energy_cost: meta.canonical_energy_cost as i16,
            base_energy_cost: meta.canonical_energy_cost as i16,
            captured_energy_x_value: 0,
            base_replay_count: 0,
            floor_added_to_deck: sts2_kernel::OptI16::some(1),
            deck_card_handle: sts2_kernel::OptCardHandle::some(dh),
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
        deck.push(dh);

        cards.push(CardInst {
            handle: h,
            id: cid,
            upgrade_level: 0,
            canonical_base_energy_cost: meta.canonical_energy_cost as i16,
            base_energy_cost: meta.canonical_energy_cost as i16,
            captured_energy_x_value: 0,
            base_replay_count: 0,
            floor_added_to_deck: sts2_kernel::OptI16::some(1),
            deck_card_handle: sts2_kernel::OptCardHandle::some(dh),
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
            pile,
            removed_from_state: false,
            transform_into_after_play: None,
        });
        target_vec.push(h);
    };

    let mut tmp_hand = Vec::new();
    for &cid in hand_ids {
        push_card(cid, PileType::Hand, &mut tmp_hand);
    }
    hand.extend(tmp_hand);
    for &cid in draw_ids {
        push_card(cid, PileType::Draw, &mut draw);
    }
    for &cid in discard_ids {
        push_card(cid, PileType::Discard, &mut discard);
    }

    let mut arrows = Vec::new();
    for _ in 0..character.base_arrow_slot_count() {
        arrows.push(ArrowSlotInst {
            status: ArrowStatus::Retrieved,
        });
    }

    let player_creature = CreatureInst {
        handle: pc_handle,
        combat_id: Some(0),
        side: CombatSide::Player,
        slot_name: None,
        is_player: true,
        pet_owner_player_index: None,
        monster_id: None,
        current_hp: character.starting_hp(),
        max_hp: character.starting_hp(),
        block: 0,
        cumulative_hp_lost: 0,
        is_detached: false,
        monster: None,
        has_minion_power: false,
        powers: Vec::new(),
    };

    let mut creatures = vec![player_creature];
    let mut enemy_handles = Vec::new();
    let mut enemy_vec = Vec::new();
    for i in 0..enemy_count {
        let eh = CreatureHandle((i + 2) as u32);
        enemy_handles.push(eh);
        enemy_vec.push(eh);
        creatures.push(CreatureInst {
            handle: eh,
            combat_id: Some((i + 1) as u32),
            side: CombatSide::Enemy,
            slot_name: Some(std::borrow::Cow::Owned(format!("slot_{i}"))),
            is_player: false,
            pet_owner_player_index: None,
            monster_id: Some(MonsterId::FuzzyWurmCrawler),
            current_hp: enemy_hp,
            max_hp: enemy_hp,
            block: 0,
            cumulative_hp_lost: 0,
            is_detached: false,
            monster: Some(Box::new(MonsterInst {
                monster_id: MonsterId::FuzzyWurmCrawler,
                rng: Rng::from_seed(run_rngs.seed + 1 + i as u64),
                is_performing_move: false,
                spawned_this_turn: false,
                current_state_id: std::borrow::Cow::Borrowed("FIRST_ACID_GOOP"),
                next_move_id: Some(std::borrow::Cow::Borrowed("FIRST_ACID_GOOP")),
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

    let player = PlayerInst {
        creature_handle: pc_handle,
        current_hp: character.starting_hp(),
        max_hp: character.starting_hp(),
        block: 0,
        cumulative_hp_lost: 0,
        gold: 99,
        max_energy: 10,
        base_orb_slot_count: character.base_orb_slot_count(),
        is_active_for_hooks: true,
        can_use_or_remove_potions: true,
        energy: 10,
        stars: 10,
        phase: PlayerTurnPhase::Play,
        turn_number: 1,
        counters: PlayerCounters::default(),
        hand,
        draw,
        discard,
        exhaust: Vec::new(),
        play: Vec::new(),
        deck,
        potion_slots: smallvec::smallvec![None, None, None],
        combat_generated_potion_mask: 0,
        orb_capacity: character.base_orb_slot_count(),
        orbs: Vec::new(),
        arrows,
        relics: relics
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
    };

    let state = BattleState {
        static_ctx: Arc::new(RootStaticContext {
            encounter_id: "TEST_ENCOUNTER".to_owned(),
            encounter_is_weak: false,
            room_type: RoomType::Monster,
            encounter_slots: (0..enemy_count).map(|i| format!("slot_{i}")).collect(),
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
            total_floor: 0,
            ..Default::default()
        }),
        current_side: CombatSide::Player,
        round_number: 1,
        is_in_progress: true,
        is_starting: false,
        won: false,
        is_player_extra_turn: false,
        gold_was_stolen: false,
        battleworn_dummy_timed_out: false,
        end_player_turn_requested: false,
        card_action_boundary_depth: 0,
        next_creature_id: (enemy_count + 1) as u32,
        initial_encounter_monster_count: enemy_count,
        next_card_handle: next_h,
        next_creature_handle: (enemy_count + 2) as u32,
        next_power_handle: 1,
        next_attack_id: 1,
        run_rngs,
        player_rngs,
        player,
        cards,
        card_extensions: Vec::new(),
        creatures,
        power_extensions: Vec::new(),
        ally_handles: vec![pc_handle],
        enemy_handles,
        escaped_handles: SmallVec::new(),
        removed_handles: SmallVec::new(),
        spawned_enemy_handles: SmallVec::new(),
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
    (state, enemy_vec)
}

#[test]
fn all_182_regent_and_necrobinder_cards_are_supported_and_upgradeable() {
    let content = Sts2Content;
    assert_eq!(CARD_POOL_REGENT.len(), 91);
    assert_eq!(CARD_POOL_NECROBINDER.len(), 91);

    for &cid in CARD_POOL_REGENT.iter().chain(CARD_POOL_NECROBINDER.iter()) {
        let meta = content.card_meta(cid).unwrap();
        let (mut state, _) = build_battle(
            CharacterId::Regent,
            &[cid],
            &[],
            &[],
            &[],
            1,
            50,
        );
        let h = state.player.hand[0];
        let playable = content.card_is_playable(&state, h).unwrap();
        if cid != CardId::HighFive {
            assert!(playable, "{cid:?} should be playable");
        } else {
            assert!(!playable, "HighFive requires Osty alive");
        }
        let _ = content.card_comparison_base_values(&state, h).unwrap();
        sts2_kernel::commands::card::upgrade(&mut state, &content, h).unwrap();
        assert_eq!(state.card(h).unwrap().upgrade_level, meta.max_upgrade_level);
    }
}

#[test]
fn regent_stars_x_costs_counters_and_hooks() {
    let content = Sts2Content;

    // Alignment (0E, 2S -> +2 energy) & RoyalGamble (0E, 5S -> +9 stars)
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::Alignment, CardId::RoyalGamble, CardId::Radiate],
        &[],
        &[],
        &[],
        2,
        100,
    );
    state.player.stars = 5;
    state.player.energy = 1;
    let align_h = state.player.hand[0];
    let gamble_h = state.player.hand[1];
    let radiate_h = state.player.hand[2];
    let mut choices = SmallVec::new();

    CombatEngine::play_card(&mut state, &content, align_h, None, &mut choices).unwrap();
    assert_eq!(state.player.stars, 3);
    assert_eq!(state.player.energy, 3);

    // RoyalGamble costs 5 stars, we have 3 -> not playable yet
    assert!(!CombatEngine::can_play_card(&mut state, &content, gamble_h).unwrap());
    state.player.stars = 5;
    CombatEngine::play_card(&mut state, &content, gamble_h, None, &mut choices).unwrap();
    assert_eq!(state.player.stars, 9);
    assert_eq!(state.player.counters.stars_gained_this_turn, Dec::from_i32(9));

    // Radiate hits all enemies 9 times for 3 each = 27 damage each
    CombatEngine::play_card(&mut state, &content, radiate_h, None, &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 73);
    assert_eq!(state.creature(enemies[1]).unwrap().current_hp, 73);

    // Stardust X-star + ChemicalX
    let (mut s2, e2) = build_battle(
        CharacterId::Regent,
        &[CardId::Stardust, CardId::HeavenlyDrill],
        &[],
        &[],
        &[RelicId::ChemicalX],
        1,
        200,
    );
    s2.player.stars = 3;
    s2.player.energy = 2;
    let stardust_h = s2.player.hand[0];
    let drill_h = s2.player.hand[1];
    // Stardust: 3 + 2 (ChemX) = 5 hits * 5 = 25 dmg
    CombatEngine::play_card(&mut s2, &content, stardust_h, None, &mut choices).unwrap();
    assert_eq!(s2.player.stars, 0);
    assert_eq!(s2.creature(e2[0]).unwrap().current_hp, 175);
    // HeavenlyDrill: 2 + 2 (ChemX) = 4 (>=4 -> *2 = 8 hits) * 8 = 64 dmg
    CombatEngine::play_card(&mut s2, &content, drill_h, Some(e2[0]), &mut choices).unwrap();
    assert_eq!(s2.player.energy, 0);
    assert_eq!(s2.creature(e2[0]).unwrap().current_hp, 175 - 64);
}

#[test]
fn regent_forge_sovereign_blade_and_summon_forth() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[
            CardId::TheSmith,
            CardId::BeatIntoShape,
            CardId::SummonForth,
            CardId::SeekingEdge,
        ],
        &[],
        &[],
        &[],
        1,
        100,
    );
    let smith_h = state.player.hand[0];
    let beat_h = state.player.hand[1];
    let summon_h = state.player.hand[2];
    let edge_h = state.player.hand[3];
    let mut choices = SmallVec::new();

    // TheSmith forges 30 -> creates SovereignBlade in hand with _damage = 10 + 30 = 40
    CombatEngine::play_card(&mut state, &content, smith_h, None, &mut choices).unwrap();
    let blade_h = *state
        .player
        .hand
        .iter()
        .find(|&&h| state.card(h).unwrap().id == CardId::SovereignBlade)
        .unwrap();
    let blade_dmg = state
        .card_ext(state.card(blade_h).unwrap().ext_index)
        .unwrap()
        .private_fields
        .get("SovereignBlade._damage")
        .unwrap();
    assert_eq!(*blade_dmg, FieldValue::Decimal(Dec::from_i32(40)));

    // Move blade to discard, then SummonForth brings it back to hand and forges +8 -> 48
    card_pile::add_sync(&mut state, blade_h, PileType::Discard, CardPilePosition::Bottom);
    CombatEngine::play_card(&mut state, &content, summon_h, None, &mut choices).unwrap();
    assert!(state.player.hand.contains(&blade_h));
    assert_eq!(
        state
            .card_ext(state.card(blade_h).unwrap().ext_index)
            .unwrap()
            .private_fields
            .get("SovereignBlade._damage"),
        Some(&FieldValue::Decimal(Dec::from_i32(48)))
    );

    // BeatIntoShape: first attack hit on enemy -> forges 5 -> 53; play second BeatIntoShape -> 1 prior hit -> forges 5 + 5*1 = 10 -> 63
    CombatEngine::play_card(&mut state, &content, beat_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(
        state
            .card_ext(state.card(blade_h).unwrap().ext_index)
            .unwrap()
            .private_fields
            .get("SovereignBlade._damage"),
        Some(&FieldValue::Decimal(Dec::from_i32(53)))
    );

    CombatEngine::play_card(&mut state, &content, edge_h, None, &mut choices).unwrap();
    assert_eq!(
        state
            .card_ext(state.card(blade_h).unwrap().ext_index)
            .unwrap()
            .private_fields
            .get("SovereignBlade._damage"),
        Some(&FieldValue::Decimal(Dec::from_i32(60)))
    );
}

#[test]
fn regent_hooks_choices_void_form_and_monologue() {
    let content = Sts2Content;

    // KinglyPunch, KinglyKick, ParticleWall, ShiningStrike, MakeItSo, LunarBlast, CrescentSpear, Supermassive
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[
            CardId::ParticleWall,
            CardId::ShiningStrike,
            CardId::CloakOfStars,
            CardId::LunarBlast,
            CardId::CrescentSpear,
            CardId::Monologue,
        ],
        &[CardId::KinglyKick, CardId::KinglyPunch],
        &[CardId::MakeItSo],
        &[],
        1,
        200,
    );
    let pw_h = state.player.hand[0];
    let ss_h = state.player.hand[1];
    let cloak_h = state.player.hand[2];
    let lb_h = state.player.hand[3];
    let cs_h = state.player.hand[4];
    let mono_h = state.player.hand[5];
    let kick_h = state.player.draw[0];
    let punch_h = state.player.draw[1];
    let make_h = state.player.discard[0];

    let mut choices = SmallVec::new();
    // Draw KinglyKick and KinglyPunch -> KinglyKick cost becomes 3, KinglyPunch damage becomes 12
    let _ = card_pile::draw(&mut state, &content, 2, false).unwrap();
    assert_eq!(ordering::resolve_energy_cost(&mut state, &content, kick_h).unwrap(), 3);
    assert_eq!(
        content.card_comparison_base_values(&state, punch_h).unwrap().as_slice(),
        &[("Damage", Dec::from_i32(12))]
    );

    // ParticleWall returns to hand; ShiningStrike returns to draw top; CloakOfStars is 3rd Skill -> MakeItSo returns from discard!
    CombatEngine::play_card(&mut state, &content, pw_h, None, &mut choices).unwrap();
    assert!(state.player.hand.contains(&pw_h));
    CombatEngine::play_card(&mut state, &content, cloak_h, None, &mut choices).unwrap();
    assert_eq!(state.player.counters.skill_cards_played_this_turn, 2);
    assert!(state.player.discard.contains(&make_h));
    CombatEngine::play_card(&mut state, &content, pw_h, None, &mut choices).unwrap();
    assert_eq!(state.player.counters.skill_cards_played_this_turn, 3);
    assert!(state.player.hand.contains(&make_h));

    CombatEngine::play_card(&mut state, &content, ss_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.player.draw.first().copied(), Some(ss_h));

    // LunarBlast: 3 skills played -> 3 hits * 4 = 12
    let hp_before = state.creature(enemies[0]).unwrap().current_hp;
    CombatEngine::play_card(&mut state, &content, lb_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, hp_before - 12);

    // CrescentSpear: star cards in piles = ParticleWall, CloakOfStars, CrescentSpear = 3 -> 8 + 2*3 = 14 dmg
    let hp_before = state.creature(enemies[0]).unwrap().current_hp;
    CombatEngine::play_card(&mut state, &content, cs_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, hp_before - 14);

    // Monologue + VoidForm (ends turn)
    CombatEngine::play_card(&mut state, &content, mono_h, None, &mut choices).unwrap();
    assert!(state
        .creature(state.player.creature_handle)
        .unwrap()
        .powers
        .iter()
        .any(|p| p.id == PowerId::MonologuePower));

    // Choices: Glimmer, Quasar, Begone, Charge, DecisionsDecisions, IAmInvincible
    let (mut sc, ec) = build_battle(
        CharacterId::Regent,
        &[
            CardId::Begone,
            CardId::Glimmer,
            CardId::Quasar,
            CardId::DecisionsDecisions,
            CardId::VoidForm,
            CardId::DefendRegent,
        ],
        &[CardId::IAmInvincible, CardId::StrikeRegent, CardId::StrikeRegent],
        &[],
        &[],
        1,
        100,
    );
    let begone_h = sc.player.hand[0];
    let glimmer_h = sc.player.hand[1];
    let quasar_h = sc.player.hand[2];
    let dec_h = sc.player.hand[3];
    let void_h = sc.player.hand[4];
    let inv_h = sc.player.draw[0];

    // Playing Begone pauses to pick a hand card -> transforms into MinionStrike
    let out = CombatEngine::play_card(&mut sc, &content, begone_h, None, &mut choices).unwrap();
    assert!(matches!(out, StepOutcome::NeedsChoice(_)));
    CombatEngine::resume_choice(&mut sc, &content, &[4]).unwrap(); // transform DefendRegent (now index 4 after Begone moved to play)
    assert!(sc
        .player
        .hand
        .iter()
        .any(|&h| sc.card(h).unwrap().id == CardId::MinionStrike));

    // IAmInvincible is on top of draw -> Glimmer draws 3 (including IAmInvincible) and puts the last hand card back
    let out_g = CombatEngine::play_card(&mut sc, &content, glimmer_h, None, &mut choices).unwrap();
    assert!(matches!(out_g, StepOutcome::NeedsChoice(_)));
    let put_back_idx = sc.pending.as_ref().unwrap().request.candidates.len() - 1;
    CombatEngine::resume_choice(&mut sc, &content, &[put_back_idx]).unwrap();

    // Quasar: cancelable=true -> pick 0th offer
    let out_q = CombatEngine::play_card(&mut sc, &content, quasar_h, None, &mut choices).unwrap();
    assert!(matches!(out_q, StepOutcome::NeedsChoice(_)));
    CombatEngine::resume_choice(&mut sc, &content, &[0]).unwrap();

    // Put IAmInvincible back on top of draw, play VoidForm -> VoidForm ends turn and triggers IAmInvincible?
    card_pile::add_sync(&mut sc, inv_h, PileType::Draw, CardPilePosition::Top);
    CombatEngine::play_card(&mut sc, &content, void_h, None, &mut choices).unwrap();
    assert_eq!(sc.round_number, 2);

    // Verify VoidForm+ empty local_keywords survives snapshot export/import round-trip
    let vf_plus = card_pile::create_card_in_combat(&mut sc, &content, CardId::VoidForm, 1).unwrap();
    card_pile::add_sync(&mut sc, vf_plus, PileType::Hand, CardPilePosition::Bottom);
    assert_eq!(sc.card(vf_plus).unwrap().local_keywords, CardKeywords::empty());
    let snap = sts2_kernel::snapshot::export_live_state(&sc).unwrap();
    let restored = sts2_kernel::snapshot::import_live_state(&snap, &content).unwrap();
    assert_eq!(restored.card(vf_plus).unwrap().local_keywords, CardKeywords::empty());
    let _ = (dec_h, ec);
}

#[test]
fn regent_and_necro_remaining_choice_and_special_cards() {
    let content = Sts2Content;
    let mut choices = SmallVec::new();

    // Regent: Charge, CosmicIndifference, PhotonCut, HeirloomHammer, Tutor, CrashLanding, Supermassive
    {
        let (mut state, enemies) = build_battle(
            CharacterId::Regent,
            &[
                CardId::Charge,
                CardId::CosmicIndifference,
                CardId::PhotonCut,
                CardId::HeirloomHammer,
                CardId::Tutor,
                CardId::CollisionCourse,
                CardId::Supermassive,
                CardId::Shiv,
            ],
            &[CardId::StrikeRegent, CardId::DefendRegent, CardId::Venerate],
            &[CardId::Glow],
            &[],
            1,
            200,
        );
        let charge_h = state.player.hand[0];
        let ci_h = state.player.hand[1];
        let pc_h = state.player.hand[2];
        let hh_h = state.player.hand[3];
        let tutor_h = state.player.hand[4];
        let cc_h = state.player.hand[5];
        let sm_h = state.player.hand[6];

        // Charge transforms 2 draw cards into MinionDiveBomb
        let out = CombatEngine::play_card(&mut state, &content, charge_h, None, &mut choices).unwrap();
        assert!(matches!(out, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0, 1]).unwrap();
        assert_eq!(
            state
                .player
                .draw
                .iter()
                .filter(|&&h| state.card(h).unwrap().id == CardId::MinionDiveBomb)
                .count(),
            2
        );

        // CosmicIndifference: 6 block + move Glow (index 0) from discard to top of draw
        let out_ci = CombatEngine::play_card(&mut state, &content, ci_h, None, &mut choices).unwrap();
        assert!(matches!(out_ci, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
        assert_eq!(state.player.block, 6);
        assert_eq!(state.card(state.player.draw[0]).unwrap().id, CardId::Glow);

        // CollisionCourse generates Debris (visually colorless) into hand; total generated = 2 (Charge) + 1 (Debris) = 3
        CombatEngine::play_card(&mut state, &content, cc_h, Some(enemies[0]), &mut choices).unwrap();
        assert_eq!(state.player.counters.cards_generated_this_combat, 3);

        // Supermassive: 5 + 3 * 3 = 14 damage
        let hp_before = state.creature(enemies[0]).unwrap().current_hp;
        CombatEngine::play_card(&mut state, &content, sm_h, Some(enemies[0]), &mut choices).unwrap();
        assert_eq!(state.creature(enemies[0]).unwrap().current_hp, hp_before - 14);

        // HeirloomHammer clones Shiv (only visually colorless card -> auto-selected!)
        let hand_before = state.player.hand.len();
        CombatEngine::play_card(&mut state, &content, hh_h, Some(enemies[0]), &mut choices).unwrap();
        assert_eq!(state.player.hand.len(), hand_before); // -1 played +1 cloned Shiv
        assert_eq!(
            state
                .player
                .hand
                .iter()
                .filter(|&&h| state.card(h).unwrap().id == CardId::Shiv)
                .count(),
            2
        );

        // PhotonCut: 10 dmg, draw 1 (Glow), put 1 non-Tutor hand card on top of draw
        let out_pc = CombatEngine::play_card(&mut state, &content, pc_h, Some(enemies[0]), &mut choices).unwrap();
        assert!(matches!(out_pc, StepOutcome::NeedsChoice(_)));
        let pc_idx = state
            .pending
            .as_ref()
            .unwrap()
            .request
            .candidates
            .iter()
            .position(|&h| h != tutor_h)
            .unwrap();
        CombatEngine::resume_choice(&mut state, &content, &[pc_idx]).unwrap();

        // Tutor is AnyAlly (unplayable in solo without an ally, playable once an ally is present)
        assert!(!CombatEngine::can_play_card(&mut state, &content, tutor_h).unwrap());
        let ally_h = CreatureHandle(99);
        state.creatures.push(CreatureInst {
            handle: ally_h,
            combat_id: Some(99),
            side: CombatSide::Player,
            slot_name: None,
            is_player: true,
            pet_owner_player_index: None,
            monster_id: None,
            current_hp: 50,
            max_hp: 50,
            block: 0,
            cumulative_hp_lost: 0,
            is_detached: false,
            monster: None,
            has_minion_power: false,
            powers: Vec::new(),
        });
        state.ally_handles.push(ally_h);
        state.invalidate_creature_hooks();
        let out_tu = CombatEngine::play_card(&mut state, &content, tutor_h, Some(ally_h), &mut choices).unwrap();
        assert!(matches!(out_tu, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
    }

    // Necrobinder: Cleanse, Dredge, Graveblast, SculptingStrike, Seance, Snap, Eidolon, Protector, BoneShards, CaptureSpirit, Reave, Squeeze
    {
        let (mut state, enemies) = build_battle(
            CharacterId::Necrobinder,
            &[
                CardId::Bodyguard,
                CardId::Cleanse,
                CardId::Graveblast,
                CardId::SculptingStrike,
                CardId::Seance,
                CardId::Snap,
                CardId::Dredge,
                CardId::Squeeze,
                CardId::Protector,
            ],
            &[CardId::StrikeNecrobinder, CardId::DefendNecrobinder, CardId::Poke],
            &[CardId::Defile, CardId::Wisp],
            &[],
            1,
            300,
        );
        state.player.energy = 20;
        let bg_h = state.player.hand[0];
        let cleanse_h = state.player.hand[1];
        let gb_h = state.player.hand[2];
        let ss_h = state.player.hand[3];
        let seance_h = state.player.hand[4];
        let snap_h = state.player.hand[5];
        let dredge_h = state.player.hand[6];
        let squeeze_h = state.player.hand[7];
        let prot_h = state.player.hand[8];

        CombatEngine::play_card(&mut state, &content, bg_h, None, &mut choices).unwrap();
        // Cleanse: summon +3 (Osty MaxHP=8), exhaust 1 from draw
        let out_c = CombatEngine::play_card(&mut state, &content, cleanse_h, None, &mut choices).unwrap();
        assert!(matches!(out_c, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
        assert_eq!(state.player.exhaust.len(), 1);

        // Seance: transform 1 from draw into Soul
        let out_se = CombatEngine::play_card(&mut state, &content, seance_h, None, &mut choices).unwrap();
        assert!(matches!(out_se, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
        assert!(state.player.draw.iter().any(|&h| state.card(h).unwrap().id == CardId::Soul));

        // Graveblast: 4 dmg + pick 1 from discard (Defile / Wisp)
        let out_gb = CombatEngine::play_card(&mut state, &content, gb_h, Some(enemies[0]), &mut choices).unwrap();
        assert!(matches!(out_gb, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();

        // SculptingStrike: 9 dmg + add Ethereal to 1 hand card
        let out_ss = CombatEngine::play_card(&mut state, &content, ss_h, Some(enemies[0]), &mut choices).unwrap();
        assert!(matches!(out_ss, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();

        // Snap: Osty 7 dmg + add Retain to 1 hand card
        let out_sn = CombatEngine::play_card(&mut state, &content, snap_h, Some(enemies[0]), &mut choices).unwrap();
        assert!(matches!(out_sn, StepOutcome::NeedsChoice(_)));
        CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();

        // Dredge: pick up to 3 from discard and move to hand
        let out_dr = CombatEngine::play_card(&mut state, &content, dredge_h, None, &mut choices).unwrap();
        if let StepOutcome::NeedsChoice(req) = out_dr {
            let pick: Vec<usize> = (0..req.min_count).collect();
            CombatEngine::resume_choice(&mut state, &content, &pick).unwrap();
        }

        // Protector: 10 + Osty MaxHP (8) = 18 dmg
        let hp_before = state.creature(enemies[0]).unwrap().current_hp;
        CombatEngine::play_card(&mut state, &content, prot_h, Some(enemies[0]), &mut choices).unwrap();
        assert_eq!(state.creature(enemies[0]).unwrap().current_hp, hp_before - 18);

        // Squeeze: 25 + 5 * (other OstyAttack cards in piles)
        let hp_before2 = state.creature(enemies[0]).unwrap().current_hp;
        CombatEngine::play_card(&mut state, &content, squeeze_h, Some(enemies[0]), &mut choices).unwrap();
        assert!(state.creature(enemies[0]).unwrap().current_hp <= hp_before2 - 25);
    }
}

#[test]
fn regent_bombardment_glitterstream_knockout_and_decisions() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[
            CardId::Bombardment,
            CardId::Glitterstream,
            CardId::DecisionsDecisions,
            CardId::GatherLight,
            CardId::KnockoutBlow,
        ],
        &[],
        &[],
        &[],
        2,
        100,
    );
    let bomb_h = state.player.hand[0];
    let glit_h = state.player.hand[1];
    let dec_h = state.player.hand[2];
    let ko_h = state.player.hand[4];
    let mut choices = SmallVec::new();

    // Bombardment deals 18 once on Turn 1 and exhausts, then auto-plays from Exhaust on Turn 2
    CombatEngine::play_card(&mut state, &content, bomb_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 82);
    assert!(state.player.exhaust.contains(&bomb_h));

    // Dexterity +2 -> Glitterstream gives 11+2=13 block and BlockNextTurnPower(5+2=7)
    let owner = state.player.creature_handle;
    power::apply(
        &mut state,
        &content,
        PowerId::DexterityPower,
        owner,
        Dec::TWO,
        Some(owner),
        None,
    )
    .unwrap();
    CombatEngine::play_card(&mut state, &content, glit_h, None, &mut choices).unwrap();
    assert_eq!(state.player.block, 13);
    let bnt = state
        .creature(owner)
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::BlockNextTurnPower)
        .unwrap()
        .amount;
    assert_eq!(bnt, 7);

    // DecisionsDecisions repeats GatherLight 3 times -> +3 stars and 3*(8+2)=30 block
    let stars_before = state.player.stars;
    let out = CombatEngine::play_card(&mut state, &content, dec_h, None, &mut choices).unwrap();
    assert!(matches!(out, StepOutcome::NeedsChoice(_)));
    CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
    assert_eq!(state.player.stars, stars_before - 6 + 3);
    assert_eq!(state.player.block, 13 + 30);

    // KnockoutBlow kills enemy[1] set to 20 HP -> +5 stars
    state.creature_mut(enemies[1]).unwrap().current_hp = 20;
    let s_ko = state.player.stars;
    CombatEngine::play_card(&mut state, &content, ko_h, Some(enemies[1]), &mut choices).unwrap();
    assert_eq!(state.player.stars, s_ko + 5);

    // End Turn 1 -> Turn 2 AutoPrePlayPhaseEnteredEarly auto-plays exhausted Bombardment for 18 more dmg!
    let hp_before_t2 = state.creature(enemies[0]).unwrap().current_hp;
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, hp_before_t2 - 18);
}

/// 原版 `Enthralled.ShouldPlay` 只拦手动出牌（AutoPlayType.None）；`CardCmd.AutoPlay` 传 Default，放行。
/// 整局冒烟 SMOKE-REGENT-06 第 43 层：第 3 回合开始抽到 Enthralled 后，消耗堆里的 Bombardment
/// 仍应自动打出（随机目标掷 CombatTargets）。修复前内核按「被打出的牌在不在打出区」猜是不是自动打出，
/// 从消耗堆自动打出的牌不在打出区，被 Enthralled 拦下（不打、不掷随机数）。
#[test]
fn regent_bombardment_autoplays_from_exhaust_with_enthralled_in_hand() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::Bombardment],
        &[CardId::Enthralled],
        &[],
        &[],
        1,
        100,
    );
    let bomb_h = state.player.hand[0];
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, bomb_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 82);
    assert!(state.player.exhaust.contains(&bomb_h));
    let targets_before = state.run_rngs.get_mut(sts2_types::RunRngType::CombatTargets).counter;
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    // 第 2 回合开始先抽牌（Enthralled 进手牌），再进自动出牌阶段：Bombardment 仍自动打出。
    let enthralled_h = *state
        .player
        .hand
        .iter()
        .find(|&&h| state.card(h).unwrap().id == CardId::Enthralled)
        .expect("Enthralled 应在手牌");
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 64);
    assert!(state.player.exhaust.contains(&bomb_h));
    assert_eq!(
        state.run_rngs.get_mut(sts2_types::RunRngType::CombatTargets).counter,
        targets_before + 1
    );
    // 手动出牌照样被拦（Enthralled 本身除外）。
    state.player.energy = 3;
    assert!(CombatEngine::can_play_card(&mut state, &content, enthralled_h).unwrap());
}

#[test]
fn necrobinder_osty_summon_attack_flatten_fetch_rattle_right_hand() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[
            CardId::Bodyguard,
            CardId::Unleash,
            CardId::Flatten,
            CardId::Fetch,
            CardId::Rattle,
            CardId::RightHandHand,
            CardId::HighFive,
            CardId::Sacrifice,
            CardId::Spur,
        ],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[],
        &[],
        1,
        200,
    );
    let bg_h = state.player.hand[0];
    let unleash_h = state.player.hand[1];
    let flatten_h = state.player.hand[2];
    let fetch_h = state.player.hand[3];
    let rattle_h = state.player.hand[4];
    let rhh_h = state.player.hand[5];
    let hf_h = state.player.hand[6];
    let sac_h = state.player.hand[7];
    let spur_h = state.player.hand[8];
    let mut choices = SmallVec::new();

    // HighFive unplayable while Osty is missing
    assert!(!CombatEngine::can_play_card(&mut state, &content, hf_h).unwrap());

    // Bodyguard summons Osty (5 HP / 5 MaxHP) -> HighFive now playable!
    CombatEngine::play_card(&mut state, &content, bg_h, None, &mut choices).unwrap();
    let osty_h = state.osty_handle().unwrap();
    assert_eq!(state.creature(osty_h).unwrap().current_hp, 5);
    assert!(CombatEngine::can_play_card(&mut state, &content, hf_h).unwrap());

    // Flatten costs 2 before Osty attacks; after Unleash (6+5=11 dmg), Flatten costs 0!
    assert_eq!(ordering::resolve_energy_cost(&mut state, &content, flatten_h).unwrap(), 2);
    CombatEngine::play_card(&mut state, &content, unleash_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 189);
    assert_eq!(ordering::resolve_energy_cost(&mut state, &content, flatten_h).unwrap(), 0);

    // Fetch deals 3 and draws 1 on first play this turn
    let hand_before = state.player.hand.len();
    CombatEngine::play_card(&mut state, &content, fetch_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 186);
    assert_eq!(state.player.hand.len(), hand_before); // -1 played +1 drawn

    // Rattle hits 1 + 2 OstyAttacks = 3 times for 7 = 21 dmg
    CombatEngine::play_card(&mut state, &content, rattle_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 186 - 21);

    // Play RightHandHand (goes to discard); then play 2-cost HighFive -> RightHandHand returns to hand!
    CombatEngine::play_card(&mut state, &content, rhh_h, Some(enemies[0]), &mut choices).unwrap();
    assert!(state.player.discard.contains(&rhh_h));
    CombatEngine::play_card(&mut state, &content, hf_h, None, &mut choices).unwrap();
    assert!(state.player.hand.contains(&rhh_h));

    // Sacrifice kills Osty (MaxHP=5 -> 15 block); Spur revives Osty with 3 HP and heals 5 (capped at MaxHP 3)
    CombatEngine::play_card(&mut state, &content, sac_h, None, &mut choices).unwrap();
    assert!(!state.is_osty_alive());
    assert_eq!(state.player.block, 15);

    CombatEngine::play_card(&mut state, &content, spur_h, None, &mut choices).unwrap();
    assert!(state.is_osty_alive());
    assert_eq!(state.creature(osty_h).unwrap().current_hp, 3);
}

#[test]
fn necrobinder_doom_scythe_banshee_melancholy_misery_and_choices() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[
            CardId::BlightStrike,
            CardId::NoEscape,
            CardId::TimesUp,
            CardId::DeathsDoor,
            CardId::EndOfDays,
            CardId::TheScythe,
            CardId::BansheesCry,
            CardId::Melancholy,
            CardId::Undeath,
        ],
        &[],
        &[],
        &[],
        2,
        100,
    );
    let blight_h = state.player.hand[0];
    let no_esc_h = state.player.hand[1];
    let times_up_h = state.player.hand[2];
    let door_h = state.player.hand[3];
    let eod_h = state.player.hand[4];
    let scythe_h = state.player.hand[5];
    let scythe_deck_h = state.card(scythe_h).unwrap().deck_card_handle.get().unwrap();
    let banshee_h = state.player.hand[6];
    let mel_h = state.player.hand[7];
    let undeath_h = state.player.hand[8];
    let mut choices = SmallVec::new();

    // BlightStrike: 8 dmg (enemy 100->92) + 8 Doom
    CombatEngine::play_card(&mut state, &content, blight_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 92);

    // NoEscape: 10 + 5 * floor(8 / 10) = 10 -> total Doom = 18
    CombatEngine::play_card(&mut state, &content, no_esc_h, Some(enemies[0]), &mut choices).unwrap();
    let doom_amt = state
        .creature(enemies[0])
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::DoomPower)
        .unwrap()
        .amount;
    assert_eq!(doom_amt, 18);

    // TimesUp deals 18 dmg (92 -> 74)
    CombatEngine::play_card(&mut state, &content, times_up_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 74);

    // DeathsDoor: DoomApplied this turn -> 3 * 6 = 18 block
    CombatEngine::play_card(&mut state, &content, door_h, None, &mut choices).unwrap();
    assert_eq!(state.player.block, 18);

    // TheScythe deals 13 dmg, grows +5 on both combat and deck copies!
    CombatEngine::play_card(&mut state, &content, scythe_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 61);
    assert_eq!(
        content.card_comparison_base_values(&state, scythe_h).unwrap().as_slice(),
        &[("Damage", Dec::from_i32(18))]
    );
    assert_eq!(
        content.card_comparison_base_values(&state, scythe_deck_h).unwrap().as_slice(),
        &[("Damage", Dec::from_i32(18))]
    );

    // Undeath gives 7 block and puts a clone in discard
    CombatEngine::play_card(&mut state, &content, undeath_h, None, &mut choices).unwrap();
    assert_eq!(state.player.block, 25);
    assert!(state
        .player
        .discard
        .iter()
        .any(|&h| state.card(h).unwrap().id == CardId::Undeath));

    // EndOfDays: applies 29 Doom -> enemy[0] has 18+29=47 < 61 (survives), set enemy[1] hp to 20 -> killed immediately by DoomKill!
    state.creature_mut(enemies[1]).unwrap().current_hp = 20;
    CombatEngine::play_card(&mut state, &content, eod_h, None, &mut choices).unwrap();
    assert!(state.creature(enemies[1]).unwrap().is_dead());
    // Melancholy reduced cost by 1 on death (3 -> 2)
    assert_eq!(ordering::resolve_energy_cost(&mut state, &content, mel_h).unwrap(), 2);

    // Play an Ethereal card (Defile) -> BansheesCry drops 9 -> 7
    state.player.energy += 2;
    let pc_h = state.player.creature_handle;
    let defile_h = card_pile::add_generated_card_to_combat(
        &mut state,
        &content,
        CardId::Defile,
        PileType::Hand,
        CardPilePosition::Bottom,
        0,
        Some(pc_h),
    )
    .unwrap();
    CombatEngine::play_card(&mut state, &content, defile_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(ordering::resolve_energy_cost(&mut state, &content, banshee_h).unwrap(), 7);
}

#[test]
fn necrobinder_misery_souls_dirge_and_choices() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[
            CardId::Misery,
            CardId::Dirge,
            CardId::Severance,
            CardId::SoulStorm,
            CardId::Transfigure,
            CardId::DefendNecrobinder,
        ],
        &[CardId::StrikeNecrobinder, CardId::Poke],
        &[CardId::DefendNecrobinder],
        &[],
        2,
        100,
    );
    let misery_h = state.player.hand[0];
    let dirge_h = state.player.hand[1];
    let sev_h = state.player.hand[2];
    let storm_h = state.player.hand[3];
    let trans_h = state.player.hand[4];
    let def_h = state.player.hand[5];
    let mut choices = SmallVec::new();

    // Apply Weak(2) + EnfeeblingTouch(5) + Strength(-5) on enemy[0]; Misery should merge EnfeeblingTouch(-5) into Strength(-5) = 0 (skipped) and copy Weak(2) + EnfeeblingTouch(5) to enemy[1]
    let owner = state.player.creature_handle;
    power::apply(
        &mut state,
        &content,
        PowerId::WeakPower,
        enemies[0],
        Dec::TWO,
        Some(owner),
        None,
    )
    .unwrap();
    power::apply(
        &mut state,
        &content,
        PowerId::EnfeeblingTouchPower,
        enemies[0],
        Dec::from_i32(5),
        Some(owner),
        None,
    )
    .unwrap();
    CombatEngine::play_card(&mut state, &content, misery_h, Some(enemies[0]), &mut choices).unwrap();
    assert!(state
        .creature(enemies[1])
        .unwrap()
        .powers
        .iter()
        .any(|p| p.id == PowerId::WeakPower && p.amount == 2));
    assert!(state
        .creature(enemies[1])
        .unwrap()
        .powers
        .iter()
        .any(|p| p.id == PowerId::EnfeeblingTouchPower && p.amount == 5));
    // StrengthPower should not have been double-subtracted on enemy[1]
    assert_eq!(
        state
            .creature(enemies[1])
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::StrengthPower)
            .map_or(0, |p| p.amount),
        -5
    );

    // Transfigure DefendNecrobinder: cost +1, replay +1
    let out_t = CombatEngine::play_card(&mut state, &content, trans_h, None, &mut choices).unwrap();
    assert!(matches!(out_t, StepOutcome::NeedsChoice(_)));
    let def_idx = state
        .pending
        .as_ref()
        .unwrap()
        .request
        .candidates
        .iter()
        .position(|&h| h == def_h)
        .unwrap();
    CombatEngine::resume_choice(&mut state, &content, &[def_idx]).unwrap();
    assert_eq!(ordering::resolve_energy_cost(&mut state, &content, def_h).unwrap(), 2);
    assert_eq!(state.card(def_h).unwrap().base_replay_count, 1);

    // Severance creates 3 Souls (draw, discard, hand) -> exhaust one -> SoulStorm deals 9 + 4*1 = 13
    CombatEngine::play_card(&mut state, &content, sev_h, Some(enemies[0]), &mut choices).unwrap();
    let hand_soul = *state
        .player
        .hand
        .iter()
        .find(|&&h| state.card(h).unwrap().id == CardId::Soul)
        .unwrap();
    card_pile::exhaust(&mut state, &content, hand_soul, false).unwrap();
    let hp_before = state.creature(enemies[0]).unwrap().current_hp;
    CombatEngine::play_card(&mut state, &content, storm_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, hp_before - 13);

    // Dirge with energy=2 -> summons 3 twice (Osty MaxHP = 6) and generates 2 Souls in draw
    state.player.energy = 2;
    let draw_before = state.player.draw.len();
    CombatEngine::play_card(&mut state, &content, dirge_h, None, &mut choices).unwrap();
    let osty_h = state.osty_handle().unwrap();
    assert_eq!(state.creature(osty_h).unwrap().max_hp, 6);
    assert_eq!(state.player.draw.len(), draw_before + 2);
}

#[test]
fn necrobinder_death_march_pull_from_below_drain_power_and_osty_summon() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[
            CardId::DeathMarch,
            CardId::PullFromBelow,
            CardId::DrainPower,
            CardId::Defile,
        ],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[CardId::Poke, CardId::Bodyguard, CardId::DefendNecrobinder],
        &[],
        1,
        200,
    );
    let dm_h = state.player.hand[0];
    let pfb_h = state.player.hand[1];
    let drain_h = state.player.hand[2];
    let defile_h = state.player.hand[3];
    let mut choices = SmallVec::new();

    // Non-hand draw 2 -> DeathMarch deals 8 + 4*2 = 16
    let _ = card_pile::draw(&mut state, &content, 2, false).unwrap();
    CombatEngine::play_card(&mut state, &content, dm_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 200 - 16);

    // Play Defile (Ethereal) -> PullFromBelow hits 1 time for 5
    CombatEngine::play_card(&mut state, &content, defile_h, Some(enemies[0]), &mut choices).unwrap();
    CombatEngine::play_card(&mut state, &content, pfb_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 200 - 16 - 13 - 5);

    // DrainPower deals 10 and upgrades 2 discard cards
    CombatEngine::play_card(&mut state, &content, drain_h, Some(enemies[0]), &mut choices).unwrap();
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 200 - 16 - 13 - 5 - 10);
    let upgraded_count = state
        .player
        .discard
        .iter()
        .filter(|&&h| state.card(h).unwrap().upgrade_level > 0)
        .count();
    assert_eq!(upgraded_count, 2);

    // Ensure creature/osty imports stay exercised
    let _ = (creature::heal, osty::summon);
}

#[test]
fn iam_invincible_autoplays_at_auto_post_play_without_spending_energy_and_triggers_make_it_so() {
    let content = Sts2Content;
    let mut choices = SmallVec::new();
    let (mut state, _enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::DefendRegent, CardId::DefendRegent],
        &[
            CardId::IAmInvincible,
            CardId::StrikeRegent,
            CardId::StrikeRegent,
            CardId::StrikeRegent,
            CardId::StrikeRegent,
            CardId::StrikeRegent,
        ],
        &[CardId::MakeItSo],
        &[],
        3,
        100,
    );
    let d0 = state.player.hand[0];
    let d1 = state.player.hand[1];
    let inv_h = state.player.draw[0];
    let mis_h = state.player.discard[0];
    let player_h = state.player.creature_handle;

    // Prevent end-of-turn hand flush so MakeItSo staying in Hand on Round 2 directly proves turn-end trigger.
    power::apply(&mut state, &content, PowerId::RetainHandPower, player_h, Dec::ONE, Some(player_h), None)
        .unwrap();

    // Playing 2 Skills mid-turn must NOT trigger IAmInvincible on top of draw (no AfterCardPlayed autoplay).
    let start_energy = state.player.energy;
    CombatEngine::play_card(&mut state, &content, d0, None, &mut choices).unwrap();
    CombatEngine::play_card(&mut state, &content, d1, None, &mut choices).unwrap();
    assert_eq!(state.player.energy, start_energy - 2);
    assert_eq!(state.player.counters.skill_cards_played_this_turn, 2);
    assert_eq!(state.player.draw.first().copied(), Some(inv_h));
    assert_eq!(state.card(mis_h).unwrap().pile, PileType::Discard);

    // Zero energy at turn end must not block IAmInvincible auto-play (spend_resources == false).
    state.player.energy = 0;

    // Ending player turn triggers IAmInvincible in AfterAutoPostPlayPhaseEntered without spending energy,
    // which counts as the 3rd Skill played this turn and returns MakeItSo from Discard into Hand.
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.round_number, 2);
    assert_eq!(state.card(inv_h).unwrap().pile, PileType::Discard);
    assert_eq!(state.card(mis_h).unwrap().pile, PileType::Hand);
}

#[test]
fn snap_auto_selects_sole_non_retain_card_and_skips_choice_when_osty_kills_last_enemy() {
    let content = Sts2Content;

    // 1. Hand has Snap + 1 Retain card + 1 non-Retain card: playing Snap auto-selects the sole non-Retain card.
    let (mut s1, enemies1) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Snap, CardId::StrikeNecrobinder, CardId::DefendNecrobinder],
        &[],
        &[],
        &[],
        1,
        100,
    );
    osty::summon(&mut s1, &content, Dec::from_i32(10)).unwrap();
    let snap1 = s1.player.hand[0];
    let retain_card = s1.player.hand[1];
    let non_retain_card = s1.player.hand[2];
    s1.card_mut(retain_card)
        .unwrap()
        .local_keywords
        .insert(CardKeywords::RETAIN);
    let mut choices1 = SmallVec::new();
    let outcome1 =
        CombatEngine::play_card(&mut s1, &content, snap1, Some(enemies1[0]), &mut choices1)
            .unwrap();
    assert!(matches!(outcome1, StepOutcome::Completed));
    assert!(s1
        .card(non_retain_card)
        .unwrap()
        .local_keywords
        .contains(CardKeywords::RETAIN));

    // 2. Hand has Snap + 2 non-Retain cards, but Osty attack kills the sole enemy: skips choice.
    let (mut s2, enemies2) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Snap, CardId::StrikeNecrobinder, CardId::DefendNecrobinder],
        &[],
        &[],
        &[],
        1,
        5,
    );
    osty::summon(&mut s2, &content, Dec::from_i32(10)).unwrap();
    let snap2 = s2.player.hand[0];
    let c2a = s2.player.hand[1];
    let c2b = s2.player.hand[2];
    let mut choices2 = SmallVec::new();
    let outcome2 =
        CombatEngine::play_card(&mut s2, &content, snap2, Some(enemies2[0]), &mut choices2)
            .unwrap();
    assert!(matches!(outcome2, StepOutcome::CombatEnded { won: true }));
    assert!(!s2
        .card(c2a)
        .unwrap()
        .local_keywords
        .contains(CardKeywords::RETAIN));
    assert!(!s2
        .card(c2b)
        .unwrap()
        .local_keywords
        .contains(CardKeywords::RETAIN));
}

// 原版 CreatureCmd.Damage 按 DamageResults.AllResults() 追加伤害记录：原目标、blockRedirect、
// preBlockRedirect、unblockedRedirect。Osty 替玩家承伤时先记玩家、后记 Osty。
#[test]
fn damage_history_records_original_target_before_osty_redirect() {
    let content = Sts2Content;
    let (mut s, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::StrikeNecrobinder],
        &[],
        &[],
        &[],
        1,
        100,
    );
    osty::summon(&mut s, &content, Dec::from_i32(10)).unwrap();
    let pc = s.player.creature_handle;
    let osty_h = s.osty_handle().unwrap();
    s.invalidate_hook_cache();
    let before = s.damage_history.len();
    sts2_kernel::commands::damage::damage_targets(
        &mut s,
        &content,
        &[pc],
        Dec::from_i32(6),
        sts2_types::ValueProp::MOVE,
        Some(enemies[0]),
        None,
        None,
    )
    .unwrap();
    let recv: Vec<_> = s.damage_history[before..]
        .iter()
        .map(|e| e.receiver_creature_handle)
        .collect();
    assert_eq!(recv, vec![pc, osty_h]);
    assert!(s.damage_history[before..]
        .iter()
        .all(|e| e.original_target_creature_handle == pc));

    // 边界：没有转移时只记一条
    let before = s.damage_history.len();
    sts2_kernel::commands::damage::damage_targets(
        &mut s,
        &content,
        &[enemies[0]],
        Dec::from_i32(3),
        sts2_types::ValueProp::MOVE,
        Some(pc),
        None,
        None,
    )
    .unwrap();
    assert_eq!(s.damage_history.len(), before + 1);
    assert_eq!(s.damage_history[before].receiver_creature_handle, enemies[0]);
}

// 原版 SeekingEdge.OnPlay 固定施加 1 层 SeekingEdgePower（StackType Single），升级只把铸造 7 加到 11。
#[test]
fn seeking_edge_upgraded_applies_one_stack_and_forges_eleven() {
    let content = Sts2Content;
    let (mut state, _) = build_battle(
        CharacterId::Regent,
        &[CardId::SeekingEdge, CardId::SeekingEdge],
        &[],
        &[],
        &[],
        1,
        100,
    );
    let pc = state.player.creature_handle;
    let edge = state.player.hand[0];
    sts2_kernel::commands::card::upgrade(&mut state, &content, edge).unwrap();
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, edge, None, &mut choices).unwrap();
    let amt = |s: &BattleState| {
        s.creature(pc)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::SeekingEdgePower)
            .map(|p| p.amount)
    };
    assert_eq!(amt(&state), Some(1));
    let blade_h = *state
        .player
        .hand
        .iter()
        .find(|&&h| state.card(h).unwrap().id == CardId::SovereignBlade)
        .unwrap();
    // 铸造 11：SovereignBlade 基础 10 + 11
    assert_eq!(
        state
            .card_ext(state.card(blade_h).unwrap().ext_index)
            .unwrap()
            .private_fields
            .get("SovereignBlade._damage"),
        Some(&FieldValue::Decimal(Dec::from_i32(21)))
    );
    // 边界：未升级版同样施加 1 层；已有时原版 PowerCmd.Apply 走 ModifyAmount 叠加（Single 只影响显示），共 2 层
    let edge2 = *state
        .player
        .hand
        .iter()
        .find(|&&h| state.card(h).unwrap().id == CardId::SeekingEdge)
        .unwrap();
    CombatEngine::play_card(&mut state, &content, edge2, None, &mut choices).unwrap();
    assert_eq!(amt(&state), Some(2));
}

// 原版 CardCmd.AutoPlay 把 choiceContext 原样传给被自动打出的牌，牌里的 CardSelectCmd 照常让玩家选。
// 依次处理每个待选项（总选前几个候选），直到动作结束。
fn drive_choices(
    state: &mut BattleState,
    content: &Sts2Content,
    mut out: StepOutcome,
    prompts: &mut Vec<String>,
) -> StepOutcome {
    while let StepOutcome::NeedsChoice(req) = &out {
        prompts.push(req.source_id.to_string());
        let pick: Vec<usize> = if req.min_count == 0 && req.candidates.is_empty() {
            Vec::new()
        } else {
            (0..req.min_count.max(1).min(req.candidates.len())).collect()
        };
        out = CombatEngine::resume_choice(state, content, &pick).unwrap();
    }
    out
}

// 显灵 Eidolon 依次自动打出消耗堆里的虚无牌；第一张闪烁 Glimmer 停在选择上时，其余的要在选完后接着打。
#[test]
fn eidolon_autoplays_remaining_ethereal_cards_after_nested_choice() {
    let content = Sts2Content;
    let mut choices = SmallVec::new();
    let (mut s, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Eidolon, CardId::Glimmer, CardId::StrikeNecrobinder, CardId::Glimmer],
        &[CardId::StrikeNecrobinder; 12],
        &[],
        &[],
        1,
        100,
    );
    let eid_h = s.player.hand[0];
    let ethereal: Vec<CardHandle> = s.player.hand[1..].to_vec();
    for &h in &ethereal {
        s.card_mut(h).unwrap().local_keywords.insert(CardKeywords::ETHEREAL);
        card_pile::add_sync(&mut s, h, PileType::Exhaust, CardPilePosition::Bottom);
    }
    s.invalidate_hook_cache();
    let hp0 = s.creature(enemies[0]).unwrap().current_hp;
    let out = CombatEngine::play_card(&mut s, &content, eid_h, None, &mut choices).unwrap();
    let mut prompts = Vec::new();
    let out = drive_choices(&mut s, &content, out, &mut prompts);
    assert_eq!(out, StepOutcome::Completed);
    assert_eq!(
        prompts.iter().filter(|p| p.as_str() == "CARD.GLIMMER").count(),
        2,
        "{prompts:?}"
    );
    // 夹在两张闪烁中间的打击也被打出
    assert!(s.creature(enemies[0]).unwrap().current_hp < hp0);
    for &h in &ethereal {
        assert_ne!(s.card(h).unwrap().pile, PileType::Exhaust);
    }
    assert!(s.pending.is_none());
}

// 抉择 DecisionsDecisions 把选中的闪烁 Glimmer 自动打出 3 次，每次都要选一张放回抽牌堆（原版 RepeatVar 3）。
#[test]
fn decisions_decisions_autoplayed_glimmer_pauses_for_each_choice() {
    let content = Sts2Content;
    let mut choices = SmallVec::new();
    let (mut s, _enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::DecisionsDecisions, CardId::Glimmer],
        &[CardId::StrikeRegent; 12],
        &[],
        &[],
        1,
        100,
    );
    let dec_h = s.player.hand[0];
    let glimmer_h = s.player.hand[1];
    let out = CombatEngine::play_card(&mut s, &content, dec_h, None, &mut choices).unwrap();
    let mut prompts = Vec::new();
    let out = drive_choices(&mut s, &content, out, &mut prompts);
    assert_eq!(out, StepOutcome::Completed);
    assert_eq!(
        prompts.iter().filter(|p| p.as_str() == "CARD.GLIMMER").count(),
        3,
        "{prompts:?}"
    );
    assert!(s.pending.is_none());
    // 抽 3 后，三次闪烁各抽 3 放回 1：手牌 3 + 3×2 = 9
    assert_eq!(s.player.hand.len(), 9);
    assert!(s.player.discard.contains(&glimmer_h));
    // 抉择自带消耗
    assert!(s.player.exhaust.contains(&dec_h));
    assert_eq!(s.player.card_or_potion_effect_depth, 0);
}

// 原版 CreatureCmd.Damage 把 DamageResults.AllResults()（原目标、blockRedirect、preBlockRedirect、
// unblockedRedirect）依次加入返回结果，结算后钩子也按这个顺序遍历：Osty 替玩家承伤时先玩家、后 Osty。
#[test]
fn damage_results_and_post_hooks_follow_all_results_order() {
    let content = Sts2Content;
    let (mut s, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::StrikeNecrobinder],
        &[],
        &[],
        &[],
        1,
        100,
    );
    osty::summon(&mut s, &content, Dec::from_i32(10)).unwrap();
    let pc = s.player.creature_handle;
    let osty_h = s.osty_handle().unwrap();
    s.invalidate_hook_cache();
    let res = sts2_kernel::commands::damage::damage_targets(
        &mut s,
        &content,
        &[pc],
        Dec::from_i32(6),
        sts2_types::ValueProp::MOVE,
        Some(enemies[0]),
        None,
        None,
    )
    .unwrap();
    let recv: Vec<_> = res.iter().map(|r| r.receiver).collect();
    assert_eq!(recv, vec![pc, osty_h]);
    assert!(res.iter().all(|r| r.original_target == pc));

    // 边界：没有转移时只有一条
    let res = sts2_kernel::commands::damage::damage_targets(
        &mut s,
        &content,
        &[enemies[0]],
        Dec::from_i32(3),
        sts2_types::ValueProp::MOVE,
        Some(pc),
        None,
        None,
    )
    .unwrap();
    assert_eq!(res.len(), 1);
    assert_eq!(res[0].receiver, enemies[0]);
}

// 原版 CreatureCmd.GetDamageResults：目标是宠物（Osty）、承伤者就是目标时，格挡用主人的，
// 另建 blockRedirect（承伤者与 OriginalTarget 都是主人，BlockedDamage、WasBlockBroken 与原条目相同，
// IntendedHpLoss 取原条目的溢出伤害），写进伤害记录并参与结算后钩子。
#[test]
fn damage_to_osty_adds_block_redirect_for_owner() {
    let content = Sts2Content;
    let (mut s, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::StrikeNecrobinder],
        &[],
        &[],
        &[],
        1,
        100,
    );
    osty::summon(&mut s, &content, Dec::from_i32(10)).unwrap();
    let pc = s.player.creature_handle;
    let osty_h = s.osty_handle().unwrap();
    s.creature_mut(pc).unwrap().block = 10;
    s.player.block = 10;
    s.invalidate_hook_cache();
    let before = s.damage_history.len();
    let res = sts2_kernel::commands::damage::damage_targets(
        &mut s,
        &content,
        &[osty_h],
        Dec::from_i32(6),
        sts2_types::ValueProp::MOVE,
        Some(enemies[0]),
        None,
        None,
    )
    .unwrap();
    let recv: Vec<_> = res.iter().map(|r| r.receiver).collect();
    assert_eq!(recv, vec![osty_h, pc]);
    assert_eq!(res[0].blocked_damage, 6);
    assert_eq!(res[1].blocked_damage, 6);
    assert_eq!(res[1].unblocked_damage, 0);
    assert_eq!(res[1].original_target, pc);
    assert_eq!(res[1].was_block_broken, res[0].was_block_broken);
    assert_eq!(s.creature(pc).unwrap().block, 4);
    let hist: Vec<_> = s.damage_history[before..]
        .iter()
        .map(|e| (e.receiver_creature_handle, e.original_target_creature_handle))
        .collect();
    assert_eq!(hist, vec![(osty_h, osty_h), (pc, pc)]);

    // 边界：目标不是宠物时没有 blockRedirect
    let before = s.damage_history.len();
    let res = sts2_kernel::commands::damage::damage_targets(
        &mut s,
        &content,
        &[enemies[0]],
        Dec::from_i32(2),
        sts2_types::ValueProp::MOVE,
        Some(pc),
        None,
        None,
    )
    .unwrap();
    assert_eq!(res.len(), 1);
    assert_eq!(s.damage_history.len(), before + 1);
}

#[test]
fn guards_transforms_any_selected_hand_cards_into_minion_sacrifice() {
    let content = Sts2Content;
    let mut choices = SmallVec::new();
    let (mut s, _) = build_battle(
        CharacterId::Regent,
        &[CardId::Guards, CardId::StrikeRegent, CardId::DefendRegent, CardId::Glow],
        &[],
        &[],
        &[],
        1,
        100,
    );
    let guards = s.player.hand[0];
    let strike = s.player.hand[1];
    let glow = s.player.hand[3];
    let out = CombatEngine::play_card(&mut s, &content, guards, None, &mut choices).unwrap();
    let StepOutcome::NeedsChoice(req) = out else { panic!("卫队应停在选牌上: {out:?}") };
    assert_eq!((req.min_count, req.max_count, req.candidates.len()), (0, 3, 3));
    assert!(!req.candidates.contains(&guards));
    let pick: Vec<usize> = [strike, glow]
        .iter()
        .map(|h| req.candidates.iter().position(|c| c == h).unwrap())
        .collect();
    CombatEngine::resume_choice(&mut s, &content, &pick).unwrap();
    let ids: Vec<_> = s.player.hand.iter().map(|&h| (s.card(h).unwrap().id, s.card(h).unwrap().upgrade_level)).collect();
    assert_eq!(
        ids,
        vec![(CardId::MinionSacrifice, 0), (CardId::DefendRegent, 0), (CardId::MinionSacrifice, 0)]
    );

    // 升级版：生成的献祭随从也升级；一张都不选时手牌不变
    let (mut s, _) = build_battle(
        CharacterId::Regent,
        &[CardId::Guards, CardId::StrikeRegent],
        &[],
        &[],
        &[],
        1,
        100,
    );
    let guards = s.player.hand[0];
    s.card_mut(guards).unwrap().upgrade_level = 1;
    let out = CombatEngine::play_card(&mut s, &content, guards, None, &mut choices).unwrap();
    assert!(matches!(out, StepOutcome::NeedsChoice(_)));
    let mut s2 = s.clone();
    CombatEngine::resume_choice(&mut s, &content, &[0]).unwrap();
    let c = s.card(s.player.hand[0]).unwrap();
    assert_eq!((c.id, c.upgrade_level), (CardId::MinionSacrifice, 1));
    CombatEngine::resume_choice(&mut s2, &content, &[]).unwrap();
    assert_eq!(s2.card(s2.player.hand[0]).unwrap().id, CardId::StrikeRegent);
}

#[test]
fn eternal_cards_in_combat_piles_can_be_transformed() {
    let content = Sts2Content;
    let mut choices = SmallVec::new();
    let (mut s, _) = build_battle(
        CharacterId::Regent,
        &[CardId::Charge],
        &[CardId::AscendersBane, CardId::StrikeRegent],
        &[],
        &[],
        1,
        100,
    );
    let charge = s.player.hand[0];
    // 冲锋从抽牌堆选 2 张变成俯冲轰炸：抽牌堆只有 2 张，直接选中，其中进阶之灾带永恒
    let out = CombatEngine::play_card(&mut s, &content, charge, None, &mut choices).unwrap();
    assert!(!matches!(out, StepOutcome::NeedsChoice(_)), "{out:?}");
    let ids: Vec<_> = s.player.draw.iter().map(|&h| s.card(h).unwrap().id).collect();
    assert_eq!(ids, vec![CardId::MinionDiveBomb, CardId::MinionDiveBomb]);

    // 边界：牌组里的永恒牌仍然不能变化（原版 IsTransformable 只在 PileType.Deck 时为 false）
    let deck_bane = s
        .cards
        .iter()
        .find(|c| c.pile == PileType::Deck && c.id == CardId::AscendersBane)
        .map(|c| c.handle)
        .expect("牌组里应有进阶之灾");
    let err = sts2_kernel::commands::card::transform(&mut s, &content, deck_bane, CardId::MinionDiveBomb);
    assert!(err.is_err(), "{err:?}");
}

// 原版 GigantificationPower 看的是牌的主人，不是攻击者：Osty 打出的 Rattle 也 ×3，并在攻击后减 1 层。
#[test]
fn gigantification_applies_to_osty_card_attacks() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Bodyguard, CardId::Rattle],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[],
        &[],
        1,
        200,
    );
    let bg_h = state.player.hand[0];
    let rattle_h = state.player.hand[1];
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, bg_h, None, &mut choices).unwrap();
    assert!(state.is_osty_alive());
    let pc = state.player.creature_handle;
    power::apply(&mut state, &content, PowerId::GigantificationPower, pc, Dec::ONE, Some(pc), None)
        .unwrap();
    CombatEngine::play_card(&mut state, &content, rattle_h, Some(enemies[0]), &mut choices).unwrap();
    // Rattle 7 × 3 = 21
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 200 - 21);
    assert!(
        !state
            .creature(pc)
            .unwrap()
            .powers
            .iter()
            .any(|p| p.id == PowerId::GigantificationPower && p.amount > 0),
        "GigantificationPower should be consumed"
    );
}

// 原版 VulnerablePower 只取攻击者本人身上的 Player 的 PaperPhrog；Osty 是怪物生物、Player 为空，
// 所以 Osty 的攻击打易伤敌人只乘 1.5，玩家本人的攻击才是 1.75。
#[test]
fn paper_phrog_ignores_osty_attacks_on_vulnerable_enemy() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Bodyguard, CardId::Rattle, CardId::StrikeNecrobinder],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[],
        &[RelicId::PaperPhrog],
        1,
        200,
    );
    state.player.energy = 10;
    let bg_h = state.player.hand[0];
    let rattle_h = state.player.hand[1];
    let strike_h = state.player.hand[2];
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, bg_h, None, &mut choices).unwrap();
    assert!(state.is_osty_alive());
    let pc = state.player.creature_handle;
    power::apply(&mut state, &content, PowerId::VulnerablePower, enemies[0], Dec::from(5), Some(pc), None)
        .unwrap();
    CombatEngine::play_card(&mut state, &content, rattle_h, Some(enemies[0]), &mut choices).unwrap();
    // Rattle 7 × 1.5 = 10.5 → 10（误加纸蛙时 7 × 1.75 = 12.25 → 12）
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 200 - 10);
    CombatEngine::play_card(&mut state, &content, strike_h, Some(enemies[0]), &mut choices).unwrap();
    // 玩家本人的 Strike 6 × 1.75 = 10.5 → 10
    assert_eq!(state.creature(enemies[0]).unwrap().current_hp, 200 - 10 - 10);
}

// 原版 CardModel.CanPlay：AnyAlly 牌要求活着的玩家生物 ≥ 2（NoLivingAllies），Osty 不算。
#[test]
fn any_ally_card_not_playable_with_only_osty() {
    let content = Sts2Content;
    let (mut state, _enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Bodyguard],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[],
        &[],
        1,
        200,
    );
    let bg_h = state.player.hand[0];
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, bg_h, None, &mut choices).unwrap();
    assert!(state.is_osty_alive());
    let h = card_pile::create_card_in_combat(&mut state, &content, CardId::BelieveInYou, 0).unwrap();
    card_pile::add_sync(&mut state, h, PileType::Hand, sts2_types::CardPilePosition::Bottom);
    assert!(!CombatEngine::can_play_card(&mut state, &content, h).unwrap());
}

// 原版 Fetch 看「本回合是否已打出过」；抓取器把最近一次完成记录的阵营按原版 CombatSide 枚举
// （None=0、Player=1、Enemy=2）导出。Rust 原来自己用 Player=0、Enemy=1，导入「本回合已打出过」
// 的抓取状态后判成没打过，第二张 Fetch 又抽一张牌。
#[test]
fn fetch_side_encoding_matches_capture_after_import() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Bodyguard, CardId::Fetch],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[],
        &[],
        1,
        200,
    );
    let bg_h = state.player.hand[0];
    let fetch_h = state.player.hand[1];
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, bg_h, None, &mut choices).unwrap();
    // 模拟抓取器导出的「本回合已打出过」：回合号、阵营 Player=1、本回合玩家回合数
    let round = state.round_number;
    let turn = state.player.turn_number;
    {
        let ext = state.card_ext_mut(fetch_h).unwrap();
        ext.private_fields.insert(std::borrow::Cow::Borrowed("Fetch._finishedRound"), FieldValue::Int(round));
        ext.private_fields.insert(std::borrow::Cow::Borrowed("Fetch._finishedSide"), FieldValue::Int(1));
        ext.private_fields.insert(std::borrow::Cow::Borrowed("Fetch._finishedTurnNumbers"), FieldValue::IntArray(vec![turn]));
    }
    let hand_before = state.player.hand.len();
    CombatEngine::play_card(&mut state, &content, fetch_h, Some(enemies[0]), &mut choices).unwrap();
    // 本回合已打出过：不抽牌（手牌 -1）
    assert_eq!(state.player.hand.len(), hand_before - 1);
    // 自己记下的阵营也用原版枚举
    let side = state
        .card(fetch_h)
        .and_then(|c| state.card_ext(c.ext_index))
        .and_then(|e| e.private_fields.get("Fetch._finishedSide").cloned());
    assert_eq!(side, Some(FieldValue::Int(1)));
}

// 原版 CreatureCmd.LoseMaxHp 有来源牌时，连带失血按 Unblockable | Unpowered | Move、
// 来源牌为这张牌调 Damage（伤害来源是牌的主人）。Brightest Flame 减 2 最大生命连带失血 2。
#[test]
fn brightest_flame_max_hp_loss_damage_has_card_source_and_move() {
    let content = Sts2Content;
    let (mut state, _enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::BrightestFlame],
        &[CardId::StrikeRegent, CardId::StrikeRegent, CardId::StrikeRegent],
        &[],
        &[],
        1,
        200,
    );
    let pc = state.player.creature_handle;
    {
        let c = state.creature_mut(pc).unwrap();
        c.current_hp = c.max_hp;
    }
    let max_before = state.creature(pc).unwrap().max_hp;
    let flame = state.player.hand[0];
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, flame, None, &mut choices).unwrap();
    let c = state.creature(pc).unwrap();
    assert_eq!(c.max_hp, max_before - 2);
    assert_eq!(c.current_hp, max_before - 2);
    let e = state
        .damage_history
        .iter()
        .find(|e| e.receiver_creature_handle == pc)
        .expect("连带失血应记进伤害历史");
    assert_eq!(e.unblocked_damage, 2);
    assert_eq!(e.dealer_creature_handle, Some(pc));
    assert_eq!(e.card_source_handle, Some(flame));
    assert!(e.props.contains(sts2_types::ValueProp::MOVE));
    assert!(e.props.contains(sts2_types::ValueProp::UNPOWERED));
    assert!(e.props.contains(sts2_types::ValueProp::UNBLOCKABLE));
}

// 原版 Jackpot 打完伤害后不看战斗是否正在结束，照样掷 3 次 CombatCardGeneration 生成牌；
// 正在结束时 AddGeneratedCardToCombat 仍记生成、发生成钩子，只是不放进手牌。
#[test]
fn jackpot_kill_still_generates_three_cards_while_ending() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::Jackpot],
        &[CardId::StrikeRegent, CardId::StrikeRegent],
        &[],
        &[],
        1,
        10,
    );
    state.player.energy = 10;
    let jackpot = state.player.hand[0];
    let gen_before = state.player.counters.cards_generated_this_combat;
    let rng_before = state.run_rngs.get(sts2_types::RunRngType::CombatCardGeneration).counter;
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, jackpot, Some(enemies[0]), &mut choices).unwrap();
    assert!(state.creature(enemies[0]).unwrap().is_dead());
    assert_eq!(state.player.counters.cards_generated_this_combat, gen_before + 3);
    assert_eq!(
        state.run_rngs.get(sts2_types::RunRngType::CombatCardGeneration).counter,
        rng_before + 3
    );
    assert!(state.player.hand.is_empty(), "正在结束时生成的牌不进手牌");
    assert!(!state.is_in_progress);
}

/// 原版 CardModel.OnPlayWrapper：打出的牌在 AfterCardPlayed 之后才回结算牌堆，`CardPileCmd.Add` 在
/// `CombatManager.IsEnding`（最后一个主要敌人已死）时一律不移动。所以击杀最后一个敌人的 2 费牌：
/// 自己留在打出区（不进弃牌堆）；弃牌堆里的 RightHandHand 的 AfterCardPlayedLate 照样触发，但回手失败，留在弃牌堆。
/// 版本对比 s9101 第 4 场（sweep_004_necrobinder_blitz_slithering_strangler_normal）的终局手牌数分歧即此，
/// 真游戏裁决见 docs/fidelity/versus-rejects.md。
#[test]
fn killing_blow_leaves_card_in_play_and_right_hand_hand_in_discard() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Necrobinder,
        &[CardId::Bash],
        &[CardId::StrikeNecrobinder, CardId::StrikeNecrobinder],
        &[CardId::RightHandHand],
        &[],
        1,
        5,
    );
    let bash_h = state.player.hand[0];
    let rhh_h = state.player.discard[0];
    let mut choices = SmallVec::new();
    let out = CombatEngine::play_card(&mut state, &content, bash_h, Some(enemies[0]), &mut choices).unwrap();
    assert!(matches!(out, StepOutcome::CombatEnded { .. }), "{out:?}");
    assert!(state.player.discard.contains(&rhh_h), "RightHandHand 不应在战斗结束中回手");
    assert!(!state.player.hand.contains(&rhh_h));
    assert!(state.player.play.contains(&bash_h), "击杀的牌应留在打出区");
    assert!(!state.player.discard.contains(&bash_h));
}

/// 原版 `MakeItSo.AfterCardPlayedLate` 用 `CardPileCmd.Add(this, Hand)`，战斗正在结束时失败（不移动）。
/// 第 3 张技能触发 LetterOpener（AfterCardPlayed）打死最后一个敌人后，MakeItSo 应留在弃牌堆。
/// 审计 COMBAT-ENDING-AUDIT 第 4 节 #2：原来用 `add_sync` 照样回手。
#[test]
fn make_it_so_stays_put_when_third_skill_ends_combat() {
    let content = Sts2Content;
    let (mut state, enemies) = build_battle(
        CharacterId::Regent,
        &[CardId::DefendRegent, CardId::DefendRegent, CardId::DefendRegent],
        &[CardId::StrikeRegent, CardId::StrikeRegent],
        &[CardId::MakeItSo],
        &[RelicId::LetterOpener],
        1,
        5,
    );
    let mis_h = state.player.discard[0];
    let defends: Vec<CardHandle> = state.player.hand.clone();
    state.player.energy = 3;
    let mut choices = SmallVec::new();
    let mut out = StepOutcome::Completed;
    for h in defends {
        out = CombatEngine::play_card(&mut state, &content, h, None, &mut choices).unwrap();
    }
    assert!(matches!(out, StepOutcome::CombatEnded { .. }), "{out:?}");
    assert!(state.creature(enemies[0]).unwrap().is_dead());
    assert!(state.player.discard.contains(&mis_h), "MakeItSo 不应在战斗结束中回手");
    assert!(!state.player.hand.contains(&mis_h));
}

/// 同上，走直接调 `hooks::after_card_played`（非暂停版，测试与工具用）的位图快路径。
#[test]
fn make_it_so_and_right_hand_hand_fast_path_respect_combat_ending() {
    let content = Sts2Content;
    for (character, listener_card, skill) in [
        (CharacterId::Regent, CardId::MakeItSo, CardId::DefendRegent),
        (CharacterId::Necrobinder, CardId::RightHandHand, CardId::DefendNecrobinder),
    ] {
        let (mut state, enemies) = build_battle(character, &[skill], &[], &[listener_card], &[], 1, 5);
        let lh = state.player.discard[0];
        let skill_h = state.player.hand[0];
        state.player.counters.skill_cards_played_this_turn = 3;
        state.creature_mut(enemies[0]).unwrap().current_hp = 0;
        let cp = sts2_kernel::content_dispatch::CardPlayContext {
            card: skill_h,
            target: None,
            result_pile: PileType::Discard,
            is_auto_play: false,
            play_index: 0,
            play_count: 1,
            play_ordinal: 3,
            energy_spent: 2,
            energy_value: 2,
            stars_spent: 0,
            star_value: 0,
        };
        sts2_kernel::hooks::after_card_played(&mut state, &content, &cp).unwrap();
        assert!(state.player.discard.contains(&lh), "{listener_card:?} 不应在战斗正在结束时回手");
        assert!(!state.player.hand.contains(&lh));
    }
}

// 第十一轮：给玩家挂 DampenPower 并登记施加者（挂上即降级全部已升级牌）。
fn r11_put_dampen(state: &mut BattleState, caster: CreatureHandle) {
    let content = Sts2Content;
    let pc = state.player.creature_handle;
    sts2_kernel::commands::power::apply(state, &content, PowerId::DampenPower, pc, Dec::ONE, Some(caster), None).unwrap();
    let dampen_h = state
        .creature(pc)
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::DampenPower)
        .unwrap()
        .handle;
    sts2_content::powers::batch_a_m::dampen_add_caster(state, pc, dampen_h, caster);
}

// 第十一轮：原版引路之星攻击之后才读 Cards（下回合抽牌数）。打死 DampenPower 的施加者、本牌重新升级 → 3。
#[test]
fn guiding_star_grants_upgraded_draw_after_killing_dampen_caster() {
    let content = Sts2Content;
    let (mut state, enemies) =
        build_battle(CharacterId::Regent, &[CardId::GuidingStar], &[], &[], &[], 2, 50);
    state.creature_mut(enemies[0]).unwrap().current_hp = 10;
    let gs = state.player.hand[0];
    sts2_kernel::commands::card::upgrade(&mut state, &content, gs).unwrap();
    r11_put_dampen(&mut state, enemies[0]);
    assert_eq!(state.card(gs).unwrap().upgrade_level, 0);
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, gs, Some(enemies[0]), &mut choices).unwrap();
    assert!(state.creature(enemies[0]).unwrap().is_dead());
    assert_eq!(state.card(gs).unwrap().upgrade_level, 1);
    let pc = state.player.creature_handle;
    let draw_next = state
        .creature(pc)
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::DrawCardsNextTurnPower)
        .map_or(0, |p| p.amount);
    assert_eq!(draw_next, 3);
}

// 第十一轮：原版收割攻击之后才读 IsUpgraded 决定生成的灵魂是否升级。打死 DampenPower 的施加者、
// 本牌重新升级 → 放进抽牌堆的灵魂是升级版。
#[test]
fn reave_generates_upgraded_soul_after_killing_dampen_caster() {
    let content = Sts2Content;
    let (mut state, enemies) =
        build_battle(CharacterId::Necrobinder, &[CardId::Reave], &[], &[], &[], 2, 50);
    state.creature_mut(enemies[0]).unwrap().current_hp = 10;
    let rv = state.player.hand[0];
    sts2_kernel::commands::card::upgrade(&mut state, &content, rv).unwrap();
    r11_put_dampen(&mut state, enemies[0]);
    assert_eq!(state.card(rv).unwrap().upgrade_level, 0);
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, rv, Some(enemies[0]), &mut choices).unwrap();
    assert!(state.creature(enemies[0]).unwrap().is_dead());
    assert_eq!(state.card(rv).unwrap().upgrade_level, 1);
    let souls: Vec<i32> = state
        .player
        .draw
        .iter()
        .filter_map(|&h| state.card(h))
        .filter(|c| c.id == CardId::Soul)
        .map(|c| c.upgrade_level)
        .collect();
    assert_eq!(souls, vec![1]);
}
